"""Native Codex app-server child sessions.

The app-server owns the child thread and its sandbox.  Plumb only supplies the bounded
prompt and keeps the child identity under the parent bridge; it never starts a second
executor process or widens the parent's read roots.
"""

from dataclasses import dataclass, field
import json
import time

from plumb.contracts.tool_errors import ToolArgumentError
from plumb.executor.base import ExecutorError
from plumb.executor.app_server_protocol import Notification
from plumb.executor.agent_text import select_final_text
from plumb.executor.host_calls import _pop_active_runtime, _push_active_runtime
from plumb.executor.tool_result_view import model_result
from plumb.persistence.write_gate import RepositoryBusy, tool_busy_response

READ_ONLY_CHILD_TOOLS = frozenset({
    'plumb_session_read',
    'plumb_docs_read',
    'plumb_observations',
    'plumb_lab_read',
    'plumb_lab_inspect',
    'plumb_lab_material',
    'plumb_lab_process',
})
ALLOWED_CHILD_TOOLS = READ_ONLY_CHILD_TOOLS | frozenset({'plumb_lab_run'})
CHILD_LOCAL_READONLY_TOOLS = frozenset({
    'plumb_session_read',
    'plumb_docs_read',
    'plumb_observations',
})
MAX_CHILD_TOOL_CALLS = 60
MAX_CHILD_LOCAL_READONLY_CALLS = 120
MAX_CHILD_REJECTED_TOOL_CALLS = 6
CHILD_SOFT_DEADLINE_GRACE_S = 15.0


@dataclass
class _Child:
    child_id: str
    expert_id: str
    thread_id: str
    turn_id: str | None = None
    status: str = 'queued'
    text: str = ''
    final_text: str | None = None
    fallback_text: str | None = None
    allow_legacy_deltas: bool = True
    retry_error: dict | None = None
    result: dict | None = None
    pending_tools: list = field(default_factory=list)
    tool_calls_count: int = 0
    readonly_calls_count: int = 0
    rejected_calls_count: int = 0
    warn_tier: int = 0
    _clearing_inherited_goal: bool = False
    _last_published_sig: tuple | None = None
    _ignored_turn_ids: set = field(default_factory=set)


class NativeAppServerSubagentRunner:
    """Run bounded children through the current app-server connection."""

    def __init__(self, runtime):
        self.runtime = runtime
        self.children: dict[str, _Child] = {}
        self.in_tool_call = False

    def spawn(self, spec):
        from plumb.executor.observation_policy import require_subagents_allowed

        require_subagents_allowed(self.runtime.request)
        parent_thread = self.runtime.state.thread_id
        if not parent_thread:
            raise ExecutorError('subagent_parent_thread_missing: parent thread is not ready.')
        fork = self.runtime._call('thread/fork', self._fork_params(parent_thread))
        thread_id = _thread_id(fork)
        prompt = _child_prompt(spec)
        child = _Child(thread_id, spec.expert_id, thread_id)
        # Register child before _ensure_child_goal_cleared so any notification emitted on
        # child_thread_id during goal inspection/clearing is captured by handle_message
        # instead of leaking into the parent thread's pending_tools queue.
        self.children[thread_id] = child
        self._ensure_child_goal_cleared(child)
        turn = self.runtime._call('turn/start', {
            'threadId': thread_id,
            'input': [{'type': 'text', 'text': prompt}],
            'cwd': self.runtime.request.session_dir,
            'permissions': 'plumb',
            'approvalPolicy': 'never',
            'runtimeWorkspaceRoots': [],
            **({'model': self.runtime.model} if self.runtime.model else {}),
        })
        turn_id = _turn_id(turn)
        self.runtime.state.child_usage_incomplete = True
        child.turn_id = turn_id
        if child.status == 'queued':
            child.status = 'running'
        self._drain_child_tools(child)
        self._publish(child)
        return {'child_id': thread_id, 'status': child.status}

    def _ensure_child_goal_cleared(self, child: _Child) -> None:
        """Prevent a forked child thread from inheriting an active parent ThreadGoal."""
        if getattr(self.runtime, 'goal_control', None) is None:
            return
        from plumb.executor.app_server import INTERRUPT_TIMEOUT_SECONDS
        from plumb.executor.app_server_transport import RpcError

        child_thread_id = child.thread_id
        child._clearing_inherited_goal = True
        try:
            try:
                goal_resp = self.runtime._call('thread/goal/get', {'threadId': child_thread_id})
            except RpcError as error:
                if error.body.get('code') == -32601:
                    return
                raise
            child_goal = goal_resp.get('goal') if isinstance(goal_resp, dict) else None
            if child_goal is not None:
                self.runtime._call('thread/goal/clear', {'threadId': child_thread_id, 'origin': 'user'})
                verify = self.runtime._call('thread/goal/get', {'threadId': child_thread_id})
                if isinstance(verify, dict) and verify.get('goal') is not None:
                    raise ExecutorError('Forked child thread retained an active goal after clear.')
            if child.turn_id is not None:
                # Interrupt any turn auto-started by an inherited active goal before our explicit turn/start.
                auto_turn_id = child.turn_id
                child._ignored_turn_ids.add(auto_turn_id)
                try:
                    self.runtime._call(
                        'turn/interrupt',
                        {'threadId': child_thread_id, 'turnId': auto_turn_id},
                        timeout_s=INTERRUPT_TIMEOUT_SECONDS,
                    )
                except (ExecutorError, OSError):
                    pass
                child.turn_id = None
                child.status = 'queued'
                child.result = None
                child.text = ''
                child.final_text = None
                child.fallback_text = None
                child.allow_legacy_deltas = True
                child.pending_tools.clear()
        finally:
            child._clearing_inherited_goal = False

    def stop_all_active(self, *, stop_reason: str | None = None) -> None:
        for child_id, child in list(self.children.items()):
            if child.status in ('queued', 'running'):
                self.stop(child_id, stop_reason=stop_reason)
    def peek(self, child_id):
        child = self.children.get(child_id)
        if child is None:
            return None
        return self._result(child)

    def wait(self, child_id):
        child = self._owned(child_id)
        while child.status in ('queued', 'running'):
            if self.runtime._cancelled() or self.runtime._timed_out():
                self.stop_all_active()
                break
            if (
                getattr(self.runtime, 'quiescing', False)
                or getattr(self.runtime, 'packaging', False)
                or getattr(self.runtime, 'finalizing', False)
            ):
                self.stop_all_active(stop_reason='parent_slice_soft_deadline')
                break
            soft_dl = getattr(self.runtime, 'soft_deadline', None)
            if soft_dl is not None:
                now = time.monotonic()
                hard_dl = getattr(self.runtime, 'deadline', None)
                grace = CHILD_SOFT_DEADLINE_GRACE_S
                if hard_dl is not None:
                    grace = min(grace, max(0.0, (hard_dl - soft_dl) * 0.15))
                if now >= soft_dl + grace:
                    self.stop_all_active(stop_reason='parent_slice_soft_deadline')
                    break
            self.drain_pending_tools()
            consumed = self.runtime._poll(defer_tools=True)
            self.drain_pending_tools()
            if not consumed and child.status in ('queued', 'running'):
                time.sleep(0.005)
        return self._result(child)

    def drain_pending_tools(self):
        for child in list(self.children.values()):
            self._drain_child_tools(child)

    def _drain_child_tools(self, child):
        if child.turn_id is None or not child.pending_tools:
            return
        pending, child.pending_tools = child.pending_tools, []
        for message in pending:
            self._handle_tool_call(child, message)

    def stop(self, child_id, *, stop_reason: str | None = None):
        child = self._owned(child_id)
        if child.status in ('completed', 'blocked', 'cancelled'):
            return self._result(child)
        if child.turn_id:
            # Child interruption can be invoked while the parent turn is already cancelled or
            # past its wall deadline; bypass the parent deadline check for a bounded interrupt
            # attempt and never crash the shutdown path if the child already exited.
            from plumb.executor.app_server import (
                INTERRUPT_TIMEOUT_SECONDS, _Cancelled, _TimedOut,
            )

            prev_bypass = getattr(self.runtime, '_bypass_deadline_for_child_stop', False)
            self.runtime._bypass_deadline_for_child_stop = True
            try:
                if self.runtime._cancelled():
                    self.runtime.transport.send('turn/interrupt', {
                        'threadId': child.thread_id, 'turnId': child.turn_id,
                    })
                else:
                    self.runtime._call(
                        'turn/interrupt',
                        {'threadId': child.thread_id, 'turnId': child.turn_id},
                        timeout_s=INTERRUPT_TIMEOUT_SECONDS,
                    )
            except (ExecutorError, _Cancelled, _TimedOut, OSError):
                pass
            finally:
                self.runtime._bypass_deadline_for_child_stop = prev_bypass
        if child.status in ('queued', 'running'):
            child.status = 'cancelled'
            child.result = {
                'thread_id': child.thread_id,
                'turn_id': child.turn_id,
                'status': 'cancelled',
            }
            published_stop = True
        else:
            published_stop = False
        if child.status == 'cancelled':
            existing_text = (child.result or {}).get('text') if isinstance(child.result, dict) else None
            partial_text = (
                existing_text if isinstance(existing_text, str) and existing_text
                else child.final_text if child.final_text is not None
                else child.fallback_text if child.fallback_text is not None
                else child.text
            )
            prior_reason = (child.result or {}).get('stop_reason') if isinstance(child.result, dict) else None
            effective_reason = stop_reason or prior_reason
            if effective_reason or partial_text:
                child.result = {
                    **(child.result if isinstance(child.result, dict) else {
                        'thread_id': child.thread_id,
                        'turn_id': child.turn_id,
                        'status': 'cancelled',
                    }),
                    **({'stop_reason': effective_reason} if effective_reason else {}),
                    **({'partial_text': partial_text} if partial_text else {}),
                }
                published_stop = True
        if published_stop:
            self._publish(child)
        return self._result(child)

    def handle_message(self, message):
        """Consume one child notification before the parent turn state sees it."""
        notification = Notification(message)
        child = self.children.get(notification.thread_id)
        if child is None or not notification.method:
            return False
        self.observe_usage(notification)
        method, params = notification.method, notification.params
        if notification.turn_id and notification.turn_id in child._ignored_turn_ids:
            if method == 'item/tool/call':
                self._reject_tool(message)
            elif method in ('item/commandExecution/requestApproval',
                            'item/fileChange/requestApproval',
                            'item/permissions/requestApproval',
                            'item/tool/requestUserInput'):
                self._decline_control_request(message)
            return True
        if child._clearing_inherited_goal:
            if method == 'turn/started':
                child.turn_id = _required_turn_id(notification.turn_id)
            elif method == 'item/tool/call':
                self._reject_tool(message)
            elif method in ('item/commandExecution/requestApproval',
                            'item/fileChange/requestApproval',
                            'item/permissions/requestApproval',
                            'item/tool/requestUserInput'):
                self._decline_control_request(message)
            return True
        if method == 'turn/started':
            started_turn_id = _required_turn_id(notification.turn_id)
            if child.status in ('completed', 'blocked', 'cancelled'):
                try:
                    self.runtime.transport.send('turn/interrupt', {
                        'threadId': child.thread_id, 'turnId': started_turn_id,
                    })
                except OSError:
                    pass
                return True
            child.turn_id = started_turn_id
        elif method == 'item/agentMessage/delta':
            child.text += params.get('delta', '')
            return True
        elif method == 'item/started':
            for item in notification.items:
                if item.get('type') == 'agentMessage' and item.get('phase') is not None:
                    # Once phases are available, deltas alone cannot prove a final message.
                    child.allow_legacy_deltas = False
            return True
        elif method == 'item/completed':
            self._message_items(child, notification.items)
            return True
        elif method == 'item/tool/call':
            if child.turn_id is None:
                child.pending_tools.append(message)
            else:
                self._handle_tool_call(child, message)
            return True
        elif method in ('item/commandExecution/requestApproval',
                        'item/fileChange/requestApproval',
                        'item/permissions/requestApproval',
                        'item/tool/requestUserInput'):
            self._decline_control_request(message)
            return True
        elif method == 'turn/completed':
            self._complete(child, notification)
        elif method == 'error' and params.get('willRetry') is True:
            child.retry_error = params.get('error')
        elif method in ('thread/closed', 'error'):
            child.status = 'cancelled' if method == 'thread/closed' else 'blocked'
            child.result = {'thread_id': child.thread_id, 'turn_id': child.turn_id,
                            'status': child.status}
            if method == 'error':
                child.result['error'] = params.get('error')
        elif method in ('thread/goal/updated', 'thread/goal/cleared',
                        'thread/status/changed', 'thread/tokenUsage/updated'):
            return True
        else:
            return False
        self._publish(child)
        return True

    def observe_usage(self, notification):
        child = self.children.get(notification.thread_id)
        if child is None:
            return
        started = (notification.method in ('turn/started', 'turn/completed')
                   and isinstance(notification.turn_id, str) and bool(notification.turn_id))
        counted = (notification.method == 'thread/tokenUsage/updated' and child.turn_id is not None
                   and notification.usage_turn_id == child.turn_id)
        if started or counted:
            self.runtime.state.child_usage_incomplete = True

    @staticmethod
    def _message_items(child, items):
        for item in items:
            if item.get('type') != 'agentMessage' or not isinstance(item.get('text'), str):
                continue
            child.allow_legacy_deltas = False
            child.final_text, child.fallback_text = select_final_text(
                item, child.final_text, child.fallback_text)

    def _complete(self, child, notification):
        prior = child.result if isinstance(child.result, dict) else {}
        self._message_items(child, notification.items)
        turn = notification.turn
        child.turn_id = notification.turn_id or child.turn_id
        status = turn.get('status')
        child.status = _terminal_status(status, child.status)
        # The terminal snapshot can repair missing deltas. An explicit final answer also
        # takes precedence over later commentary or older providers' unphased messages.
        text = child.final_text if child.final_text is not None else child.fallback_text
        legacy_text = child.text if child.allow_legacy_deltas else ''
        resolved_text = legacy_text if text is None else text
        result_body = {'thread_id': child.thread_id, 'turn_id': child.turn_id,
                       'status': status, 'text': resolved_text}
        if turn.get('error') is not None:
            result_body['error'] = turn['error']
        if child.status == 'cancelled':
            if 'stop_reason' in prior:
                result_body['stop_reason'] = prior['stop_reason']
            partial_text = resolved_text or prior.get('partial_text') or child.text
            if partial_text:
                result_body['partial_text'] = partial_text
        child.result = result_body

    def _handle_tool_call(self, child, message):
        params = message.get('params', {})
        if not isinstance(params, dict):
            params = {}
        tool = params.get('tool')
        parent_declared = any(spec.get('name') == tool for spec in self.runtime.request.dynamic_tools)
        valid = (
            tool in ALLOWED_CHILD_TOOLS
            and parent_declared
            and not self.runtime.request.lab_observation_mode
            and not getattr(self.runtime, 'packaging', False)
            and not getattr(self.runtime, 'finalizing', False)
            and not getattr(self.runtime, 'quiescing', False)
            and self.runtime._base_call_tool is not None
            and child.status in ('queued', 'running')
            and child.turn_id is not None
            and params.get('threadId') == child.thread_id
            and params.get('turnId') == child.turn_id
            and not params.get('namespace')
            and isinstance(params.get('callId'), str) and bool(params['callId'])
            and not self.runtime._cancelled()
            and not self.runtime._timed_out()
        )
        if not valid:
            child.rejected_calls_count += 1
            child.tool_calls_count += 1
            self._reject_tool(message)
            if (
                child.rejected_calls_count >= MAX_CHILD_REJECTED_TOOL_CALLS
                and child.status in ('queued', 'running')
                and child.turn_id
            ):
                try:
                    self.runtime.transport.send('turn/interrupt', {
                        'threadId': child.thread_id, 'turnId': child.turn_id,
                    })
                except OSError:
                    pass
            return
        counted_child_call = False
        if tool in CHILD_LOCAL_READONLY_TOOLS and child.readonly_calls_count < MAX_CHILD_LOCAL_READONLY_CALLS:
            child.readonly_calls_count += 1
        else:
            counted_child_call = True
            child.tool_calls_count += 1
            if child.tool_calls_count > MAX_CHILD_TOOL_CALLS:
                soft_output = {
                    'status': 'tool_budget_exhausted',
                    'error': f'Subagent tool call budget ({MAX_CHILD_TOOL_CALLS}) is exhausted.',
                    'instruction': (
                        'Stop calling tools immediately and return your concise, evidence-backed '
                        'findings and any open gaps to the parent expert now.'
                    ),
                }
                self.runtime.transport.write({'id': message.get('id'), 'result': {
                    'success': False,
                    'contentItems': [{'type': 'inputText', 'text': json.dumps(soft_output, ensure_ascii=False)}],
                }})
                return
        counted_lab_op = False
        if isinstance(tool, str) and tool.startswith('plumb_lab_'):
            counted_lab_op = True
            self.runtime.lab_op_calls = int(getattr(self.runtime, 'lab_op_calls', 0)) + 1
            max_lab_ops = getattr(self.runtime.request, 'max_lab_ops', None)
            if (
                isinstance(max_lab_ops, int)
                and not isinstance(max_lab_ops, bool)
                and max_lab_ops >= 0
                and self.runtime.lab_op_calls > max_lab_ops
            ):
                soft_output = {
                    'status': 'lab_op_budget_exhausted',
                    'error': f'Work-order lab operation budget ({max_lab_ops}) for this execution slice is exhausted.',
                    'instruction': (
                        'Stop calling plumb_lab_* tools immediately and return your already-observed '
                        'findings and any remaining gaps to the parent expert now.'
                    ),
                }
                self.runtime.transport.write({'id': message.get('id'), 'result': {
                    'success': False,
                    'contentItems': [{'type': 'inputText', 'text': json.dumps(soft_output, ensure_ascii=False)}],
                }})
                return
        call_id = f'subagent:{child.child_id}:{params["callId"]}'
        self.in_tool_call = True
        budget_stack = _push_active_runtime(self.runtime)
        try:
            output = self.runtime._base_call_tool(tool, params.get('arguments'), call_id)
            success = output.get('status') not in ('failed', 'blocked', 'cancelled')
        except RepositoryBusy as error:
            output = tool_busy_response(str(error))
            success = False
        except ToolArgumentError as error:
            output = error.result()
            success = False
        except (ExecutorError, ValueError, KeyError, TypeError) as error:
            output = {'status': 'failed', 'error': str(error)}
            success = False
        finally:
            _pop_active_runtime(budget_stack)
            self.in_tool_call = False
            self.runtime.last_turn_activity = time.monotonic()
        if (
            isinstance(output, dict)
            and output.get('code') == 'repository_busy'
            and output.get('retryable') is True
        ):
            from plumb.executor.host_calls import MAX_BUSY_QUOTA_REFUNDS

            refunded = int(getattr(self.runtime, '_busy_quota_refunds', 0))
            if refunded < MAX_BUSY_QUOTA_REFUNDS:
                self.runtime._busy_quota_refunds = refunded + 1
                if counted_child_call:
                    child.tool_calls_count = max(0, child.tool_calls_count - 1)
                else:
                    child.readonly_calls_count = max(0, child.readonly_calls_count - 1)
                if counted_lab_op:
                    self.runtime.lab_op_calls = max(0, int(getattr(self.runtime, 'lab_op_calls', 0)) - 1)
        view = model_result(tool, output, self.runtime.request.tool_result_projection)
        if counted_child_call and isinstance(view, dict):
            remaining = max(0, MAX_CHILD_TOOL_CALLS - child.tool_calls_count)
            ratio = child.tool_calls_count / MAX_CHILD_TOOL_CALLS
            if (ratio >= 0.90 or remaining <= 3) and (child.warn_tier < 90 or remaining <= 3):
                child.warn_tier = 90
                view = {
                    **view,
                    '_budget_notice': (
                        f'URGENT subagent budget notice ({child.tool_calls_count}/{MAX_CHILD_TOOL_CALLS}, '
                        f'{remaining} left): wrap up now and return concise findings to the parent.'
                    ),
                }
            elif ratio >= 0.75 and child.warn_tier < 75:
                child.warn_tier = 75
                view = {
                    **view,
                    '_budget_notice': (
                        f'Subagent budget notice ({child.tool_calls_count}/{MAX_CHILD_TOOL_CALLS}, '
                        f'{remaining} left): start converging and write your summary for the parent.'
                    ),
                }
        self.runtime.transport.write({'id': message.get('id'), 'result': {
            'success': success,
            'contentItems': [{'type': 'inputText', 'text': json.dumps(view, ensure_ascii=False)}],
        }})

    def _decline_control_request(self, message):
        responses = {
            'item/commandExecution/requestApproval': {'decision': 'decline'},
            'item/fileChange/requestApproval': {'decision': 'decline'},
            'item/permissions/requestApproval': {'permissions': {}, 'scope': 'turn'},
            'item/tool/requestUserInput': {'answers': {}},
        }
        method = message.get('method')
        if method in responses:
            self.runtime.transport.write({'id': message.get('id'), 'result': responses[method]})

    def _reject_tool(self, message):
        # Forked children inherit parent tool declarations and may invoke only bounded non-staging host tools.
        allowed = ', '.join(sorted(ALLOWED_CHILD_TOOLS))
        self.runtime.transport.write({'id': message.get('id'), 'result': {
            'success': False, 'contentItems': [{
                'type': 'inputText',
                'text': f'Child host tools permit only parent-authorized bounded analysis tools ({allowed}); '
                        'artifact staging, prerequisites, environment mutation, and nested subagents are forbidden.',
            }],
        }})

    def _fork_params(self, parent_thread):
        params = {
            'threadId': parent_thread,
            'ephemeral': True,
            'attachToSource': False,
            'excludeTurns': True,
            'cwd': self.runtime.request.session_dir,
            'permissions': 'plumb',
            'runtimeWorkspaceRoots': [],
            'threadSource': 'subAgentThreadSpawn',
        }
        return params

    def _owned(self, child_id):
        child = self.children.get(child_id)
        if child is None:
            raise ExecutorError('subagent_not_owned: child does not belong to this parent session.',
                                diagnostics={'error_kind': 'subagent_not_owned', 'child_id': child_id})
        return child

    @staticmethod
    def _result(child):
        result = {'child_id': child.child_id, 'status': child.status}
        if child.result is not None:
            result['result'] = {**child.result}
            if child.retry_error is not None:
                result['result']['retry_error'] = child.retry_error
        return result

    def _publish(self, child):
        err_val = child.result.get('error') if isinstance(child.result, dict) else None
        reason_val = child.result.get('stop_reason') if isinstance(child.result, dict) else None
        sig = (child.status, child.turn_id, repr(child.retry_error), repr(err_val), reason_val)
        if child._last_published_sig == sig:
            return
        child._last_published_sig = sig
        frame = {
            'phase': 'subagent', 'child_id': child.child_id, 'thread_id': child.thread_id,
            'turn_id': child.turn_id, 'expert_id': child.expert_id, 'status': child.status,
        }
        if child.retry_error is not None:
            frame['retry_error'] = child.retry_error
        if err_val is not None:
            frame['error'] = err_val
        self.runtime.transport.publish(frame)


def _thread_id(response):
    thread = response.get('thread', {}) if isinstance(response, dict) else {}
    value = thread.get('id')
    if not isinstance(value, str) or not value:
        raise ExecutorError('subagent_protocol_invalid: thread/fork returned no child thread id.')
    return value


def _turn_id(response):
    turn = response.get('turn', {}) if isinstance(response, dict) else {}
    return _required_turn_id(turn.get('id'))


def _required_turn_id(value):
    if not isinstance(value, str) or not value:
        raise ExecutorError('subagent_protocol_invalid: turn/start returned no child turn id.')
    return value


def _child_prompt(spec):
    roots = json.dumps(list(spec.read_roots), ensure_ascii=False)
    return ("You are a bounded Plumb child expert. Work strictly within the parent's authorized "
            f"scope ({spec.scope}) and roots {roots}. Do not create new targets, credentials, "
            "tools, or network access, do not stage final deliverables into PLUMB_SESSION_OUT, "
            "and do not spawn nested subagents. Return concise observations to the parent.\n\n"
            + spec.prompt)


def _terminal_status(provider_status, current_status):
    """Keep an interrupt a cancellation even when the server reports its final turn state."""
    if current_status == 'cancelled' or provider_status in ('interrupted', 'cancelled', 'canceled'):
        return 'cancelled'
    return 'completed' if provider_status == 'completed' else 'blocked'

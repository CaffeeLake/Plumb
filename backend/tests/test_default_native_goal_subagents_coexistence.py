"""Cross-component integration tests for default NativeGoalRuntime + SubagentBridge coexistence.

Covers:
1. Default activation of ``native_goal`` + ``subagents`` for ``vuln_code_exec`` and
   ``vuln_route_bypass`` in ordinary non-``/goal`` tasks (``Task.goal_criteria == ()``) without
   triggering top-level ``host:goal_verification``, while keeping the other 18 lightweight
   ``vuln_*`` experts single-turn in non-``/goal`` tasks.
2. End-to-end ``AppServerExecutor`` subprocess protocol flow: 4-wave ``thread/fork`` subagents +
   defensive ``thread/goal/clear`` on inherited child goals + automatic parent continuation +
   authoritative paused Delivery turn.
3. Slow subagent ``wait()`` cutoff at ``soft_deadline`` -> Stage 2 bounded ``packaging`` grace turn
   (with ``active_tool_budget_hook`` switched to ``packaging_deadline`` and ``plumb_subagent_spawn``
   blocked) -> Stage 3 ``delivery`` turn.
4. ``/pause`` -> ``/continue`` cross-process ``native_goal_resume`` with ``SUBAGENT_TOOLS`` contract
   compatibility and permanent ``child_usage_incomplete`` honest token accounting.
5. Single-turn ``turn/steer`` / ``[plumb-phase-report:...]`` no-tool exemption & continuation nudge.
6. Entry-point default ``app-server`` transport across local workspaces, explicit ``--transport exec``
   graceful fallback, and orphan ``takeover`` ``confirm_recovery_cleanup`` GC reconciliation.
7. ``PortBus`` ``static_slice_incomplete`` and ``pending_handoff_exposures`` projection for
   ordinary non-``/goal`` tasks.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import textwrap
import time
import unittest

from plumb.cli.main import _build_parser, _default_service_factory
from plumb.cli.terminal import Terminal
from plumb.contracts.executor import CapabilityRequest, FeatureSet, SessionRequest
from plumb.contracts.host_tools import session_read_spec
from plumb.contracts.io_registry import EXPERT_IO_REGISTRY, PortType
from plumb.executor.app_server import AppServerExecutor
from plumb.executor.codex import CodexExecutor
from plumb.executor.host_calls import active_tool_budget_hook
from plumb.kernel.agents import AGENTS, bind_runtime, prepare_agent
from plumb.kernel.artifact_staging import artifact_batch_submit_spec, artifact_submit_spec
from plumb.kernel.capability_requests import candidate_requests
from plumb.kernel.clock import ManualClock
from plumb.kernel.expert_policy import (
    expert_native_goal_enabled,
    expert_policy,
    expert_subagents_enabled,
)
from plumb.kernel.ids import IdSequencer
from plumb.kernel.lease import LeaseManager
from plumb.kernel.loop import KernelLoop
from plumb.kernel.native_goals import attach_native_goal, record_native_goal
from plumb.kernel.port_bus import PACKET_ACCEPTED, build_planner_view, publish_packet
from plumb.kernel.port_gate import extract_packet_capabilities_and_meta
from plumb.kernel.records import Session, Task, WorkOrder
from plumb.kernel.runtime_failures import confirm_recovery_cleanup
from plumb.kernel.session_requests import build_request
from plumb.kernel.store import KernelStore, Stored
from plumb.persistence.agent_runtime_gc import prune_workspace_runtime
from plumb.persistence.evidence_store import EvidenceStore
from plumb.persistence.repository import Repository
from plumb.persistence.session_runtime import SessionRuntime
from plumb.runtime_boot import configure_runtime
from plumb.workflow.conductor.convergence import is_converged
from plumb.workflow.conductor.goal_acceptance import goal_summary
from plumb.workflow.conductor.lead_knowledge import role_lines


EXPERTS_ROOT = (
    Path(__file__).resolve().parents[1]
    / 'src/plumb/modules/knowledge/content/experts'
)


class _StubHostTools:
    config = None

    def _specs(self, _grant, _work, _session):
        return (
            session_read_spec(),
            {
                'type': 'function',
                'name': 'plumb_lab_stage_capability',
                'description': 'Stage helper script.',
                'inputSchema': {'type': 'object', 'properties': {}},
            },
            {
                'type': 'function',
                'name': 'plumb_lab_run',
                'description': 'Run bounded command.',
                'inputSchema': {'type': 'object', 'properties': {}},
            },
            artifact_submit_spec(),
            artifact_batch_submit_spec(),
        )

    def attach(self, request, _work=None, _session=None):
        from dataclasses import replace

        return replace(
            request,
            dynamic_tools=self._specs(None, None, None),
            call_tool=lambda name, args, cid: {'status': 'succeeded', 'tool': name, 'call_id': cid},
        )


def _write_fake_codex_binary(directory: Path, scenario_path: Path) -> Path:
    """Create a real executable Python fake ``codex app-server`` driving stdio JSON-RPC."""
    script = directory / 'fake-codex'
    code = f"""#!{sys.executable}
import json
import pathlib
import sys
import time

SCENARIO = json.loads(pathlib.Path({str(scenario_path)!r}).read_text(encoding='utf-8'))
STATE_FILE = pathlib.Path({str(directory / 'server_state.json')!r})
ARGS_LOG = pathlib.Path({str(directory / 'args_log.jsonl')!r})

with ARGS_LOG.open('a', encoding='utf-8') as fh:
    fh.write(json.dumps(sys.argv[1:]) + '\\n')

def load_persisted():
    if STATE_FILE.is_file():
        return json.loads(STATE_FILE.read_text(encoding='utf-8'))
    return {{'goals': {{}}, 'turn_seq': 0, 'child_seq': 0, 'cleared_children': [], 'events': []}}

def save_persisted(st):
    STATE_FILE.write_text(json.dumps(st), encoding='utf-8')

def send(obj):
    sys.stdout.write(json.dumps(obj) + '\\n')
    sys.stdout.flush()

st = load_persisted()
mode = SCENARIO['mode']
pending_calls = {{}}
next_req_id = 1000
active_turns = set()
parent_turns_run = 0

def call_host_tool(thread_id, turn_id, tool, arguments=None, tag=''):
    global next_req_id
    req_id = f'srv-{{next_req_id}}'
    next_req_id += 1
    call_id = f'call-{{req_id}}'
    pending_calls[req_id] = {{
        'thread_id': thread_id,
        'turn_id': turn_id,
        'tool': tool,
        'tag': tag,
    }}
    send({{
        'id': req_id,
        'method': 'item/tool/call',
        'params': {{
            'threadId': thread_id,
            'turnId': turn_id,
            'callId': call_id,
            'tool': tool,
            'arguments': arguments or {{}},
        }},
    }})

def emit_usage(thread_id, turn_id, total_tok, last_tok):
    send({{
        'method': 'thread/tokenUsage/updated',
        'params': {{
            'threadId': thread_id,
            'turnId': turn_id,
            'tokenUsage': {{
                'total': {{
                    'inputTokens': total_tok,
                    'cachedInputTokens': 0,
                    'outputTokens': 10,
                    'reasoningOutputTokens': 0,
                    'totalTokens': total_tok + 10,
                }},
                'last': {{
                    'inputTokens': last_tok,
                    'cachedInputTokens': 0,
                    'outputTokens': 10,
                    'reasoningOutputTokens': 0,
                    'totalTokens': last_tok + 10,
                }},
            }},
        }},
    }})

def complete_turn(thread_id, turn_id, text, *, total_tok=100, last_tok=50, auto_next=False):
    active_turns.discard((thread_id, turn_id))
    item = {{
        'type': 'agentMessage',
        'id': f'msg-{{turn_id}}',
        'phase': 'final_answer',
        'text': text,
    }}
    send({{
        'method': 'item/completed',
        'params': {{'threadId': thread_id, 'turnId': turn_id, 'item': item}},
    }})
    emit_usage(thread_id, turn_id, total_tok, last_tok)
    send({{
        'method': 'turn/completed',
        'params': {{
            'threadId': thread_id,
            'turnId': turn_id,
            'turn': {{'id': turn_id, 'status': 'completed', 'error': None, 'items': [item]}},
        }},
    }})
    goal = st['goals'].get(thread_id)
    if auto_next and goal and goal.get('status') == 'active':
        start_auto_turn(thread_id)

def start_auto_turn(thread_id):
    global parent_turns_run
    st['turn_seq'] += 1
    save_persisted(st)
    turn_id = f'auto-turn-{{st["turn_seq"]}}'
    parent_turns_run += 1
    active_turns.add((thread_id, turn_id))
    send({{
        'method': 'turn/started',
        'params': {{'threadId': thread_id, 'turnId': turn_id, 'turn': {{'id': turn_id}}}},
    }})
    if mode == 'four_wave':
        call_host_tool(thread_id, turn_id, 'plumb_artifact_submit_batch', {{}}, tag='auto_stage')

for raw_line in sys.stdin:
    line = raw_line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get('method')
    msg_id = msg.get('id')
    params = msg.get('params') or {{}}

    # Host response to our item/tool/call request
    if method is None and msg_id in pending_calls:
        info = pending_calls.pop(msg_id)
        th = info['thread_id']
        tu = info['turn_id']
        tag = info['tag']
        res_body = msg.get('result') or {{}}
        content_text = ''
        items = res_body.get('contentItems') or []
        if items and isinstance(items[0], dict):
            content_text = items[0].get('text') or ''

        if mode == 'four_wave':
            if tag == 'parent_spawn':
                parsed = json.loads(content_text)
                child_id = parsed['child_id']
                call_host_tool(th, tu, 'plumb_subagent_wait', {{'child_id': child_id}}, tag='parent_wait')
            elif tag == 'child_lab':
                complete_turn(th, tu, json.dumps({{'cluster': 'w2_1', 'candidates': ['pt-1']}}), total_tok=30, last_tok=30)
            elif tag == 'parent_wait':
                # Finish turn 1 with interim prose (NO JSON!), relying on active Goal auto-continuation!
                complete_turn(th, tu, 'Wave 2 shard completed; proceeding to packaging.', total_tok=80, last_tok=80, auto_next=True)
            elif tag == 'auto_stage':
                complete_turn(
                    th, tu,
                    json.dumps({{'work_order_id': 'wo-1', 'status': 'complete', 'summary': 'candidate ready'}}),
                    total_tok=140, last_tok=60, auto_next=False,
                )

        elif mode == 'packaging_grace':
            if tag == 'parent_spawn_slow_1':
                parsed = json.loads(content_text)
                st['slow_child_1'] = parsed['child_id']
                save_persisted(st)
                call_host_tool(th, tu, 'plumb_subagent_spawn', {{'expert_id': 'vuln_route_bypass', 'prompt': 'audit mf03'}}, tag='parent_spawn_slow_2')
            elif tag == 'parent_spawn_slow_2':
                parsed = json.loads(content_text)
                st['slow_child_2'] = parsed['child_id']
                save_persisted(st)
                call_host_tool(th, tu, 'plumb_subagent_wait', {{'child_id': st['slow_child_1']}}, tag='parent_wait_slow_1')
            elif tag == 'parent_wait_slow_1':
                st['events'].append({{'wait_result_1': json.loads(content_text)}})
                save_persisted(st)
                call_host_tool(th, tu, 'plumb_subagent_wait', {{'child_id': st['slow_child_2']}}, tag='parent_wait_slow_2')
            elif tag == 'parent_wait_slow_2':
                st['events'].append({{'wait_result_2': json.loads(content_text)}})
                save_persisted(st)
                complete_turn(th, tu, 'Soft deadline reached while waiting on both stragglers.', total_tok=70, last_tok=70)
            elif tag == 'pkg_try_spawn':
                st['events'].append({{'pkg_spawn_rejected': not res_body.get('success', True), 'msg': content_text}})
                save_persisted(st)
                call_host_tool(th, tu, 'plumb_subagent_list', {{}}, tag='pkg_list_children')
            elif tag == 'pkg_list_children':
                st['events'].append({{'pkg_list_result': json.loads(content_text), 'success': res_body.get('success')}})
                save_persisted(st)
                call_host_tool(th, tu, 'plumb_lab_run', {{'cmd': 'package_static_audit.py'}}, tag='pkg_lab_run')
            elif tag == 'pkg_lab_run':
                st['events'].append({{'pkg_lab_result': json.loads(content_text), 'success': res_body.get('success')}})
                save_persisted(st)
                call_host_tool(th, tu, 'plumb_artifact_submit_batch', {{}}, tag='pkg_stage')
            elif tag == 'pkg_stage':
                complete_turn(th, tu, 'Baseline packaged and staged in packaging window.', total_tok=110, last_tok=40)
            elif tag == 'deliv_try_lab':
                st['events'].append({{'deliv_lab_rejected': not res_body.get('success', True)}})
                save_persisted(st)
                complete_turn(
                    th, tu,
                    json.dumps({{'work_order_id': 'wo-pkg', 'status': 'complete', 'summary': 'packaged cleanly'}}),
                    total_tok=130, last_tok=20,
                )

        elif mode == 'pause_resume':
            if tag == 'run1_spawn':
                parsed = json.loads(content_text)
                call_host_tool(th, tu, 'plumb_subagent_wait', {{'child_id': parsed['child_id']}}, tag='run1_wait')
            elif tag == 'run1_child_read':
                complete_turn(th, tu, 'child shard ok', total_tok=25, last_tok=25)
            elif tag == 'run1_wait':
                complete_turn(th, tu, 'Wave 1 done before operator pause.', total_tok=100, last_tok=100, auto_next=False)
            elif tag == 'run2_read':
                complete_turn(
                    th, tu,
                    json.dumps({{'work_order_id': 'wo-pr', 'status': 'complete', 'summary': 'resumed & done'}}),
                    total_tok=160, last_tok=60,
                )

        elif mode == 'steer_nudge':
            if tag == 'nudged_tool':
                complete_turn(
                    th, tu,
                    json.dumps({{'work_order_id': 'wo-steer', 'status': 'complete', 'summary': 'nudged ok'}}),
                    total_tok=90, last_tok=50,
                )
        continue

    if method == 'initialize':
        send({{'id': msg_id, 'result': {{'userAgent': 'codex-cli/0.166.0-fake'}}}})
    elif method == 'thread/start':
        th_id = 'th-parent-1'
        codex_home = pathlib.Path(__import__('os').environ.get('CODEX_HOME', '.'))
        sessions_dir = codex_home / 'sessions'
        sessions_dir.mkdir(parents=True, exist_ok=True)
        rollout = sessions_dir / f'{{th_id}}.jsonl'
        rollout.write_text('{{}}\\n', encoding='utf-8')
        send({{'id': msg_id, 'result': {{'thread': {{'id': th_id, 'path': str(rollout)}}}}}})
    elif method == 'thread/resume':
        th_id = params['threadId']
        codex_home = pathlib.Path(__import__('os').environ.get('CODEX_HOME', '.'))
        rollout = codex_home / 'sessions' / f'{{th_id}}.jsonl'
        rollout.parent.mkdir(parents=True, exist_ok=True)
        rollout.write_text('{{}}\\n', encoding='utf-8')
        send({{'id': msg_id, 'result': {{'thread': {{'id': th_id, 'path': str(rollout)}}}}}})
        if mode == 'pause_resume':
            # Emit cold-resume cumulative total before turn/start to test usage baseline preservation
            emit_usage(th_id, 'pre-resume-turn', 100, 0)
    elif method == 'thread/fork':
        st['child_seq'] += 1
        child_th = f'th-child-{{st["child_seq"]}}'
        if SCENARIO.get('leak_goal_on_fork'):
            parent_goal = st['goals'].get(params['threadId'])
            if parent_goal:
                st['goals'][child_th] = dict(parent_goal)
        save_persisted(st)
        send({{'id': msg_id, 'result': {{'thread': {{'id': child_th}}}}}})
    elif method == 'thread/goal/get':
        th_id = params['threadId']
        send({{'id': msg_id, 'result': {{'goal': st['goals'].get(th_id)}}}})
    elif method == 'thread/goal/set':
        th_id = params['threadId']
        existing = st['goals'].get(th_id) or {{
            'createdAt': '2026-12-29T00:00:00Z',
            'objective': params.get('objective', ''),
            'tokensUsed': 0,
            'timeUsedSeconds': 0,
            'tokenBudget': None,
        }}
        updated = {{**existing, 'status': params['status']}}
        if 'objective' in params:
            updated['objective'] = params['objective']
        st['goals'][th_id] = updated
        save_persisted(st)
        send({{'id': msg_id, 'result': {{'goal': updated}}}})
        send({{'method': 'thread/goal/updated', 'params': {{'threadId': th_id, 'goal': updated}}}})
    elif method == 'thread/goal/clear':
        th_id = params['threadId']
        if th_id.startswith('th-child-'):
            st['cleared_children'].append(th_id)
        st['goals'].pop(th_id, None)
        save_persisted(st)
        send({{'id': msg_id, 'result': {{}}}})
        send({{'method': 'thread/goal/cleared', 'params': {{'threadId': th_id}}}})
    elif method == 'turn/interrupt':
        th_id, tu_id = params['threadId'], params['turnId']
        active_turns.discard((th_id, tu_id))
        send({{'id': msg_id, 'result': {{}}}})
        send({{
            'method': 'turn/completed',
            'params': {{
                'threadId': th_id,
                'turnId': tu_id,
                'turn': {{'id': tu_id, 'status': 'interrupted', 'error': None, 'items': []}},
            }},
        }})
    elif method == 'turn/steer':
        th_id = params['threadId']
        tu_id = params['expectedTurnId']
        send({{'id': msg_id, 'result': {{'turnId': tu_id}}}})
        if mode == 'steer_nudge':
            # Complete the steered turn with ONLY a phase report (0 tool calls) and do NOT auto-start next turn!
            complete_turn(th_id, tu_id, '[plumb-phase-report:req-1] Wave 1 in progress.', total_tok=40, last_tok=40, auto_next=False)
    elif method == 'turn/start':
        th_id = params['threadId']
        st['turn_seq'] += 1
        save_persisted(st)
        tu_id = f'turn-{{st["turn_seq"]}}'
        active_turns.add((th_id, tu_id))
        prompt_text = (params.get('input') or [{{}}])[0].get('text', '')
        has_schema = 'outputSchema' in params
        send({{'id': msg_id, 'result': {{'turn': {{'id': tu_id}}}}}})
        send({{'method': 'turn/started', 'params': {{'threadId': th_id, 'turnId': tu_id, 'turn': {{'id': tu_id}}}}}})

        if th_id.startswith('th-child-'):
            if mode == 'four_wave':
                # Emit 40 streaming deltas to verify zero per-delta phase='subagent' fsync storm!
                for _d in range(40):
                    send({{
                        'method': 'item/agentMessage/delta',
                        'params': {{'threadId': th_id, 'turnId': tu_id, 'itemId': 'cmsg-fw', 'delta': '.'}},
                    }})
                call_host_tool(th_id, tu_id, 'plumb_lab_run', {{'cmd': 'audit_shard'}}, tag='child_lab')
            elif mode == 'packaging_grace':
                if th_id == 'th-child-1':
                    # Phased item/started sets allow_legacy_deltas=False; interrupted delta must still survive!
                    send({{
                        'method': 'item/started',
                        'params': {{
                            'threadId': th_id,
                            'turnId': tu_id,
                            'item': {{'type': 'agentMessage', 'id': 'cmsg-1', 'phase': 'final_answer', 'text': ''}},
                        }},
                    }})
                    send({{
                        'method': 'item/agentMessage/delta',
                        'params': {{'threadId': th_id, 'turnId': tu_id, 'itemId': 'cmsg-1', 'delta': 'phased shard-1 summary'}},
                    }})
                else:
                    send({{
                        'method': 'item/agentMessage/delta',
                        'params': {{'threadId': th_id, 'turnId': tu_id, 'itemId': 'cmsg-2', 'delta': 'legacy shard-2 summary'}},
                    }})
            elif mode == 'pause_resume':
                call_host_tool(th_id, tu_id, 'plumb_session_read', {{}}, tag='run1_child_read')
        else:
            parent_turns_run += 1
            if 'Host pre-finalization packaging window:' in prompt_text:
                # Stage 2 Packaging turn: test that subagent spawn is blocked while lab_run works!
                call_host_tool(th_id, tu_id, 'plumb_subagent_spawn', {{'expert_id': 'vuln_code_exec', 'prompt': 'extra'}}, tag='pkg_try_spawn')
            elif has_schema:
                st['events'].append({{'final_prompt': prompt_text}})
                save_persisted(st)
                if mode == 'packaging_grace':
                    call_host_tool(th_id, tu_id, 'plumb_lab_run', {{'cmd': 'forbidden_in_delivery'}}, tag='deliv_try_lab')
                elif mode == 'four_wave':
                    complete_turn(
                        th_id, tu_id,
                        json.dumps({{'work_order_id': 'wo-1', 'status': 'complete', 'summary': 'final authoritative'}}),
                        total_tok=180, last_tok=40,
                    )
                elif mode == 'pause_resume':
                    complete_turn(
                        th_id, tu_id,
                        json.dumps({{'work_order_id': 'wo-pr', 'status': 'complete', 'summary': 'final after resume'}}),
                        total_tok=200, last_tok=40,
                    )
                elif mode == 'steer_nudge':
                    complete_turn(
                        th_id, tu_id,
                        json.dumps({{'work_order_id': 'wo-steer', 'status': 'complete', 'summary': 'final after steer'}}),
                        total_tok=120, last_tok=30,
                    )
            else:
                if mode == 'four_wave':
                    call_host_tool(th_id, tu_id, 'plumb_subagent_spawn', {{'expert_id': 'vuln_code_exec', 'prompt': 'audit w2_1'}}, tag='parent_spawn')
                elif mode == 'packaging_grace':
                    call_host_tool(th_id, tu_id, 'plumb_subagent_spawn', {{'expert_id': 'vuln_route_bypass', 'prompt': 'audit mf02'}}, tag='parent_spawn_slow_1')
                elif mode == 'pause_resume':
                    if SCENARIO.get('run_phase') == 2:
                        call_host_tool(th_id, tu_id, 'plumb_session_read', {{}}, tag='run2_read')
                    else:
                        call_host_tool(th_id, tu_id, 'plumb_subagent_spawn', {{'expert_id': 'vuln_code_exec', 'prompt': 'w1'}}, tag='run1_spawn')
                elif mode == 'steer_nudge':
                    if 'Continue the authorized research workflow' in prompt_text:
                        call_host_tool(th_id, tu_id, 'plumb_session_read', {{}}, tag='nudged_tool')
                    # Otherwise wait for turn/steer from host!
"""
    script.write_text(textwrap.dedent(code), encoding='utf-8')
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


class DefaultNativeGoalSubagentsCoexistenceTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._prev_codex_home = os.environ.get('CODEX_HOME')
        host_codex_home = self.root / 'host-codex-home'
        host_codex_home.mkdir()
        (host_codex_home / 'auth.json').write_text('{}', encoding='utf-8')
        os.environ['CODEX_HOME'] = str(host_codex_home)
        self.repo = Repository(self.root / 'store.db')
        self.store = KernelStore(self.repo)
        self.evidence = EvidenceStore(self.root / 'evidence')
        self.clock = ManualClock()
        self.ids = IdSequencer()

    def tearDown(self):
        if self._prev_codex_home is None:
            os.environ.pop('CODEX_HOME', None)
        else:
            os.environ['CODEX_HOME'] = self._prev_codex_home
        self._tmp.cleanup()

    def _mount_fn(self):
        def fake_mount(*, product_id=None, task_id=None):
            _ = product_id, task_id
            return {
                'experts': [
                    {'expert_id': 'vuln_code_exec', 'path': str(EXPERTS_ROOT / 'vuln_code_exec')},
                    {'expert_id': 'vuln_route_bypass', 'path': str(EXPERTS_ROOT / 'vuln_route_bypass')},
                    {'expert_id': 'vuln_deserialization', 'path': str(EXPERTS_ROOT / 'vuln_deserialization')},
                    {'expert_id': 'review_falsifier', 'path': str(EXPERTS_ROOT / 'review_falsifier')},
                ],
            }
        return fake_mount

    def test_01_ordinary_non_goal_task_defaults_two_experts_to_native_goal_without_top_level_goal_mode(self):
        vce_dir = EXPERTS_ROOT / 'vuln_code_exec'
        vrb_dir = EXPERTS_ROOT / 'vuln_route_bypass'
        vdes_dir = EXPERTS_ROOT / 'vuln_deserialization'

        # Frontmatter policy check
        self.assertTrue(expert_native_goal_enabled(vce_dir))
        self.assertTrue(expert_native_goal_enabled(vrb_dir))
        self.assertFalse(expert_native_goal_enabled(vdes_dir))
        self.assertTrue(expert_subagents_enabled(vce_dir))
        self.assertTrue(expert_subagents_enabled(vrb_dir))
        self.assertTrue(expert_policy({'path': str(vce_dir)})['native_goal'])
        self.assertTrue(expert_policy({'path': str(vrb_dir)})['native_goal'])
        self.assertFalse(expert_policy({'path': str(vdes_dir)})['native_goal'])

        # Ordinary non-/goal task (Task.goal_criteria == ())
        task_id = 'task-ordinary-tui'
        self.store.create_task(Task(
            task_id, 'prod-1', 'audit target workspace', 'authorized', 'simulation',
            goal_criteria=(),
        ))
        executor = AppServerExecutor(executable=sys.executable, model='gpt-5.4')
        kernel = KernelLoop(
            store=self.store,
            executor=executor,
            lease_manager=LeaseManager(self.store, self.clock),
            evidence_store=self.evidence,
            clock=self.clock,
            ids=self.ids,
            mount=self._mount_fn(),
            product_id='prod-1',
            host_tools=_StubHostTools(),
        )

        for idx, eid in enumerate(('vuln_code_exec', 'vuln_route_bypass'), 1):
            wo_id = f'wo-ord-{idx}'
            sess_id = f'sess-ord-{idx}'
            wo = WorkOrder(wo_id, task_id, 'audit', ('c1',), eid, operation='research', research_stage='dag:s10')
            self.store.create_work_order(wo)
            self.store.create_session(Session(sess_id, wo_id, task_id, 'expert', 'running'))
            prepare_agent(self.store, self.ids, sess_id, eid)

            sess_dir = self.root / sess_id
            sess_dir.mkdir()
            (sess_dir / 'AGENTS.md').write_text((EXPERTS_ROOT / eid / 'AGENTS.md').read_text(encoding='utf-8'), encoding='utf-8')
            tp = sess_dir / 'taskpack.json'
            tp.write_text('{}', encoding='utf-8')

            req = build_request(
                kernel, task_id, sess_id, sess_dir, tp,
                prompt='audit', output_schema={'type': 'object', 'required': ('status',)}, role='expert',
            )
            self.assertIsNotNone(req.capability_request)
            self.assertEqual(req.capability_request.transport, 'app-server')
            self.assertIn('subagents', req.capability_request.features.required)
            self.assertIn('native_goal', req.capability_request.features.required)
            self.assertEqual(req.soft_timeout_s, 4200.0)
            self.assertEqual(req.timeout_s, 5400.0)
            self.assertEqual(req.max_tool_calls, 260)

            # Preflight candidate_requests must match 1:1 and succeed deterministically
            cand_reqs = list(candidate_requests(kernel, self.store, wo))
            self.assertIn('subagents', cand_reqs[0][1].capability_request.features.required)
            self.assertIn('native_goal', cand_reqs[0][1].capability_request.features.required)
            preflight_receipt = executor.preflight(cand_reqs[0][1])
            self.assertEqual(preflight_receipt['status'], 'verified')
            self.assertIn('subagents', preflight_receipt['features'])
            self.assertIn('native_goal', preflight_receipt['features'])

        # Other lightweight static expert stays single-turn in ordinary non-/goal task
        wo_des = WorkOrder('wo-des', task_id, 'audit', ('c1',), 'vuln_deserialization', operation='research')
        self.store.create_work_order(wo_des)
        self.store.create_session(Session('sess-des', 'wo-des', task_id, 'expert', 'running'))
        sess_des = self.root / 'sess-des'
        sess_des.mkdir()
        (sess_des / 'AGENTS.md').write_text((vdes_dir / 'AGENTS.md').read_text(encoding='utf-8'), encoding='utf-8')
        tp_des = sess_des / 'taskpack.json'
        tp_des.write_text('{}', encoding='utf-8')
        req_des = build_request(
            kernel, task_id, 'sess-des', sess_des, tp_des,
            prompt='audit', output_schema={'type': 'object'}, role='expert',
        )
        self.assertIsNone(req_des.capability_request)

        # Non-author exclusions (delivery_repair, exit_review_for, :challenge, review_*) stay excluded
        for suffix, kwargs in (
            ('repair', {'expert_id': 'vuln_code_exec', 'acceptance_scope': 'delivery_repair'}),
            ('exitrev', {'expert_id': 'vuln_code_exec', 'exit_review_for': 'wo-ord-1'}),
            ('chal', {'expert_id': 'vuln_code_exec', 'research_stage': 'dag:s10:challenge'}),
            ('rev', {'expert_id': 'review_falsifier'}),
        ):
            wo_ex = WorkOrder(f'wo-{suffix}', task_id, 'check', ('c1',), operation='research', **kwargs)
            self.store.create_work_order(wo_ex)
            self.store.create_session(Session(f'sess-{suffix}', f'wo-{suffix}', task_id, 'expert', 'running'))
            sdir = self.root / f'sess-{suffix}'
            sdir.mkdir()
            tp_ex = sdir / 'taskpack.json'
            tp_ex.write_text('{}', encoding='utf-8')
            req_ex = build_request(
                kernel, task_id, f'sess-{suffix}', sdir, tp_ex,
                prompt='check', output_schema={'type': 'object'}, role='expert',
            )
            self.assertIsNone(req_ex.capability_request)

        # Top-level task remains a non-goal task (zero host:goal_verification pollution)
        self.assertEqual(self.store.load_task(task_id).record.goal_criteria, ())
        self.assertIsNone(goal_summary(self.store, task_id))
        t_ord = self.store.load_task(task_id)
        self.store.save_task(Stored(t_ord.record.with_status('completed'), t_ord.revision))
        self.assertTrue(is_converged(self.store, task_id))

    def test_02_end_to_end_four_wave_coexistence_and_child_inherited_goal_clear(self):
        scenario_file = self.root / 'scenario_fw.json'
        scenario_file.write_text(json.dumps({'mode': 'four_wave', 'leak_goal_on_fork': True}), encoding='utf-8')
        fake_codex = _write_fake_codex_binary(self.root, scenario_file)

        sess_dir = self.root / 'sess-fw'
        agent_dir = self.root / 'agent-fw'
        sess_dir.mkdir()
        agent_dir.mkdir()
        (sess_dir / 'AGENTS.md').write_text('Four-wave audit\n', encoding='utf-8')
        tp = sess_dir / 'taskpack.json'
        tp.write_text('{}', encoding='utf-8')

        published_frames = []
        tool_calls = []

        def host_call(name, args, call_id):
            tool_calls.append((name, call_id))
            if name == 'plumb_artifact_submit_batch':
                return {'status': 'succeeded', 'evidence_ids': ['staged-artifact-1']}
            return {'status': 'succeeded', 'stdout': 'ok', 'host_observation_id': f'obs-{len(tool_calls)}'}

        executor = AppServerExecutor(executable=str(fake_codex), model='gpt-5.4')
        request = SessionRequest(
            task_id='task-fw',
            session_dir=str(sess_dir),
            taskpack_path=str(tp),
            prompt='Run 4-wave RCE audit',
            output_schema={
                'type': 'object',
                'required': ['work_order_id', 'status', 'summary'],
                'properties': {
                    'work_order_id': {'type': 'string'},
                    'status': {'type': 'string'},
                    'summary': {'type': 'string'},
                },
                'additionalProperties': False,
            },
            scope='authorized',
            role='expert',
            allowed_read_roots=(str(sess_dir),),
            agent_dir=str(agent_dir),
            agent_id='agent-fw-1',
            max_lab_ops=25,
            dynamic_tools=_StubHostTools()._specs(None, None, None),
            call_tool=host_call,
            publish_runtime=published_frames.append,
            capability_request=CapabilityRequest(
                transport='app-server',
                features=FeatureSet(
                    required=('subagents', 'native_goal'),
                    parameters=(('native_goal_objective', 'Complete work order wo-1.'),),
                ),
            ),
        )
        result = executor.run(request)
        self.assertIsNone(result.stop_reason)
        self.assertEqual(result.output, {
            'work_order_id': 'wo-1',
            'status': 'complete',
            'summary': 'final authoritative',
        })
        # Child usage uncovered -> honest incomplete marker
        self.assertFalse(result.usage.complete)
        self.assertIn('child_usage_uncovered', result.usage_diagnostics.get('reason_codes', ()))

        # Verify CLI received -c features.goals=true and inherited child goal was defensively cleared
        cli_args = json.loads((self.root / 'args_log.jsonl').read_text(encoding='utf-8').splitlines()[0])
        self.assertIn('features.goals=true', cli_args)
        server_state = json.loads((self.root / 'server_state.json').read_text(encoding='utf-8'))
        self.assertEqual(server_state['cleared_children'], ['th-child-1'])
        # 40 child token deltas MUST NOT trigger 40 phase='subagent' receipts (at most 3 lifecycle frames)!
        subagent_frames = [f for f in published_frames if f.get('phase') == 'subagent']
        self.assertLessEqual(len(subagent_frames), 3)
        self.assertTrue(any('do NOT re-stage' in ev.get('final_prompt', '') for ev in server_state['events']))
        self.assertTrue(any(f.get('phase') == 'finished' and f.get('cleanup_confirmed') is True for f in published_frames))

    def test_03_soft_deadline_wait_cutoff_and_stage2_packaging_grace(self):
        scenario_file = self.root / 'scenario_pkg.json'
        scenario_file.write_text(json.dumps({'mode': 'packaging_grace'}), encoding='utf-8')
        fake_codex = _write_fake_codex_binary(self.root, scenario_file)

        sess_dir = self.root / 'sess-pkg'
        agent_dir = self.root / 'agent-pkg'
        sess_dir.mkdir()
        agent_dir.mkdir()
        (sess_dir / 'AGENTS.md').write_text('Route bypass audit\n', encoding='utf-8')
        tp = sess_dir / 'taskpack.json'
        tp.write_text('{}', encoding='utf-8')

        published_frames = []
        observed_pkg_remaining = []

        def host_call(name, args, call_id):
            if name == 'plumb_lab_run' and (args or {}).get('cmd') == 'package_static_audit.py':
                rem, cutoff_fn, total_b, has_soft = active_tool_budget_hook()
                observed_pkg_remaining.append((rem, cutoff_fn(), total_b, has_soft))
                return {'status': 'succeeded', 'exit_code': 0, 'stdout': 'packaged ok'}
            if name == 'plumb_artifact_submit_batch':
                return {'status': 'succeeded', 'evidence_ids': ['staged-artifact-pkg-1']}
            return {'status': 'succeeded'}

        executor = AppServerExecutor(executable=str(fake_codex), model='gpt-5.4')
        request = SessionRequest(
            task_id='task-pkg',
            session_dir=str(sess_dir),
            taskpack_path=str(tp),
            prompt='Audit mf01..mf12',
            output_schema={
                'type': 'object',
                'required': ['work_order_id', 'status', 'summary'],
                'properties': {
                    'work_order_id': {'type': 'string'},
                    'status': {'type': 'string'},
                    'summary': {'type': 'string'},
                },
                'additionalProperties': False,
            },
            scope='authorized',
            role='expert',
            allowed_read_roots=(str(sess_dir),),
            agent_dir=str(agent_dir),
            agent_id='agent-pkg-1',
            soft_timeout_s=0.25,
            timeout_s=20.0,
            dynamic_tools=_StubHostTools()._specs(None, None, None),
            call_tool=host_call,
            publish_runtime=published_frames.append,
            capability_request=CapabilityRequest(
                transport='app-server',
                features=FeatureSet(
                    required=('subagents', 'native_goal'),
                    parameters=(('native_goal_objective', 'Complete work order wo-pkg.'),),
                ),
            ),
        )
        result = executor.run(request)
        self.assertIsNone(result.stop_reason)
        self.assertEqual(result.output['status'], 'complete')

        # Verify packaging phase fired, subagent spawn was rejected in Stage 2,
        # plumb_lab_run had positive remaining budget (NOT 0.0s clipped by expired soft_deadline!),
        # and plumb_lab_run was rejected in Stage 3 delivery turn.
        self.assertTrue(any(f.get('phase') == 'native-goal-packaging' for f in published_frames))
        self.assertEqual(len(observed_pkg_remaining), 1)
        rem_s, is_cut, _tot, has_soft = observed_pkg_remaining[0]
        self.assertGreater(rem_s, 1.0)
        self.assertFalse(is_cut)
        self.assertFalse(has_soft)

        server_state = json.loads((self.root / 'server_state.json').read_text(encoding='utf-8'))
        events = server_state['events']
        wait_ev_1 = next(e['wait_result_1'] for e in events if 'wait_result_1' in e)
        wait_ev_2 = next(e['wait_result_2'] for e in events if 'wait_result_2' in e)
        for wait_ev, expected_partial in (
            (wait_ev_1, 'phased shard-1 summary'),
            (wait_ev_2, 'legacy shard-2 summary'),
        ):
            self.assertEqual(wait_ev['status'], 'cancelled')
            wait_inner = wait_ev.get('result') or {}
            self.assertEqual(wait_inner.get('stop_reason'), 'parent_slice_soft_deadline')
            self.assertEqual(wait_inner.get('partial_text'), expected_partial)
        self.assertTrue(any(e.get('pkg_spawn_rejected') is True for e in events))
        pkg_list_ev = next(e['pkg_list_result'] for e in events if 'pkg_list_result' in e)
        self.assertEqual(len(pkg_list_ev.get('children', [])), 2)
        self.assertTrue(all(c.get('status') == 'cancelled' for c in pkg_list_ev['children']))
        self.assertTrue(any(e.get('pkg_lab_result', {}).get('status') == 'succeeded' for e in events))
        self.assertTrue(any(e.get('deliv_lab_rejected') is True for e in events))

    def test_04_pause_and_continue_preserves_subagent_tool_contract_and_honest_child_usage(self):
        scenario_file = self.root / 'scenario_pr.json'
        scenario_file.write_text(json.dumps({'mode': 'pause_resume', 'run_phase': 1}), encoding='utf-8')
        fake_codex = _write_fake_codex_binary(self.root, scenario_file)

        task_id = 'task-pr-ord'
        self.store.create_task(Task(
            task_id, 'prod-1', 'audit', 'authorized', 'simulation',
            status='pausing', goal_criteria=(),
        ))
        wo = WorkOrder('wo-pr', task_id, 'audit', ('c1',), 'vuln_code_exec', operation='research')
        self.store.create_work_order(wo)
        self.store.create_session(Session('sess-pr-1', 'wo-pr', task_id, 'expert', 'running'))
        agent_info = prepare_agent(self.store, self.ids, 'sess-pr-1', 'vuln_code_exec')
        agent_id = agent_info['agent_id']
        agent_dir = Path(agent_info['agent_dir'])
        agent_dir.mkdir(parents=True, exist_ok=True)

        sess1_dir = self.root / 'sess-pr-1'
        sess1_dir.mkdir()
        (sess1_dir / 'AGENTS.md').write_text((EXPERTS_ROOT / 'vuln_code_exec/AGENTS.md').read_text(encoding='utf-8'), encoding='utf-8')
        tp1 = sess1_dir / 'taskpack.json'
        tp1.write_text('{}', encoding='utf-8')

        pause_flag = {'paused': False}

        def on_frame_1(event):
            if event.get('phase') in ('thread', 'turn'):
                bind_runtime(self.store, 'sess-pr-1', event)
            if event.get('phase') in ('native-goal', 'native-goal-thread'):
                payload = (
                    {'action': 'running', 'thread_id': event.get('thread_id'), 'cleanup_confirmed': False}
                    if event['phase'] == 'native-goal-thread' else event
                )
                record_native_goal(self.store, 'sess-pr-1', payload)
            if event.get('phase') == 'native-goal-turn' and event.get('event') == 'completed':
                pause_flag['paused'] = True

        executor = AppServerExecutor(executable=str(fake_codex), model='gpt-5.4')
        base_req1 = SessionRequest(
            task_id=task_id,
            session_dir=str(sess1_dir),
            taskpack_path=str(tp1),
            prompt='Wave 1',
            output_schema={
                'type': 'object',
                'required': ['work_order_id', 'status', 'summary'],
                'properties': {
                    'work_order_id': {'type': 'string'},
                    'status': {'type': 'string'},
                    'summary': {'type': 'string'},
                },
                'additionalProperties': False,
            },
            scope='authorized',
            role='expert',
            allowed_read_roots=(str(sess1_dir),),
            agent_dir=str(agent_dir),
            agent_id=agent_id,
            dynamic_tools=_StubHostTools()._specs(None, None, None),
            call_tool=lambda n, a, c: {'status': 'succeeded'},
            publish_runtime=on_frame_1,
            is_cancelled=lambda: pause_flag['paused'],
            capability_request=CapabilityRequest(
                transport='app-server',
                features=FeatureSet(required=('subagents',)),
            ),
        )
        req1 = attach_native_goal(
            self.store,
            self.store.load_session('sess-pr-1').record,
            base_req1,
            work=wo,
            default_enabled=True,
            supports_host_tools=True,
        )
        res1 = executor.run(req1)
        self.assertEqual(res1.stop_reason, 'cancelled')
        s1_stored = self.store.load_session('sess-pr-1')
        self.store.save_session(Stored(s1_stored.record.with_status('blocked'), s1_stored.revision))

        agent_doc = self.store._repo.load(AGENTS, agent_id)[0]
        saved_goal = agent_doc['native_goals']['wo-pr']
        self.assertEqual(saved_goal['action'], 'paused')
        self.assertTrue(saved_goal['cleanup_confirmed'])
        self.assertTrue(saved_goal['parent_baseline_complete'])
        self.assertTrue(saved_goal['child_usage_incomplete'])
        self.assertFalse(saved_goal['usage_complete'])

        # Session 2: /continue in ordinary task (goal_criteria == ())
        t_stored = self.store.load_task(task_id)
        self.store.save_task(Stored(t_stored.record.with_status('running'), t_stored.revision))
        scenario_file.write_text(json.dumps({'mode': 'pause_resume', 'run_phase': 2}), encoding='utf-8')

        self.store.create_session(Session('sess-pr-2', 'wo-pr', task_id, 'expert', 'running', agent_id=agent_id))
        ag_doc, ag_rev = self.store._repo.load(AGENTS, agent_id)
        self.store._repo.save(AGENTS, agent_id, {**ag_doc, 'active_session_id': 'sess-pr-2'}, ag_rev)

        sess2_dir = self.root / 'sess-pr-2'
        sess2_dir.mkdir()
        (sess2_dir / 'AGENTS.md').write_text((EXPERTS_ROOT / 'vuln_code_exec/AGENTS.md').read_text(encoding='utf-8'), encoding='utf-8')
        tp2 = sess2_dir / 'taskpack.json'
        tp2.write_text('{}', encoding='utf-8')

        frames2 = []
        base_req2 = SessionRequest(
            task_id=task_id,
            session_dir=str(sess2_dir),
            taskpack_path=str(tp2),
            prompt='Resume Wave 2',
            output_schema=base_req1.output_schema,
            scope='authorized',
            role='expert',
            allowed_read_roots=(str(sess2_dir),),
            agent_dir=str(agent_dir),
            agent_id=agent_id,
            thread_id=saved_goal['thread_id'],
            prior_tool_contract=saved_goal['tool_contract'],
            dynamic_tools=_StubHostTools()._specs(None, None, None),
            call_tool=lambda n, a, c: {'status': 'succeeded'},
            publish_runtime=frames2.append,
            capability_request=CapabilityRequest(
                transport='app-server',
                features=FeatureSet(required=('subagents',)),
            ),
        )
        req2 = attach_native_goal(
            self.store,
            self.store.load_session('sess-pr-2').record,
            base_req2,
            work=wo,
            default_enabled=True,
            supports_host_tools=True,
        )
        self.assertIsNotNone(req2.native_goal_resume)
        res2 = executor.run(req2)
        self.assertIsNone(res2.stop_reason)
        self.assertEqual(res2.output['summary'], 'final after resume')
        self.assertTrue(any(f.get('phase') == 'native-goal-restored' for f in frames2))
        # Parent delta baseline preserved (200 - 100 = 100 input tokens) while child_usage_incomplete stays False!
        self.assertEqual(res2.usage.input_tokens, 100)
        self.assertFalse(res2.usage.complete)
        self.assertIn('child_usage_uncovered', res2.usage_diagnostics.get('reason_codes', ()))

    def test_05_steered_phase_report_turn_exemption_and_continuation_nudge(self):
        scenario_file = self.root / 'scenario_steer.json'
        scenario_file.write_text(json.dumps({'mode': 'steer_nudge'}), encoding='utf-8')
        fake_codex = _write_fake_codex_binary(self.root, scenario_file)

        sess_dir = self.root / 'sess-steer'
        agent_dir = self.root / 'agent-steer'
        sess_dir.mkdir()
        agent_dir.mkdir()
        (sess_dir / 'AGENTS.md').write_text('Steer test\n', encoding='utf-8')
        tp = sess_dir / 'taskpack.json'
        tp.write_text('{}', encoding='utf-8')

        delivered = []
        pending_msgs = [{'id': 'steer-msg-1', 'text': '[plumb-phase-report:req-1] report status'}]

        executor = AppServerExecutor(executable=str(fake_codex), model='gpt-5.4')
        request = SessionRequest(
            task_id='task-steer',
            session_dir=str(sess_dir),
            taskpack_path=str(tp),
            prompt='Start research',
            output_schema={
                'type': 'object',
                'required': ['work_order_id', 'status', 'summary'],
                'properties': {
                    'work_order_id': {'type': 'string'},
                    'status': {'type': 'string'},
                    'summary': {'type': 'string'},
                },
                'additionalProperties': False,
            },
            scope='authorized',
            role='expert',
            allowed_read_roots=(str(sess_dir),),
            agent_dir=str(agent_dir),
            agent_id='agent-steer-1',
            dynamic_tools=_StubHostTools()._specs(None, None, None),
            call_tool=lambda n, a, c: {'status': 'succeeded', 'host_observation_id': 'obs-nudge'},
            pending_input=lambda: [m for m in pending_msgs if m['id'] not in delivered],
            input_delivered=delivered.append,
            capability_request=CapabilityRequest(
                transport='app-server',
                features=FeatureSet(
                    required=('subagents', 'native_goal'),
                    parameters=(('native_goal_objective', 'Complete work order wo-steer.'),),
                ),
            ),
        )
        t0 = time.monotonic()
        result = executor.run(request)
        elapsed = time.monotonic() - t0
        self.assertIsNone(result.stop_reason)
        self.assertEqual(result.output['summary'], 'final after steer')
        self.assertEqual(delivered, ['steer-msg-1'])
        self.assertGreaterEqual(elapsed, 1.8)

    def test_06_default_app_server_transport_exec_fallback_and_orphan_takeover_gc(self):
        # 1) Pure local workspace (no SSH lab node) defaults configure_runtime & CLI debug-expert to app-server
        local_ws = self.root / 'local-ws'
        local_ws.mkdir()
        saved_env = os.environ.pop('PLUMB_CODEX_TRANSPORT', None)
        try:
            _cfg, transport = configure_runtime(local_ws)
            self.assertEqual(transport, 'app-server')
            parser = _build_parser()
            parsed_dbg = parser.parse_args(['debug-expert', '--scope', 's', '--expert', 'vuln_code_exec', '--prompt', 'p'])
            self.assertIsNone(getattr(parsed_dbg, 'executor_transport', None))
            parsed_explicit = parser.parse_args([
                'debug-expert', '--scope', 's', '--expert', 'vuln_code_exec', '--prompt', 'p', '--transport', 'exec',
            ])
            self.assertEqual(parsed_explicit.executor_transport, 'exec')

            # Precedence verification: explicit CLI --transport overrides PLUMB_CODEX_TRANSPORT env
            from types import SimpleNamespace
            from unittest import mock

            os.environ['PLUMB_CODEX_TRANSPORT'] = 'app-server'
            svc_exec = _default_service_factory(SimpleNamespace(
                workspace=str(local_ws), product='prod-1', executor_transport='exec',
            ))
            self.assertIsInstance(svc_exec._kernel._executor, CodexExecutor)

            os.environ['PLUMB_CODEX_TRANSPORT'] = 'exec'
            svc_env_exec = _default_service_factory(SimpleNamespace(
                workspace=str(local_ws), product='prod-1', executor_transport=None,
            ))
            self.assertIsInstance(svc_env_exec._kernel._executor, CodexExecutor)

            svc_app = _default_service_factory(SimpleNamespace(
                workspace=str(local_ws), product='prod-1', executor_transport='app-server',
            ))
            self.assertIsInstance(svc_app._kernel._executor, AppServerExecutor)

            # Interactive TTY TUI preserves explicit --transport exec through prompt_arguments -> _parser -> Terminal
            from plumb.cli.terminal import _parser as _terminal_parser, prompt_arguments

            os.environ.pop('PLUMB_CODEX_TRANSPORT', None)
            tty_out = mock.MagicMock()
            tty_out.isatty.return_value = True
            tty_in = mock.MagicMock()
            tty_in.isatty.return_value = True
            routed_argv = prompt_arguments(
                ['--workspace', str(local_ws), '--transport', 'exec'],
                parser.command_names,
                input_stream=tty_in,
            )
            self.assertEqual(routed_argv, ['--workspace', str(local_ws), '--transport', 'exec'])
            term_args = _terminal_parser().parse_args(routed_argv)
            term_args.executor_transport = term_args.transport
            captured_args_and_notices = []

            def fake_full_screen(ctrl):
                captured_args_and_notices.append((
                    ctrl.terminal.args.executor_transport,
                    [getattr(e, 'text', '') for e in ctrl.transcript.entries.values()],
                ))
                return 0

            term = Terminal(term_args, lambda a: svc_exec, tty_out, sys.stdin)
            from plumb.cli.terminal_diagnostics import TerminalDiagnostics

            with mock.patch('plumb.cli.terminal._full_screen_chat', side_effect=fake_full_screen):
                term._interact(TerminalDiagnostics(str(local_ws)))
            self.assertEqual(captured_args_and_notices[0][0], 'exec')
            self.assertTrue(any('--transport exec' in n for n in captured_args_and_notices[0][1]))
        finally:
            if saved_env is not None:
                os.environ['PLUMB_CODEX_TRANSPORT'] = saved_env
            else:
                os.environ.pop('PLUMB_CODEX_TRANSPORT', None)

        # 2) Explicit --transport exec (supports_host_tools=False) gracefully skips default native_goal & subagents
        class _ExecStub:
            supports_host_tools = False

        task_id = 'task-exec-fb'
        self.store.create_task(Task(
            task_id, 'prod-1', 'local exec', 'authorized', 'simulation',
            status='running', goal_criteria=(),
        ))
        wo = WorkOrder(
            'wo-exec', task_id, 'audit', ('c1',), 'vuln_code_exec',
            operation='research', research_stage='dag:s10',
        )
        self.store.create_work_order(wo)
        sess = Session('sess-exec', 'wo-exec', task_id, 'expert', status='blocked')
        self.store.create_session(sess)
        agent_info_exec = prepare_agent(self.store, self.ids, 'sess-exec', 'vuln_code_exec')
        agent_id = agent_info_exec['agent_id']
        rt_exec = SessionRuntime(self.evidence, task_id, 'sess-exec')
        rt_exec.append({'phase': 'finished', 'cleanup_confirmed': True})

        kernel_exec = KernelLoop(
            store=self.store,
            executor=_ExecStub(),
            lease_manager=LeaseManager(self.store, self.clock),
            evidence_store=self.evidence,
            clock=self.clock,
            ids=self.ids,
            mount=self._mount_fn(),
            product_id='prod-1',
            host_tools=_StubHostTools(),
        )
        sdir = self.root / 'sess-exec'
        sdir.mkdir()
        (sdir / 'AGENTS.md').write_text((EXPERTS_ROOT / 'vuln_code_exec/AGENTS.md').read_text(encoding='utf-8'), encoding='utf-8')
        tp = sdir / 'taskpack.json'
        tp.write_text('{}', encoding='utf-8')
        req_exec = build_request(
            kernel_exec, task_id, 'sess-exec', sdir, tp,
            prompt='audit', output_schema={'type': 'object'}, role='expert',
        )
        self.assertIsNone(req_exec.capability_request)

        # 3) Orphan native-goal-thread reconciliation on takeover confirm_recovery_cleanup unblocks GC
        agents_root = self.store.sessions_root.with_suffix('.agents')
        agent_dir = agents_root / 'prod-1' / task_id / agent_id
        (agent_dir / '.codex-runtime' / 'codex-home' / 'sessions').mkdir(parents=True)
        (agent_dir / '.codex-runtime' / 'state').mkdir(parents=True)
        (agent_dir / '.codex-runtime' / 'state' / 'state.sqlite').write_bytes(b'x' * 64)

        ag_doc, ag_rev = self.store._repo.load(AGENTS, agent_id)
        self.store._repo.save(AGENTS, agent_id, {
            **ag_doc,
            'agent_dir': str(agent_dir),
            'active_session_id': None,
            'native_goals': {
                'wo-exec': {
                    'action': 'running',
                    'thread_id': 'th-orphan',
                    'cleanup_confirmed': False,
                    'work_order_id': 'wo-exec',
                    'source_session_id': 'sess-exec',
                },
            },
        }, ag_rev)
        self.store.save_work_order(Stored(wo.with_status('completed'), self.store.load_work_order('wo-exec').revision))

        # Before confirm_recovery_cleanup: GC refuses to prune due to unconfirmed orphan native_goal
        dry_before = prune_workspace_runtime(self.store, self.evidence, apply=False)
        self.assertTrue(any(s.get('reason') == 'native_goal_cleanup_unconfirmed' for s in dry_before['skipped']))

        # After takeover confirms cleanup: orphan running entry is reconciled to cleared
        # while strictly preserving historical cleanup_confirmed=False + recovery_cleanup_confirmed=True
        sess_with_agent = self.store.load_session('sess-exec').record
        confirm_recovery_cleanup(self.store, sess_with_agent)
        reconciled_goal = self.store._repo.load(AGENTS, agent_id)[0]['native_goals']['wo-exec']
        self.assertEqual(reconciled_goal['action'], 'cleared')
        self.assertFalse(reconciled_goal['cleanup_confirmed'])
        self.assertTrue(reconciled_goal['recovery_cleanup_confirmed'])

        dry_after = prune_workspace_runtime(self.store, self.evidence, apply=False)
        self.assertFalse(any(s.get('agent_id') == agent_id for s in dry_after['skipped']))
        self.assertEqual(dry_after['candidate_agents'], 1)
        applied_gc = prune_workspace_runtime(self.store, self.evidence, apply=True)
        self.assertEqual(applied_gc['pruned_agents'], 1)

    def test_07_port_bus_projects_static_slice_incomplete_and_pending_handoff_exposures(self):
        task_id = 'task-pb-ordinary'
        self.store.create_task(Task(task_id, 'prod-1', 'audit', 'authorized', 'running', goal_criteria=()))
        wo_ext = WorkOrder('wo-ext-1', task_id, 'extract', ('c1',), 'extractor', operation='research', status='completed')
        wo_api = WorkOrder('wo-api-1', task_id, 'routes', ('c1',), 'api_extractor', operation='research', status='completed')
        wo = WorkOrder('wo-ce-1', task_id, 'audit ce', ('c1',), 'vuln_code_exec', operation='research', status='completed')
        self.store.create_work_order(wo_ext)
        self.store.create_work_order(wo_api)
        self.store.create_work_order(wo)

        publish_packet(
            self.store,
            task_id=task_id,
            port_type=PortType.EXTRACTED_TREE.value,
            producer_expert_id='extractor',
            work_order_id='wo-ext-1',
            delivery_id='del-ext-1',
            artifacts=[],
            capabilities=('source_code',),
            summary_meta={'detected_stacks': ['java']},
            status=PACKET_ACCEPTED,
        )
        publish_packet(
            self.store,
            task_id=task_id,
            port_type=PortType.ROUTE_REGISTRY.value,
            producer_expert_id='api_extractor',
            work_order_id='wo-api-1',
            delivery_id='del-api-1',
            artifacts=[],
            capabilities=('http_routes',),
            summary_meta={'interface_count': 12},
            status=PACKET_ACCEPTED,
        )

        matrix_csv = (
            'coverage_id,sub_item_id,result,class_state,group_id,trace_ref,point_ids,gap_ids\n'
            'cov-15,ce15-configuration-dsl,unresolved,other,,,[],["gap-slice-1"]\n'
            'cov-16,ce16-recovery-script,unresolved,other,,,[],["gap-slice-zh"]\n'
            'cov-11,ce11-plugin-loader,unresolved,other,,,[],["gap-struct-1"]\n'
            'cov-12,ce12-custom-dsl,unresolved,other,,,[],["gap-struct-rem"]\n'
            'cov-13,ce13-stateful-log-parser,unresolved,other,,,[],["gap-other-owner"]\n'
        ).encode('utf-8')
        reconciliation_json = json.dumps({
            'schema': 'static-audit-reconciliation/v1',
            'gaps': [
                {
                    'gap_id': 'gap-slice-1',
                    'kind': 'slice_budget_cutoff',
                    'reason': 'Reached soft slice budget before auditing ce15',
                    'next_action': 'Audit ce15 in incremental follow-up slice',
                    'owner': 'vuln_code_exec',
                    'affected_coverage_ids': ['cov-15'],
                    'blocks_closure': True,
                },
                {
                    'gap_id': 'gap-slice-zh',
                    'kind': 'source_unavailable',
                    'reason': '扫描 jadx 还原目录时达 70min 软收敛线，剩余单元未审完',
                    'next_action': '增量补审 ce16',
                    'owner': 'vuln_code_exec',
                    'affected_coverage_ids': ['cov-16'],
                    'blocks_closure': True,
                },
                {
                    'gap_id': 'gap-struct-1',
                    'kind': 'unrestored_bytecode',
                    'reason': '上游未还原载体/字节码未反编译',
                    'next_action': 'Wait for code_restorer',
                    'owner': 'vuln_code_exec',
                    'affected_coverage_ids': ['cov-11'],
                    'blocks_closure': True,
                },
                {
                    'gap_id': 'gap-struct-rem',
                    'kind': 'unrestored_bytecode',
                    'reason': 'Remaining plugin JAR bytecode not decompiled upstream',
                    'next_action': 'Wait for code_restorer',
                    'owner': 'vuln_code_exec',
                    'affected_coverage_ids': ['cov-12'],
                    'blocks_closure': True,
                },
                {
                    'gap_id': 'gap-other-owner',
                    'kind': 'route_gap',
                    'reason': 'Unresolved route prefix mapping',
                    'next_action': 'Wait for api_extractor',
                    'owner': 'api_extractor',
                    'affected_coverage_ids': ['cov-13'],
                    'blocks_closure': True,
                },
            ],
        }).encode('utf-8')

        self.evidence.put(task_id, 'art-mat', matrix_csv, kind='accepted_artifact')
        self.evidence.put(task_id, 'art-rec', reconciliation_json, kind='accepted_artifact')
        artifacts = [
            {'relative_path': 'coverage_matrix.csv', 'artifact_ref': 'art-mat'},
            {'relative_path': 'coverage_reconciliation.json', 'artifact_ref': 'art-rec'},
        ]
        slot_name = EXPERT_IO_REGISTRY['vuln_code_exec'].outputs[0].name
        caps, meta = extract_packet_capabilities_and_meta(
            'vuln_code_exec',
            slot_name,
            artifacts,
            self.evidence,
            task_id,
        )
        self.assertEqual(meta.get('unresolved_unit_ids'), ['ce15-configuration-dsl', 'ce16-recovery-script'])

        publish_packet(
            self.store,
            task_id=task_id,
            port_type=PortType.STATIC_CANDIDATE_BUNDLE.value,
            producer_expert_id='vuln_code_exec',
            work_order_id='wo-ce-1',
            delivery_id='del-1',
            artifacts=artifacts,
            capabilities=caps,
            summary_meta=meta,
            status=PACKET_ACCEPTED,
        )
        # Multi-target handoff: vuln_crypto_misuse is ready on Java stack, whereas vuln_binary_memory is stack-mismatched
        self.store.append_delivery('del-1', {
            'task_id': task_id,
            'work_order_id': 'wo-ce-1',
            'session_id': 'sess-ce-1',
            'attempt': 1,
            'disposition': 'accepted',
            'output': {
                'status': 'complete',
                'open_items': [
                    'handoff_exposure[vuln_crypto_misuse/vuln_binary_memory]: SAMLVerifier.java — disabled signature check when alg=none',
                    'Unfinished units: ce15-configuration-dsl, ce16-recovery-script',
                ],
            },
        })

        view = build_planner_view(self.store, task_id)
        slice_gaps = [g for g in view['coverage_gaps'] if g.get('type') == 'static_slice_incomplete']
        self.assertEqual(len(slice_gaps), 1)
        self.assertEqual(slice_gaps[0]['owner'], 'vuln_code_exec')
        self.assertIn('ce15-configuration-dsl,ce16-recovery-script', slice_gaps[0]['summary'])
        self.assertNotIn('ce11-plugin-loader', slice_gaps[0]['summary'])
        # 0-candidate incomplete slice MUST NOT prematurely put report_writer into spine_next!
        self.assertNotIn('report_writer', view.get('spine_next', ()))

        expected_handoff = [{
            'target_expert_id': 'vuln_crypto_misuse',
            'from_expert_id': 'vuln_code_exec',
            'exposure': 'SAMLVerifier.java — disabled signature check when alg=none',
        }]
        self.assertEqual(view.get('pending_handoff_exposures'), expected_handoff)

        # Verify Lead TaskPack role_lines() compact_view actually passes pending_handoff_exposures to Lead!
        lead_lines = role_lines(None, ('vuln_code_exec', 'vuln_crypto_misuse'), task_id=task_id, store=self.store)
        self.assertEqual(len(lead_lines), 1)
        lead_compact = json.loads(lead_lines[0].removeprefix('port_planner_view: '))
        self.assertEqual(lead_compact.get('pending_handoff_exposures'), expected_handoff)

        # Once vuln_crypto_misuse is dispatched, pending_handoff_exposures drops it automatically
        self.store.create_work_order(WorkOrder(
            'wo-crypto-1', task_id, 'audit saml', ('c1',), 'vuln_crypto_misuse',
            operation='research', status='running',
        ))
        view_after = build_planner_view(self.store, task_id)
        self.assertNotIn('pending_handoff_exposures', view_after)
        lead_after = json.loads(
            role_lines(None, ('vuln_code_exec', 'vuln_crypto_misuse'), task_id=task_id, store=self.store)[0]
            .removeprefix('port_planner_view: '),
        )
        self.assertNotIn('pending_handoff_exposures', lead_after)

        # End-to-end package_static_audit.py -> host L0 validate_static_audit() with sub_item_id
        # in gaps[].affected_coverage_ids and empty row gap_ids=[] (zero gap.affected_mismatch!)
        import importlib.util
        from plumb.kernel.static_audit_validation import (
            _artifact_texts, _parse_submission, _semantic_unit_problems,
            _validate_matrix, _validate_reconciliation, _validate_report,
        )

        pkg_script_path = EXPERTS_ROOT.parent / 'common' / 'scripts' / 'package_static_audit.py'
        pkg_spec = importlib.util.spec_from_file_location('_pkg_static_audit_test', pkg_script_path)
        pkg_mod = importlib.util.module_from_spec(pkg_spec)
        pkg_spec.loader.exec_module(pkg_mod)

        pkg_out = self.root / 'pkg-l0-out'
        pkg_out.mkdir()
        last_two_units = list(pkg_mod.CODE_EXEC_UNITS[-2:])
        draft_rows = []
        for idx, unit_id in enumerate(pkg_mod.CODE_EXEC_UNITS, start=1):
            is_unres = unit_id in last_two_units
            draft_rows.append({
                'coverage_id': f'cov-{idx}',
                'baseline_key': 'service-api',
                'baseline_identifier': '/api/u1',
                'sub_item_id': unit_id,
                'row_locator': f'Handler{idx}.java:10',
                'analysis_state': 'not_analyzed' if is_unres else 'analyzed',
                'result': 'unresolved' if is_unres else 'refuted',
                'class_state': 'other' if is_unres else 'command_construct',
                'class_reason': 'soft slice budget reached' if is_unres else 'hardcoded command array',
                'evidence_refs': ['ev-base-1'],
                'gap_ids': [],
            })
        draft_obj = {
            'expert_id': 'vuln_code_exec',
            'work_order_id': 'wo-ce-l0',
            'baseline_mode': 'route_inventory',
            'baseline_source_refs': ['ev-base-1'],
            'default_evidence_refs': ['ev-base-1'],
            'rows': draft_rows,
            'gaps': [{
                'gap_id': 'gap-slice-cutoff',
                'kind': 'incomplete_coverage',
                'affected_coverage_ids': last_two_units,
                'reason': 'Reached 70min soft slice budget before auditing trailing units',
                'next_action': 'Incremental follow-up slice for trailing units',
                'owner': 'vuln_code_exec',
                'blocks_closure': True,
            }],
        }
        draft_path = self.root / 'audit_draft_l0.json'
        draft_path.write_text(json.dumps(draft_obj), encoding='utf-8')
        pkg_summary = pkg_mod.package_audit(draft_path=draft_path, out_dir=pkg_out)
        self.assertTrue(pkg_summary['ok'])
        rec_out = json.loads((pkg_out / 'coverage_reconciliation.json').read_text(encoding='utf-8'))
        self.assertEqual([g['gap_id'] for g in rec_out['gaps']], ['gap-slice-cutoff'])
        self.assertEqual(
            rec_out['gaps'][0]['affected_coverage_ids'],
            [f'cov-{len(pkg_mod.CODE_EXEC_UNITS) - 1}', f'cov-{len(pkg_mod.CODE_EXEC_UNITS)}'],
        )

        l0_arts = []
        for idx, rel_p in enumerate(('coverage_matrix.csv', 'coverage_reconciliation.json', 'analysis_report.md')):
            aid = f'art-l0-{idx}'
            self.evidence.put(task_id, aid, (pkg_out / rel_p).read_bytes(), kind='accepted_artifact')
            l0_arts.append({'relative_path': rel_p, 'artifact_ref': aid})
        l0_texts, l0_problems = _artifact_texts(l0_arts, self.evidence, task_id)
        l0_state = _parse_submission(l0_texts, l0_problems)
        l0_state.semantic_coverage = True
        l0_state.baseline = {
            'service-api|/api/u1': {
                'type': 'interface_inventory', 'key': 'service-api', 'identifier': '/api/u1',
            },
        }
        l0_state.coverage_baseline = dict(l0_state.baseline)
        l0_cfg = {
            'version': 1,
            'coverage_policy': {
                'mode': 'semantic_unit',
                'required_sub_items': list(pkg_mod.CODE_EXEC_UNITS),
            },
        }
        l0_problems.extend(_validate_reconciliation(l0_state))
        l0_problems.extend(_semantic_unit_problems(l0_state, l0_cfg))
        l0_problems.extend(_validate_matrix(l0_state))
        l0_problems.extend(_validate_report(l0_state, l0_cfg))
        self.assertEqual(l0_problems, [])
        _l0_caps, l0_meta = extract_packet_capabilities_and_meta(
            'vuln_code_exec', slot_name, l0_arts, self.evidence, task_id,
        )
        self.assertEqual(l0_meta.get('unresolved_unit_ids'), last_two_units)

    def test_08_pure_local_workspace_tools_batch_staging_and_debug_expert_continue_routing(self):
        from plumb.cli.i18n import set_lang
        from plumb.cli.terminal_render import runtime_text, tool_name
        from plumb.contracts.card_copy import translate_system_text
        from plumb.contracts.host_tools import grant_for
        from plumb.runtime_config import load_runtime_config
        from plumb.service.facade import build_service
        from plumb.service.tool_runtime import HostTools

        ws = self.root / 'pure-local-ws'
        ws.mkdir()
        local_src = self.root / 'local-target-src'
        local_src.mkdir()
        (local_src / 'App.java').write_text('class App {}\n', encoding='utf-8')

        cfg = load_runtime_config(ws)
        host_tools = HostTools(cfg, self.store, self.evidence, self.ids)

        # 1) PortBus DAG work order (port_static_coverage_policy, no legacy static_audit)
        #    on pure-local workspace mounts plumb_lab_stage_capability, plumb_lab_run, AND plumb_artifact_submit_batch!
        task_pb = 'task-local-pb'
        self.store.create_task(Task(
            task_pb, 'prod-1', 'audit local repo', 'authorized', 'simulation',
            status='running', read_roots=(str(local_src),), goal_criteria=(),
        ))
        host_tools.bind(task_pb)
        grant = grant_for(self.store, task_pb)
        self.assertIsNone(grant['node'])
        self.assertTrue(grant['local_session_tools'])

        wo_pb = WorkOrder(
            'wo-local-pb', task_pb, 'audit', ('c1',), 'vuln_code_exec',
            operation='research', research_stage='dag:s10',
            artifact_contract={'port_static_coverage_policy': {'version': 1}},
        )
        self.store.create_work_order(wo_pb)
        sess_pb = Session(
            'sess-local-pb', 'wo-local-pb', task_pb, 'expert',
            status='running', delivery_contract_version=3,
        )
        self.store.create_session(sess_pb)
        ag_pb = prepare_agent(self.store, self.ids, 'sess-local-pb', 'vuln_code_exec')
        sess_pb = self.store.load_session('sess-local-pb').record
        from plumb.kernel.session_workspace import prepare_session_workspace
        from plumb.persistence.session_runtime import SessionRuntime

        custom_exp_root = self.root / 'custom-exp-vce'
        (custom_exp_root / 'common' / 'scripts').mkdir(parents=True)
        (custom_exp_root / 'AGENTS.md').write_text('Local expert\n', encoding='utf-8')
        (custom_exp_root / 'MANIFEST.json').write_text('{"must_read": []}\n', encoding='utf-8')
        (custom_exp_root / 'common' / 'scripts' / 'helper_pkg.py').write_text(
            'import json, os, pathlib\n'
            'out = pathlib.Path(os.environ["PLUMB_SESSION_OUT"])\n'
            'f = out / "hello.txt"\n'
            'data = b"packaged-locally\\n"\n'
            'f.write_bytes(data)\n'
            'plan = {"version": 1, "items": [{\n'
            '    "kind": "file", "path": "out/hello.txt", "relative_path": "hello.txt"\n'
            '}]}\n'
            '(out / "artifact_batch_plan.json").write_text(json.dumps(plan), encoding="utf-8")\n'
            'print("LOCAL_PKG_OK")\n',
            encoding='utf-8',
        )
        sdir_pb = prepare_session_workspace(
            {'path': str(custom_exp_root)},
            root=self.store.sessions_root,
            product_id='prod-1',
            task_id=task_pb,
            session_id='sess-local-pb',
        )
        self.assertTrue((sdir_pb / 'work').is_symlink())
        self.assertTrue((sdir_pb / 'out').is_symlink())
        self.assertTrue((sdir_pb / 'common').is_symlink())

        spec_names = [s['name'] for s in host_tools._specs(grant, wo_pb, sess_pb)]
        self.assertIn('plumb_lab_stage_capability', spec_names)
        self.assertIn('plumb_lab_run', spec_names)
        self.assertIn('plumb_artifact_submit_batch', spec_names)

        rt_pb = SessionRuntime(self.evidence, task_pb, 'sess-local-pb')
        rt_pb.append({'phase': 'registered', 'protocol': 'codex-handshake/v1'})
        with rt_pb.lock() as lock_fd:
            req_local = SessionRequest(
                task_id=task_pb,
                session_dir=str(sdir_pb),
                taskpack_path=str(sdir_pb / 'tp.json'),
                prompt='audit',
                role='expert',
                agent_id=ag_pb['agent_id'],
                allowed_read_roots=(str(sdir_pb), str(local_src), str((custom_exp_root / 'common').resolve())),
                dynamic_tools=host_tools._specs(grant, wo_pb, sess_pb),
                resource_lock_fd=lock_fd,
                publish_runtime=rt_pb.append,
            )
            staged_cap = host_tools.call(
                req_local, 'plumb_lab_stage_capability', {'path': 'common/scripts/helper_pkg.py'}, 'c-stage-1',
            )
            self.assertEqual(staged_cap['status'], 'succeeded')
            run_res = host_tools.call(
                req_local, 'plumb_lab_run', {'command': f'python3 "{staged_cap["remote_path"]}"'}, 'c-run-1',
            )
            self.assertEqual(run_res['status'], 'succeeded')
            self.assertIn('LOCAL_PKG_OK', run_res['stdout'])
            self.assertTrue(run_res['cleanup_confirmed'])
            self.assertTrue(any(str(eid).startswith('host-observation-') for eid in run_res.get('evidence_ids', ())))
            self.assertGreaterEqual(len(rt_pb._process_groups()), 1)
            self.assertTrue(rt_pb.cleanup_receipt()['cleanup_confirmed'])

            # Out-of-scope cwd on local session MUST fail closed!
            bad_cwd = host_tools.call(
                req_local, 'plumb_lab_run', {'command': 'pwd', 'cwd': '/etc'}, 'c-run-bad-cwd',
            )
            self.assertIn(bad_cwd['status'], ('failed', 'refused', 'blocked'))

            # cleanup_paths traversing ../common/scripts MUST fail closed pre-execution without touching KB!
            bad_cp_kb = host_tools.call(
                req_local, 'plumb_lab_run',
                {'command': 'echo should_not_run', 'cleanup_paths': ['../common/scripts']},
                'c-run-bad-cp-kb',
            )
            self.assertIn(bad_cp_kb['status'], ('failed', 'refused', 'blocked'))
            self.assertTrue((custom_exp_root / 'common' / 'scripts' / 'helper_pkg.py').is_file())

            batch_res = host_tools.call(
                req_local,
                'plumb_artifact_submit_batch',
                {
                    'source': {'kind': 'lab_file', 'source_ref': 'sess-local-pb', 'path': 'out/artifact_batch_plan.json'},
                    'evidence_refs': list(run_res['evidence_ids']),
                },
                'c-batch-1',
            )
            self.assertEqual(batch_res['status'], 'succeeded')
            self.assertEqual(batch_res['count'], 1)

            # cleanup_paths traversing a runtime-created intermediate symlink MUST NOT delete host target
            # and MUST fail closed with unconfirmed cleanup!
            from plumb.executor.base import ExecutorError

            protected_sub = local_src / 'keep_dir'
            protected_sub.mkdir(exist_ok=True)
            (protected_sub / 'precious.txt').write_text('keep me\n', encoding='utf-8')
            with self.assertRaises(ExecutorError) as esc_ctx:
                host_tools.call(
                    req_local, 'plumb_lab_run',
                    {
                        'command': f'ln -s "{local_src}" "$PLUMB_SESSION_WORK/linkdir"',
                        'cleanup_paths': ['linkdir/keep_dir'],
                    },
                    'c-run-escape-cp',
                )
            self.assertFalse(esc_ctx.exception.cleanup_confirmed)
            self.assertTrue((protected_sub / 'precious.txt').is_file())

        # 1b) Explicit --transport exec fallback (CodexExecutor) on pure-local workspace with HostTools
        #     strips local_session_tools cleanly and passes preflight!
        codex_exec = CodexExecutor(executable=sys.executable, model='gpt-5.4')
        kernel_exec = KernelLoop(
            store=self.store,
            executor=codex_exec,
            lease_manager=LeaseManager(self.store, self.clock),
            evidence_store=self.evidence,
            clock=self.clock,
            ids=self.ids,
            mount=self._mount_fn(),
            product_id='prod-1',
            host_tools=host_tools,
        )
        (sdir_pb / 'tp.json').write_text('{}', encoding='utf-8')
        req_exec_local = build_request(
            kernel_exec, task_pb, 'sess-local-pb', sdir_pb, sdir_pb / 'tp.json',
            prompt='audit', output_schema={'type': 'object'}, role='expert',
        )
        self.assertEqual(req_exec_local.dynamic_tools, ())
        self.assertIsNone(req_exec_local.capability_request)
        exec_cands = list(candidate_requests(kernel_exec, self.store, wo_pb))
        self.assertEqual(exec_cands[0][1].dynamic_tools, ())
        self.assertEqual(codex_exec.preflight(exec_cands[0][1])['status'], 'verified')

        # 2) Single-expert debug task resumed via service.run() (/continue) MUST stay in debug_expert mode (never Conductor!)
        from unittest import mock

        svc = build_service(
            db_path=ws / 'plumb.db',
            evidence_root=ws / 'evidence',
            executor=CodexExecutor(executable='/bin/true'),
            product_id='default',
            mount=self._mount_fn(),
            runtime_config=cfg,
        )
        dbg_started = svc.start_debug_expert(
            expert_id='vuln_code_exec',
            prompt='Audit local target',
            scope='authorized local target',
            read_roots=(str(local_src),),
        )
        dbg_tid = dbg_started['task_id']
        with mock.patch.object(svc._conductor, 'run_to_convergence', side_effect=AssertionError('Conductor must NOT run!')), \
                mock.patch('plumb.service.debug_expert.run', return_value={'task_id': dbg_tid, 'debug_ran': True}) as mock_dbg_run:
            res_run = svc.run(dbg_tid)
            self.assertTrue(res_run.get('debug_ran'))
            self.assertEqual(mock_dbg_run.call_count, 1)

        # 3) Bilingual tool labels, stage labels, and zero-CJK under en
        from plumb.cli.i18n import restore_lang_state, snapshot_lang_state

        prev_lang_state = snapshot_lang_state()
        try:
            set_lang('en')
            for t_id in (
                'plumb_subagent_spawn', 'plumb_subagent_wait', 'plumb_subagent_list',
                'plumb_subagent_stop', 'plumb_artifact_submit_batch', 'plumb_lab_stage_capability',
            ):
                lbl = tool_name({'type': 'dynamicToolCall', 'tool': t_id})
                self.assertNotEqual(lbl, t_id)
                self.assertTrue(all(ord(ch) < 0x4E00 or ord(ch) > 0x9FFF for ch in lbl))
            pkg_en = runtime_text({'kind': 'status', 'text': 'Native goal stage: packaging'})
            self.assertIn('Stage 2', pkg_en)
            set_lang('zh')
            pkg_zh = runtime_text({'kind': 'status', 'text': 'Native goal stage: packaging'})
            self.assertIn('预打包', pkg_zh)
            tr_err = translate_system_text('Configured lab/service tools require --transport app-server.')
            self.assertIn('--transport app-server', tr_err)
            self.assertIn('实验节点', tr_err)

            from plumb.cli.terminal_render import _execution_issues
            from plumb.executor.events import _StreamPublisher
            from plumb.runtime_boot import validate_workspace_transport

            prod_hint = (
                'Installed Codex CLI does not implement native goal RPCs (thread/goal/*); '
                'upgrade Codex CLI (>= 0.166) or pass --transport exec where supported.'
            )
            rendered_issues = _execution_issues({
                'execution_failures': [{
                    'expert_id': 'vuln_code_exec',
                    'session_id': 'sess-hint-1',
                    'phase': 'thread/goal/set',
                    'retry_state': 'blocked',
                    'reason': 'Codex app-server failed during thread/goal/set: Method not found',
                    'remediation_hint': prod_hint,
                }],
            })
            self.assertEqual(len(rendered_issues), 1)
            self.assertIn('建议：', rendered_issues[0])
            self.assertIn('当前安装的 Codex CLI 不支持原生多轮 Goal 协议', rendered_issues[0])
            self.assertIn('--transport exec', rendered_issues[0])
            set_lang('en')
            rendered_en = _execution_issues({
                'execution_failures': [{
                    'expert_id': 'vuln_code_exec',
                    'session_id': 'sess-hint-1',
                    'phase': 'thread/goal/set',
                    'retry_state': 'blocked',
                    'reason': 'Codex app-server failed during thread/goal/set: Method not found',
                    'remediation_hint': prod_hint,
                }],
            })
            self.assertIn('Remediation:', rendered_en[0])

            # _StreamPublisher connection recovery emits localized English text without CJK or NameError
            stream_events_en = []
            pub_en = _StreamPublisher(SessionRequest(
                task_id='t-stream-en', session_dir=str(sdir_pb), taskpack_path=str(sdir_pb / 'tp.json'),
                prompt='p', publish_runtime=stream_events_en.append,
            ))
            pub_en.drain(b'{"type":"error","message":"transient"}\n{"type":"turn.completed"}\n')
            rec_frame = next(f for f in stream_events_en if f.get('status') == 'completed')
            self.assertIn('Connection recovered', rec_frame['text'])
            self.assertTrue(all(ord(ch) < 0x4E00 or ord(ch) > 0x9FFF for ch in rec_frame['text']))

            # validate_workspace_transport succeeds without resolving unset custom model credentials or creating plumb.db
            onboard_ws = self.root / 'onboard-ws'
            onboard_ws.mkdir()
            (onboard_ws / 'plumb.json').write_text(json.dumps({
                'models': {
                    'default': 'custom',
                    'providers': {
                        'custom': {
                            'base_url': 'https://api.example.invalid/v1',
                            'api_key_env': 'PLUMB_TEST_UNSET_KEY_XYZ',
                            'model': 'gpt-5.4',
                        },
                    },
                },
            }), encoding='utf-8')
            os.environ.pop('PLUMB_TEST_UNSET_KEY_XYZ', None)
            _cfg_onboard, has_host_tools, _ = validate_workspace_transport(onboard_ws, explicit_transport='exec')
            self.assertFalse(has_host_tools)
            self.assertFalse((onboard_ws / 'plumb.db').exists())
        finally:
            restore_lang_state(prev_lang_state)

    def test_09_old_codex_method_not_found_cleanup_confirmed_and_subagent_capacity_busy_safety(self):
        from plumb.executor.subagent_bridge import SubagentBridge
        from plumb.persistence.write_gate import RepositoryBusy

        # 1) Older codex binary returning -32601 Method not found on thread/goal/set MUST NOT
        #    leave cleanup_confirmed=False or orphan running native-goal binding!
        old_codex = self.root / 'old-codex'
        old_codex.write_text(
            f'#!{sys.executable}\n'
            'import json, pathlib, os, sys\n'
            'for line in sys.stdin:\n'
            '    msg = json.loads(line)\n'
            '    m, mid = msg.get("method"), msg.get("id")\n'
            '    if m == "initialize":\n'
            '        sys.stdout.write(json.dumps({"id": mid, "result": {"userAgent": "codex/0.150.0"}}) + "\\n")\n'
            '    elif m == "thread/start":\n'
            '        p = pathlib.Path(os.environ["CODEX_HOME"]) / "sessions" / "th-old.jsonl"\n'
            '        p.parent.mkdir(parents=True, exist_ok=True); p.write_text("{}\\n")\n'
            '        sys.stdout.write(json.dumps({"id": mid, "result": {"thread": {"id": "th-old", "path": str(p)}}}) + "\\n")\n'
            '    elif m and m.startswith("thread/goal/"):\n'
            '        sys.stdout.write(json.dumps({"id": mid, "error": {"code": -32601, "message": "Method not found"}}) + "\\n")\n'
            '    sys.stdout.flush()\n',
            encoding='utf-8',
        )
        old_codex.chmod(old_codex.stat().st_mode | stat.S_IEXEC)

        sdir = self.root / 'sess-old'
        adir = self.root / 'agent-old'
        sdir.mkdir()
        adir.mkdir()
        (sdir / 'AGENTS.md').write_text('Audit\n', encoding='utf-8')
        tp = sdir / 'tp.json'
        tp.write_text('{}', encoding='utf-8')
        frames = []
        ex = AppServerExecutor(executable=str(old_codex), model='gpt-5.4')
        req = SessionRequest(
            task_id='task-old',
            session_dir=str(sdir),
            taskpack_path=str(tp),
            prompt='audit',
            output_schema={'type': 'object', 'required': ['status'], 'properties': {'status': {'type': 'string'}}},
            scope='authorized',
            role='expert',
            allowed_read_roots=(str(sdir),),
            agent_dir=str(adir),
            agent_id='ag-old',
            dynamic_tools=_StubHostTools()._specs(None, None, None),
            call_tool=lambda n, a, c: {'status': 'succeeded'},
            publish_runtime=frames.append,
            capability_request=CapabilityRequest(
                transport='app-server',
                features=FeatureSet(
                    required=('subagents', 'native_goal'),
                    parameters=(('native_goal_objective', 'Audit target.'),),
                ),
            ),
        )
        with self.assertRaises(Exception) as ctx:
            ex.run(req)
        err = ctx.exception
        self.assertTrue(getattr(err, 'cleanup_confirmed', False))
        self.assertEqual(err.diagnostics.get('error_kind'), 'executor_capability_unsupported')
        ng_frames = [f for f in frames if f.get('phase') == 'native-goal']
        self.assertEqual(len(ng_frames), 1)
        self.assertEqual(ng_frames[0]['action'], 'cleared')
        self.assertTrue(ng_frames[0]['cleanup_confirmed'])

        # 2) SubagentBridge.spawn refreshes completed children via runner.peek() instead of stale active>=5
        class _PeekRunner:
            def __init__(self):
                self.seq = 0
                self.states = {}

            def spawn(self, spec):
                self.seq += 1
                cid = f'c-{self.seq}'
                self.states[cid] = {'child_id': cid, 'status': 'running'}
                return dict(self.states[cid])

            def peek(self, cid):
                return self.states.get(cid)

            def wait(self, cid):
                return self.states[cid]

            def stop(self, cid):
                self.states[cid]['status'] = 'cancelled'
                return self.states[cid]

        pr = _PeekRunner()
        bridge = SubagentBridge(
            parent_task_id='t1', parent_session_id='s1', parent_agent_id='a1',
            scope='auth', read_roots=(), receipt={'features': ['subagents']},
            runner=pr, max_children=2,
        )
        bridge.spawn(expert_id='vuln_code_exec', prompt='p1')
        bridge.spawn(expert_id='vuln_code_exec', prompt='p2')
        # Mark c-1 completed asynchronously in runner without calling list()/wait() first
        pr.states['c-1'] = {'child_id': 'c-1', 'status': 'completed', 'result': {'status': 'completed', 'text': 'ok'}}
        third = bridge.spawn(expert_id='vuln_code_exec', prompt='p3')
        self.assertEqual(third['child_id'], 'c-3')

        # 3) RepositoryBusy inside child tool call returns retryable repository_busy without crashing parent
        from plumb.executor.native_subagent import NativeAppServerSubagentRunner, _Child

        written = []
        fake_rt = type('FakeRT', (), {
            'request': SessionRequest(
                task_id='t-busy', session_dir=str(sdir), taskpack_path=str(tp), prompt='p',
                role='expert', dynamic_tools=(session_read_spec(),),
            ),
            '_base_call_tool': staticmethod(lambda *a: (_ for _ in ()).throw(RepositoryBusy('sqlite write lock busy'))),
            '_cancelled': staticmethod(lambda: False),
            '_timed_out': staticmethod(lambda: False),
            'transport': type('FakeTr', (), {'write': written.append, 'publish': lambda *a: None})(),
            'state': type('FakeSt', (), {'child_usage_incomplete': False})(),
            'last_turn_activity': time.monotonic(),
        })()
        runner = NativeAppServerSubagentRunner(fake_rt)
        ch = _Child('ch-1', 'vuln_code_exec', 'ch-1', turn_id='tu-1', status='running')
        runner.children['ch-1'] = ch
        runner._handle_tool_call(ch, {
            'id': 'req-busy-1',
            'method': 'item/tool/call',
            'params': {'threadId': 'ch-1', 'turnId': 'tu-1', 'callId': 'c1', 'tool': 'plumb_session_read', 'arguments': {}},
        })
        self.assertEqual(len(written), 1)
        busy_payload = json.loads(written[0]['result']['contentItems'][0]['text'])
        self.assertEqual(busy_payload.get('code'), 'repository_busy')
        self.assertTrue(busy_payload.get('retryable'))
        self.assertEqual(ch.readonly_calls_count, 0)

        # 4) Late turn/completed from an interrupted inherited auto-turn in _ignored_turn_ids
        #    MUST NOT cancel the real child turn!
        ch_fence = _Child('ch-fence', 'vuln_code_exec', 'ch-fence', turn_id='tu-real', status='running')
        ch_fence._ignored_turn_ids.add('tu-auto-old')
        runner.children['ch-fence'] = ch_fence
        consumed = runner.handle_message({
            'method': 'turn/completed',
            'params': {'threadId': 'ch-fence', 'turn': {'id': 'tu-auto-old', 'status': 'interrupted'}},
        })
        self.assertTrue(consumed)
        self.assertEqual(ch_fence.status, 'running')
        self.assertEqual(ch_fence.turn_id, 'tu-real')

        # 5) _interrupt_packaging_active bypasses expired _timed_out() so Stage 2 degrades cleanly
        #    instead of leaking _TimedOut out of _run_packaging_grace!
        from plumb.executor.native_goal_runtime import NativeGoalRuntime

        interrupt_seen_timed_out = []
        dummy_rt = object.__new__(NativeGoalRuntime)
        dummy_rt.quiescing = False
        dummy_rt._bypass_deadline_for_child_stop = False
        dummy_rt.cleaning = False
        dummy_rt.transport = None
        dummy_rt.state = type('S', (), {'turn_id': 'tu-pkg'})()
        dummy_rt.deadline = time.monotonic() - 5.0
        dummy_rt.idle_timeout_s = 0.01
        dummy_rt.last_turn_activity = time.monotonic() - 10.0
        dummy_rt.goal_control = type('FakeGC', (), {
            '_interrupt_active': lambda _self: interrupt_seen_timed_out.append(dummy_rt._timed_out()),
        })()
        self.assertTrue(dummy_rt._timed_out())
        dummy_rt._interrupt_packaging_active()
        self.assertEqual(interrupt_seen_timed_out, [False])
        self.assertFalse(dummy_rt._bypass_deadline_for_child_stop)


if __name__ == '__main__':
    unittest.main()

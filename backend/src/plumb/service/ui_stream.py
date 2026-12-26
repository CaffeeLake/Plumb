"""Incremental UI event streams, pending interaction cards, and external-input fulfillment."""

import asyncio
import os
from pathlib import Path
import threading
import time

from plumb.contracts.card_copy import (
    build_authorization_card,
    build_external_input_card,
    build_proposal_card,
    build_reply_issue_card,
    build_reply_resume_card,
    build_task_recovery_card,
)
from plumb.contracts.i18n import tr
from plumb.contracts.ui_stream import (
    CardAction,
    PendingInteractionCard,
    UiDeltaBatch,
    UpdateCursor,
    normalize_cursors,
)
from plumb.kernel import statuses
from plumb.kernel.external_input import pending_requests
from plumb.persistence.dialogue_state import task_accepts_advice
from plumb.persistence.repository import register_change_listener
from plumb.persistence.session_runtime import register_stream_listener


class _StreamSubscriptionState:
    """Per-subscription incremental stream target tracker avoiding O(N) settled JSONL stats."""

    def __init__(self):
        self._lock = threading.Lock()
        self.task_id: str | None = None
        self.initialized = False
        self.dirty_sids: set[str] = set()
        self.live_sids: set[str] = set()
        self.known_dir_sids: set[str] = set()
        self.undrained_sids: set[str] = set()
        self.dir_mtime_ns: int | None = None
        self.dir_scan_pending: bool = True

    def mark_dirty_path(self, path) -> None:
        try:
            p = Path(path)
            if p.suffix == '.jsonl':
                with self._lock:
                    self.dirty_sids.add(p.stem)
        except Exception:
            pass

    def take_dirty(self) -> set[str]:
        with self._lock:
            out = set(self.dirty_sids)
            self.dirty_sids.clear()
            return out

    def restore_dirty(self, sids: set[str]) -> None:
        if not sids:
            return
        with self._lock:
            self.dirty_sids.update(sids)


def _is_repo_busy_text(reason: str) -> bool:
    low = (reason or '').lower()
    return (
        'repository write lock' in low
        or 'repository commit remained busy' in low
        or 'repository is busy' in low
        or 'database is locked' in low
    )


class UiStreamOperations:
    """Service mixin exposing cursor-based incremental UI updates and card projections."""

    def _clock_now(self) -> float:
        clock = getattr(getattr(self, '_kernel', None), '_clock', None)
        return float(clock.now() if clock is not None else time.time())

    def _task_card_expiry_at(self, task_id: str | None, now: float) -> float | None:
        if not task_id:
            return None
        from plumb.kernel.pause import pause_details
        from plumb.service.recovery import _operator_stopped

        loaded_task = self._store.load_task(task_id)
        if loaded_task is None or loaded_task.record.status != statuses.PAUSED:
            return None
        if _operator_stopped(self._store, task_id):
            return None
        pdetail = pause_details(self._store, loaded_task.record) or {}
        if str(pdetail.get('source') or '') != 'provider_quota_exhausted':
            return None
        from plumb.persistence.provider_cooldown import effective_service_provider_id, quota_circuit_status

        circuit = quota_circuit_status(self._store, effective_service_provider_id(self, task_id), now)
        if circuit is None:
            return None
        until = circuit.get('quota_exhausted_until')
        return float(until) if isinstance(until, (int, float)) and float(until) > now else None

    def next_card_expiry_at(self, conversation_id: str) -> float | None:
        conversation, _ = self._conversation(conversation_id)
        return self._task_card_expiry_at(conversation.get('task_id'), self._clock_now())

    def _poll_research_stream_delta(
        self, task_id: str | None, *, prev_research: dict, repo_changed: bool,
        wake_reason: str, sub_state: _StreamSubscriptionState | None,
    ) -> tuple[tuple, tuple]:
        from plumb.contracts.callable_compat import supports_kwarg

        if not task_id:
            return (), ()
        accepts_undrained = supports_kwarg(self.stream, '_undrained_out')
        accepts_scan_status = supports_kwarg(self.stream, '_scan_status_out')
        if sub_state is None:
            research_stream = self.stream(task_id, cursors=prev_research or None)
            return (
                tuple(research_stream.get('events') or ()),
                normalize_cursors(research_stream.get('cursors')),
            )
        streams_dir = (self._evidence.root / task_id / 'streams') if getattr(self, '_evidence', None) else None
        if not sub_state.initialized or sub_state.task_id != task_id:
            dirty = sub_state.take_dirty()
            running_rows = self._store._repo.list_collection('sessions', task_id=task_id, status=statuses.SESSION_RUNNING)
            init_live = {sid for sid, _b, _r in running_rows}
            pre_mtime: int | None = None
            pre_stat_ok = True
            if streams_dir is not None:
                try:
                    st_init = os.lstat(streams_dir)
                    if not os.path.islink(streams_dir) and abs(time.time_ns() - st_init.st_mtime_ns) >= 50_000_000:
                        pre_mtime = st_init.st_mtime_ns
                except (FileNotFoundError, NotADirectoryError):
                    pre_mtime = None
                except OSError:
                    pre_stat_ok = False
            undrained: set[str] = set()
            scan_status: dict = {'dir_ok': True, 'seen_sids': set()}
            try:
                if accepts_undrained and accepts_scan_status:
                    research_stream = self.stream(
                        task_id, cursors=prev_research or None,
                        _undrained_out=undrained, _scan_status_out=scan_status,
                    )
                elif accepts_undrained:
                    research_stream = self.stream(
                        task_id, cursors=prev_research or None, _undrained_out=undrained,
                    )
                else:
                    research_stream = self.stream(task_id, cursors=prev_research or None)
            except BaseException:
                sub_state.restore_dirty(dirty)
                raise
            dir_ok = bool(pre_stat_ok and scan_status.get('dir_ok', True))
            seen_sids = set(scan_status.get('seen_sids') or ())
            sub_state.task_id = task_id
            sub_state.initialized = True
            sub_state.live_sids = init_live
            sub_state.known_dir_sids = seen_sids - undrained
            sub_state.dir_mtime_ns = pre_mtime if (dir_ok and not undrained) else None
            sub_state.dir_scan_pending = not dir_ok
            sub_state.undrained_sids = set(undrained)
            return (
                tuple(research_stream.get('events') or ()),
                normalize_cursors(research_stream.get('cursors')),
            )

        dirty = sub_state.take_dirty()
        next_dir_mtime = sub_state.dir_mtime_ns
        next_known_dir = None
        scandir_ok = True
        running_now = None
        if not repo_changed and wake_reason == 'stream_frame' and not sub_state.dir_scan_pending:
            targets = dirty | sub_state.undrained_sids
        else:
            new_files: set[str] = set()
            if streams_dir is not None:
                try:
                    st_cur = os.lstat(streams_dir)
                    cur_mtime = st_cur.st_mtime_ns
                    if sub_state.dir_scan_pending or cur_mtime != sub_state.dir_mtime_ns:
                        if abs(time.time_ns() - cur_mtime) >= 50_000_000:
                            next_dir_mtime = cur_mtime
                        else:
                            next_dir_mtime = None
                        with os.scandir(streams_dir) as it:
                            cur_names = {e.name[:-6] for e in it if e.name.endswith('.jsonl') and not e.is_symlink()}
                        new_files = cur_names - sub_state.known_dir_sids
                        next_known_dir = cur_names
                except (FileNotFoundError, NotADirectoryError):
                    pass
                except OSError:
                    scandir_ok = False
                    sub_state.dir_scan_pending = True
            if repo_changed:
                running_rows = self._store._repo.list_collection('sessions', task_id=task_id, status=statuses.SESSION_RUNNING)
                running_now = {sid for sid, _b, _r in running_rows}
                targets = sub_state.live_sids | running_now | dirty | new_files | sub_state.undrained_sids
            else:
                targets = sub_state.live_sids | dirty | new_files | sub_state.undrained_sids

        undrained = set()
        scan_status = {'dir_ok': True, 'seen_sids': set()}
        only_sids = None if sub_state.dir_scan_pending else targets
        try:
            if accepts_undrained and accepts_scan_status:
                research_stream = self.stream(
                    task_id,
                    cursors=prev_research or None,
                    only_session_ids=only_sids,
                    _undrained_out=undrained,
                    _scan_status_out=scan_status,
                )
            elif accepts_undrained:
                research_stream = self.stream(
                    task_id, cursors=prev_research or None, only_session_ids=only_sids, _undrained_out=undrained,
                )
            else:
                research_stream = self.stream(task_id, cursors=prev_research or None, only_session_ids=only_sids)
        except BaseException:
            sub_state.restore_dirty(dirty)
            raise

        stream_dir_ok = bool(scan_status.get('dir_ok', True))
        if stream_dir_ok:
            inspected = (set(scan_status.get('seen_sids') or ()) | targets) if only_sids is None else targets
            drained_ok = inspected - undrained
            sub_state.undrained_sids = (sub_state.undrained_sids - drained_ok) | undrained
            if next_known_dir is not None and scandir_ok:
                sub_state.known_dir_sids = (next_known_dir | (scan_status.get('seen_sids') or set())) - undrained
                sub_state.dir_mtime_ns = next_dir_mtime if not undrained else None
                sub_state.dir_scan_pending = False
            elif only_sids is None and scandir_ok:
                sub_state.known_dir_sids |= set(scan_status.get('seen_sids') or ()) - undrained
                sub_state.dir_scan_pending = False
        else:
            sub_state.undrained_sids |= undrained
            sub_state.dir_scan_pending = True
        if running_now is not None:
            sub_state.live_sids = running_now
        return (
            tuple(research_stream.get('events') or ()),
            normalize_cursors(research_stream.get('cursors')),
        )

    def poll_updates(
        self,
        conversation_id: str,
        cursor: UpdateCursor | None = None,
        *,
        wake_reason: str = 'poll',
        _sub_state: _StreamSubscriptionState | None = None,
    ) -> UiDeltaBatch:
        """Compute one incremental UI delta batch without unnecessary full-state reads."""
        conversation, _ = self._conversation(conversation_id)
        conv_id = conversation['conversation_id']
        task_id = conversation.get('task_id')
        repo_version = int(self._store._repo.task_version(None))
        same_context = cursor is not None and cursor.conversation_id == conv_id
        repo_changed = not same_context or repo_version != cursor.repo_version
        task_changed = not same_context or cursor.task_id != task_id or (task_id is not None and repo_changed)

        prev_dialogue = cursor.dialogue_map() if same_context else {}
        dialogue_stream = self.conversation_stream(conv_id, cursors=prev_dialogue or None)
        dialogue_frames = tuple(dialogue_stream.get('events') or ())
        next_dialogue = normalize_cursors(dialogue_stream.get('cursors'))

        prev_research = cursor.research_map() if (same_context and cursor.task_id == task_id) else {}
        research_frames, next_research = self._poll_research_stream_delta(
            task_id, prev_research=prev_research, repo_changed=task_changed,
            wake_reason=wake_reason, sub_state=_sub_state,
        )
        now = self._clock_now()
        if task_changed or not same_context or wake_reason == 'initial':
            next_expiry = self._task_card_expiry_at(task_id, now)
            cards_changed = False
        else:
            prev_exp = cursor.card_expiry_at if cursor is not None else None
            if prev_exp is not None and now >= prev_exp:
                next_expiry = self._task_card_expiry_at(task_id, now)
                cards_changed = next_expiry != prev_exp
            else:
                next_expiry = prev_exp
                cards_changed = False
        next_cursor = UpdateCursor(
            repo_version=repo_version, conversation_id=conv_id, task_id=task_id,
            dialogue_cursors=next_dialogue, research_cursors=next_research,
            card_expiry_at=next_expiry,
        )
        return UiDeltaBatch(
            cursor=next_cursor, conversation_changed=repo_changed, task_changed=task_changed,
            cards_changed=cards_changed, dialogue_frames=dialogue_frames,
            research_frames=research_frames, wake_reason=wake_reason,
        )

    def subscribe_updates(
        self,
        conversation_id: str,
        *,
        cursor: UpdateCursor | None = None,
        poll_fallback_s: float = 0.35,
        stop_event: threading.Event | None = None,
    ):
        """Synchronous generator yielding incremental deltas woken by repo & JSONL writes."""
        stop = stop_event or threading.Event()
        wake = threading.Event()
        reason_box = ['initial']
        sub_state = _StreamSubscriptionState()

        def _on_repo(_dirty_tasks):
            reason_box[0] = 'repo_write'
            wake.set()

        def _on_stream(path):
            sub_state.mark_dirty_path(path)
            if reason_box[0] != 'repo_write':
                reason_box[0] = 'stream_frame'
            wake.set()

        unregisters = self._register_ui_listeners(_on_repo, _on_stream)
        current = cursor
        try:
            wake.clear()
            first = self.poll_updates(conversation_id, current, wake_reason='initial', _sub_state=sub_state)
            current = first.cursor
            yield first
            while not stop.is_set():
                wait_s = max(0.02, poll_fallback_s)
                if current is not None and current.card_expiry_at is not None:
                    wait_s = min(wait_s, max(0.02, current.card_expiry_at - self._clock_now()))
                fired = wake.wait(timeout=wait_s)
                if stop.is_set():
                    break
                reason = reason_box[0] if fired else 'fallback_check'
                reason_box[0] = 'fallback_check'
                # Clear BEFORE polling so any concurrent write during poll_updates stays armed!
                wake.clear()
                batch = self.poll_updates(conversation_id, current, wake_reason=reason, _sub_state=sub_state)
                current = batch.cursor
                if batch.has_changes:
                    yield batch
        finally:
            for unregister in unregisters:
                unregister()

    async def async_subscribe_updates(
        self,
        conversation_id: str,
        *,
        cursor: UpdateCursor | None = None,
        poll_fallback_s: float = 0.35,
        stop_event: asyncio.Event | None = None,
    ):
        """Async iterator woken in <1ms on in-process writes and bounded fallback cross-process."""
        loop = asyncio.get_running_loop()
        wake = asyncio.Event()
        reason_box = ['initial']
        sub_state = _StreamSubscriptionState()

        def _signal(reason: str):
            if reason == 'repo_write' or reason_box[0] != 'repo_write':
                reason_box[0] = reason
            try:
                loop.call_soon_threadsafe(wake.set)
            except RuntimeError:
                pass

        def _on_async_stream(path):
            sub_state.mark_dirty_path(path)
            _signal('stream_frame')

        unregisters = self._register_ui_listeners(
            lambda _dirty: _signal('repo_write'),
            _on_async_stream,
        )
        current = cursor
        try:
            wake.clear()
            first = await asyncio.to_thread(
                self.poll_updates, conversation_id, current, wake_reason='initial', _sub_state=sub_state,
            )
            current = first.cursor
            yield first
            while not (stop_event is not None and stop_event.is_set()):
                if not wake.is_set():
                    wake_task = asyncio.create_task(wake.wait())
                    wait_tasks = [wake_task]
                    stop_task = None
                    if stop_event is not None:
                        stop_task = asyncio.create_task(stop_event.wait())
                        wait_tasks.append(stop_task)
                    wait_s = max(0.02, poll_fallback_s)
                    if current is not None and current.card_expiry_at is not None:
                        wait_s = min(wait_s, max(0.02, current.card_expiry_at - self._clock_now()))
                    done, pending = await asyncio.wait(
                        wait_tasks,
                        timeout=wait_s,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                    if stop_event is not None and stop_event.is_set():
                        break
                    reason = reason_box[0] if wake_task in done else 'fallback_check'
                else:
                    reason = reason_box[0]
                if stop_event is not None and stop_event.is_set():
                    break
                # Clear BEFORE poll_updates so writes during to_thread/yield are never lost!
                reason_box[0] = 'fallback_check'
                wake.clear()
                batch = await asyncio.to_thread(
                    self.poll_updates, conversation_id, current, wake_reason=reason, _sub_state=sub_state,
                )
                current = batch.cursor
                if batch.has_changes:
                    yield batch
        finally:
            for unregister in unregisters:
                unregister()

    def _register_ui_listeners(self, on_repo, on_stream) -> list:
        unregisters = []
        repo = getattr(self._store, '_repo', None)
        resolved_key = getattr(repo, '_resolved_key', None)
        if resolved_key:
            unregisters.append(register_change_listener(resolved_key, on_repo))
        evidence_root = getattr(self._evidence, 'root', None)
        if evidence_root is not None:
            unregisters.append(register_stream_listener(evidence_root, on_stream))
        return unregisters

    def pending_interaction_cards(
        self,
        conversation_id: str,
        *,
        authorization_action: dict | None = None,
        reply_paused: bool = False,
    ) -> tuple[PendingInteractionCard, ...]:
        """Project all actionable operator decisions into structured non-hijacking cards."""
        view = self.open_conversation(conversation_id)
        messages = view.get('messages') or ()
        task_id = view.get('task_id')
        cards: list[PendingInteractionCard] = []
        seen_msg_ids: set[str] = set()

        # 1. Explicit pending authorization (highest priority)
        auth_messages = [row for row in messages if row.get('action_status') == 'needs_authorization']
        for row in auth_messages:
            msg_id = row['message_id']
            seen_msg_ids.add(msg_id)
            proposal = row.get('action_proposal') or {}
            goal_text = proposal.get('goal') or row.get('text') or tr('开始新的安全研究', 'Start new security research')
            cards.append(build_authorization_card(
                card_id=f'auth:{msg_id}',
                goal_text=goal_text,
                cancel_action_id='dismiss_message',
                metadata={
                    'action': proposal.get('action', 'start'),
                    'text': goal_text,
                    'criteria': tuple(proposal.get('acceptance', ())),
                    'message_id': msg_id,
                    'proposal_turn_id': row.get('dialogue_turn_id'),
                },
            ))
        if authorization_action and not auth_messages:
            msg_id = authorization_action.get('message_id') or 'manual'
            goal_text = authorization_action.get('text') or tr('开始新的安全研究', 'Start new security research')
            cards.append(build_authorization_card(
                card_id=f'auth:{msg_id}',
                goal_text=goal_text,
                cancel_action_id='authorize_cancel',
                metadata=dict(authorization_action),
            ))

        # 2. Expert external_input waits (only for live tasks & actively waiting work orders)
        if task_id and task_accepts_advice(self._store, task_id):
            from plumb.persistence.leader_inputs import list_leader_inputs

            leader_inputs_by_id = {
                row['input_id']: row
                for row in list_leader_inputs(self._store, task_id)
                if isinstance(row, dict) and row.get('input_id')
            }
            requests = pending_requests(self._store, task_id)
            for work_order_id, req_bundle in sorted(requests.items()):
                stored_wo = self._store.load_work_order(work_order_id)
                if (
                    stored_wo is None
                    or stored_wo.record.status != statuses.WAITING
                    or stored_wo.record.waiting_for != 'external_input'
                ):
                    continue
                request_id = req_bundle.get('request_id') or work_order_id
                existing_input_ids = set(req_bundle.get('existing_input_ids') or ())
                tag_prefixes = (
                    f'[补充外部条件 · {work_order_id}/{request_id}]',
                    f'[External Prerequisite · {work_order_id}/{request_id}]',
                )
                already_submitted = False
                for msg in messages:
                    if msg.get('role') != 'user' or msg['message_id'] in existing_input_ids:
                        continue
                    if msg.get('queue_action') in ('withdrawn', 'edited'):
                        continue
                    if msg.get('routing_state') == 'dismissed' or msg.get('reply_status') in ('dismissed', 'failed'):
                        continue
                    if str(msg.get('text') or '').startswith(tag_prefixes):
                        li = leader_inputs_by_id.get(msg['message_id'])
                        if li is None or li.get('status') == 'queued':
                            already_submitted = True
                            break
                if already_submitted:
                    continue
                expert_id = req_bundle.get('expert_id') or stored_wo.record.expert_id or tr('专家', 'specialist')
                items = [row for row in (req_bundle.get('requests') or ()) if isinstance(row, dict)]
                req_texts = tuple(str(row.get('required_input')).strip() for row in items if row.get('required_input'))
                reason_texts = tuple(str(row.get('reason')).strip() for row in items if row.get('reason'))
                cards.append(build_external_input_card(
                    card_id=f'ext:{work_order_id}:{request_id}',
                    expert_id=str(expert_id),
                    req_texts=req_texts,
                    reason_texts=reason_texts,
                    metadata={
                        'task_id': task_id,
                        'work_order_id': work_order_id,
                        'request_id': request_id,
                    },
                ))

        # 2b. Protective system-interrupted task recovery card (never shown on manual /pause)
        if task_id and not cards:
            recovery_card = self._project_task_recovery_card(task_id)
            if recovery_card is not None:
                cards.append(recovery_card)

        # 3. Proposed actions awaiting explicit operator approval
        for row in messages:
            msg_id = row['message_id']
            if msg_id in seen_msg_ids or row.get('role') != 'user':
                continue
            action_status = row.get('action_status')
            if action_status == 'proposed':
                proposal = row.get('action_proposal') or {}
                action_name = proposal.get('action', 'start')
                cards.append(build_proposal_card(
                    card_id=f'prop:{msg_id}',
                    action_name=str(action_name),
                    summary_text=str(proposal.get('goal') or row.get('text') or ''),
                    proposal_reason=str(proposal.get('reason') or ''),
                    metadata={
                        'action': action_name,
                        'text': proposal.get('goal', ''),
                        'proposal_reason': proposal.get('reason', ''),
                        'criteria': tuple(proposal.get('acceptance', ())),
                        'message_id': msg_id,
                        'proposal_turn_id': row.get('dialogue_turn_id'),
                    },
                ))
            elif row.get('reply_status') in ('failed', 'needs_clarification') and not row.get('queue_action'):
                is_failed = row.get('reply_status') == 'failed'
                raw_reason = row.get('reply_error') or row.get('reason') or ''
                fallback_reason = (
                    tr('本次回复未能完成', 'Reply interrupted before completion')
                    if is_failed
                    else tr('需要补充更明确的意图', 'Please clarify your intent')
                )
                card = build_reply_issue_card(
                    card_id=f'reply:{msg_id}',
                    is_failed=is_failed,
                    summary=row.get('text', '')[:120],
                    reason=raw_reason or fallback_reason,
                    metadata={'message_id': msg_id, 'reason': raw_reason or fallback_reason},
                )
                cards.append(card)
            elif (
                reply_paused
                and row.get('reply_status') in ('queued', 'answering', 'waiting')
                and not row.get('queue_action')
            ):
                wait_reason = str(row.get('reason') or '').strip()
                cards.append(build_reply_resume_card(
                    card_id=f'resume_reply:{msg_id}',
                    summary=row.get('text', '')[:120],
                    is_waiting=(row.get('reply_status') == 'waiting'),
                    wait_reason=wait_reason,
                    metadata={
                        'message_id': msg_id,
                        'reply_status': row.get('reply_status', ''),
                        'wait_reason': wait_reason,
                    },
                ))

        cards.sort(key=lambda item: (item.priority, item.card_id))
        return tuple(cards)

    def _recovery_card_reason_and_episode(self, task_id: str, task) -> tuple[str, str, str] | None:
        from plumb.kernel.pause import pause_details
        from plumb.kernel.runtime_failures import retry_state
        from plumb.persistence.provider_cooldown import active_task_quota_circuit
        from plumb.workflow.conductor.planning_status import blocked_problem

        if task.status == statuses.BLOCKED:
            problem = blocked_problem(self._store, task_id) or {}
            raw_retry = retry_state(self._store, task_id)
            lead_retry = (
                raw_retry
                if (
                    isinstance(raw_retry, dict)
                    and not raw_retry.get('resolved')
                    and not raw_retry.get('active_session_id')
                )
                else {}
            )
            if not problem and not lead_retry:
                return None
            if problem:
                prob_sid = str(problem.get('session_id') or '')
                retry_sid = str(lead_retry.get('session_id') or '')
                if prob_sid and retry_sid and retry_sid != prob_sid:
                    lead_retry = {}
                if (
                    lead_retry
                    and lead_retry.get('cleanup_confirmed') is not True
                    and not lead_retry.get('recovery_cleanup_confirmed')
                ):
                    return None
                fkind = str(problem.get('failure_kind') or '')
                if fkind == 'repository_busy' or (
                    fkind in ('execution_failed', '', None)
                    and (
                        lead_retry.get('error_kind') == 'repository_busy'
                        or _is_repo_busy_text(str(problem.get('reason') or ''))
                    )
                ):
                    reason_code = 'repository_busy'
                elif fkind in ('empty_model_output', 'malformed_model_output'):
                    reason_code = fkind
                else:
                    return None
                ep_sid = prob_sid or retry_sid
                ep = str(ep_sid or problem.get('recorded_at') or task.status)
                return reason_code, ep, ep_sid

            if (
                lead_retry.get('retry_at') is not None
                or (
                    lead_retry.get('cleanup_confirmed') is not True
                    and not lead_retry.get('recovery_cleanup_confirmed')
                )
            ):
                return None
            if (
                lead_retry.get('error_kind') != 'repository_busy'
                and not _is_repo_busy_text(str(lead_retry.get('reason') or ''))
            ):
                return None
            retry_sid = str(lead_retry.get('session_id') or '')
            if retry_sid:
                lead_sids = [
                    sid for sid, body, _r in self._store._repo.list_collection('sessions', task_id=task_id)
                    if isinstance(body, dict) and body.get('role') == 'lead'
                ]
                if lead_sids:
                    def _sid_num(val: str) -> tuple[int, str]:
                        tail = val.rsplit('-', 1)[-1]
                        return (int(tail) if tail.isdigit() else -1, val)

                    if max(lead_sids, key=_sid_num) != retry_sid:
                        return None
            decisions = self._store.list_decisions(task_id)
            if decisions:
                last_blk = next(
                    (d for d in reversed(decisions) if d.get('disposition') == 'blocked'),
                    None,
                )
                if (
                    isinstance(last_blk, dict)
                    and last_blk.get('session_id') not in (retry_sid, None, '')
                ):
                    return None
                if (
                    isinstance(last_blk, dict)
                    and not last_blk.get('session_id')
                    and not _is_repo_busy_text(str(last_blk.get('reason') or ''))
                ):
                    return None
            ep = str(retry_sid or task.status)
            return 'repository_busy', ep, retry_sid

        pdetail = pause_details(self._store, task) or {}
        psource = str(pdetail.get('source') or '')
        ep_sid = str(pdetail.get('session_id') or '')
        if psource == 'repository_busy_exhausted':
            return psource, str(pdetail.get('created_at') or ep_sid or psource), ep_sid
        if psource == 'provider_quota_exhausted':
            from plumb.persistence.provider_cooldown import effective_service_provider_id, quota_circuit_status

            now = self._clock_now()
            if quota_circuit_status(self._store, effective_service_provider_id(self, task_id), now) is not None:
                return None
            return psource, str(pdetail.get('created_at') or ep_sid or psource), ep_sid
        return None

    def _project_task_recovery_card(self, task_id: str) -> PendingInteractionCard | None:
        from plumb.kernel.runtime_failures import execution_failures
        from plumb.persistence.session_runtime import SessionRuntime
        from plumb.service.recovery import _operator_stopped
        from plumb.workflow.report_cleanup import recorded_cleanup

        loaded_task = self._store.load_task(task_id)
        if loaded_task is None or _operator_stopped(self._store, task_id):
            return None
        task = loaded_task.record
        if task.status not in (statuses.BLOCKED, statuses.PAUSED):
            return None
        if any(s.record.task_id == task_id for s in self._store.list_inflight_sessions()):
            return None
        if any(
            isinstance(row, dict) and row.get('cleanup_confirmed') is not True
            for _k, row, _r in self._store._repo.list_collection('lab_operations', task_id=task_id)
        ):
            return None
        if any(
            isinstance(row, dict) and row.get('cleanup_confirmed') is not True
            for _k, row, _r in self._store._repo.list_collection('application_resources', task_id=task_id)
        ):
            return None
        evidence = getattr(self, '_evidence', None)
        cl_info = recorded_cleanup(self._store, evidence, task_id)
        if cl_info.get('cleanup_confirmed') is False or cl_info.get('status') == 'unconfirmed':
            return None
        for fail in execution_failures(self._store, task_id):
            if not isinstance(fail, dict) or fail.get('retry_state') in ('resolved', 'superseded'):
                continue
            if fail.get('cleanup_confirmed') is not True and not fail.get('recovery_cleanup_confirmed'):
                return None
        resolved = self._recovery_card_reason_and_episode(task_id, task)
        if resolved is None:
            return None
        reason_code, episode_key, ep_sid = resolved
        cleanup_status = 'confirmed' if cl_info.get('cleanup_confirmed') is True else 'unknown'
        archived_ok = False
        if ep_sid and evidence is not None:
            try:
                archived_ok = SessionRuntime(evidence, task_id, ep_sid).read('result') is not None
            except Exception:
                archived_ok = False
        orders = [row.record for row in self._store.list_work_orders(task_id)]
        pending_cnt = sum(
            1 for w in orders
            if w.status in (statuses.PENDING, statuses.PAUSED) and not w.waiting_for
        )
        waiting_cnt = sum(
            1 for w in orders
            if w.status == statuses.WAITING
            or (w.status in (statuses.PENDING, statuses.PAUSED) and bool(w.waiting_for))
        )
        return build_task_recovery_card(
            card_id=f'task-recovery:{task_id}:{task.status}:{episode_key}',
            reason_code=reason_code,
            pending_count=pending_cnt,
            waiting_count=waiting_cnt,
            archived_output_confirmed=archived_ok,
            cleanup_status=cleanup_status,
            metadata={
                'task_id': task_id,
                'task_status': task.status,
                'reason_code': reason_code,
                'pending_count': pending_cnt,
                'waiting_count': waiting_cnt,
                'archived_output_confirmed': archived_ok,
                'cleanup_status': cleanup_status,
            },
        )

    def fulfill_external_input(
        self,
        conversation_id: str,
        work_order_id: str,
        request_id: str,
        text: str,
        *,
        submission_id: str | None = None,
    ) -> dict:
        """Record durable operator input bound to a pending external_input wait for Lead assessment.

        Strictly preserves kernel authority: this records durable evidence/advice for Lead to
        evaluate via input_resolutions and never self-certifies or bypasses admission gates.
        """
        if not isinstance(text, str) or not text.strip():
            raise ValueError(tr('补充信息不能为空。', 'External prerequisite input must not be empty.'))
        conversation, _ = self._conversation(conversation_id)
        task_id = conversation.get('task_id')
        if not task_id:
            raise ValueError(tr('当前会话尚未关联研究任务。', 'This conversation is not linked to a research task yet.'))
        if not task_accepts_advice(self._store, task_id):
            raise ValueError(tr(
                '当前研究任务已停止或结束，无法再补充外部条件。',
                'Current research task has stopped or finished and can no longer accept external prerequisites.',
            ))
        stored_wo = self._store.load_work_order(work_order_id)
        if (
            stored_wo is None
            or stored_wo.record.status != statuses.WAITING
            or stored_wo.record.waiting_for != 'external_input'
        ):
            raise ValueError(tr(
                '该专家已不再等待外部信息，无需重复补充。',
                'This specialist is no longer waiting for external input.',
            ))
        requests = pending_requests(self._store, task_id)
        bundle = requests.get(work_order_id)
        if bundle is None:
            raise ValueError(tr(
                '该专家已不再等待外部信息，无需重复补充。',
                'This specialist is no longer waiting for external input.',
            ))
        expected_req_id = bundle.get('request_id')
        if expected_req_id and request_id and expected_req_id != request_id:
            raise ValueError(tr(
                '该外部条件请求已更新，请刷新卡片后再补充。',
                'This external prerequisite request has changed; refresh the card and retry.',
            ))
        formatted = tr(
            f'[补充外部条件 · {work_order_id}/{request_id}] {text.strip()}',
            f'[External Prerequisite · {work_order_id}/{request_id}] {text.strip()}',
        )
        message = self.post_message(
            conversation['conversation_id'],
            formatted,
            agent_id=None,
            submission_id=submission_id,
        )
        return {
            'status': 'recorded',
            'task_id': task_id,
            'work_order_id': work_order_id,
            'request_id': request_id,
            'message': message,
        }

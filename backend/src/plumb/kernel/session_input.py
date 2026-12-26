"""Delivery receipts follow actual input submission, including live turn steering."""

import errno
import json
from itertools import count

from plumb.kernel.agents import AGENTS, bind_runtime
from plumb.persistence import write_gate
from plumb.persistence.conversation_messages import pending_messages, deliver_messages
from plumb.persistence.session_runtime import SessionRuntime
from plumb.persistence.write_gate import RepositoryBusy, is_transient_storage_busy
from plumb.persistence.supervision import (
    REQUESTS as SUPERVISION_REQUESTS,
    _identity_present,
    _report_request_id,
    interim_messages,
    pending_requests,
    record_report,
    record_steer,
)


def _read_receipt(runtime: SessionRuntime, phase: str) -> dict | None:
    try:
        return runtime.read(phase)
    except OSError as error:
        # An interrupted filesystem read must not turn a completed result into an executor error.
        unspecified_io = type(error) is OSError and error.errno is None
        if not (unspecified_io or error.errno == errno.EIO or is_transient_storage_busy(error)):
            raise
        raise RepositoryBusy(f'Cannot read {phase} receipt: {error}') from error


def _iter_phase_receipts(runtime: SessionRuntime, phase: str):
    """Read sequential phase blobs (``phase``, ``phase-2``, ...) in emission order."""
    for idx in count(1):
        key = phase if idx == 1 else f'{phase}-{idx}'
        receipt = _read_receipt(runtime, key)
        if receipt is None:
            return
        yield idx, key, receipt


class SessionInput:
    def __init__(self, store, evidence, task_id, session_id, *, ids=None, clock=None):
        self.store, self.task_id, self.session_id = store, task_id, session_id
        self.ids, self.clock = ids, clock
        self.runtime = SessionRuntime(evidence, task_id, session_id)
        session = store.load_session(session_id).record
        self.agent_id = session.agent_id
        self.role = session.role
        # Repair has frozen input: operator notes remain pending for the next research turn.
        self.initial = [] if session.repair_of_session_id else pending_messages(store, task_id, self.agent_id)
        self.initial_ids = {row['message_id'] for row in self.initial}
        self.stream_sequence = 0
        self.phase_counts = {}
        self.runtime_sequence = 0
        self.message_first_seen = {}
        self._unsynced_supervision = False
        self._pending_cache_version = None
        self._pending_cache_value = None

    def prompt(self, text):
        if not self.initial:
            return text
        messages = [{'id': row['message_id'], 'text': row['text']} for row in self.initial]
        return text + '\nOperator messages for this turn:\n' + json.dumps(messages, ensure_ascii=False)

    def pending(self):
        repo = getattr(self.store, '_repo', None)
        active_tx = getattr(repo, '_active_transaction', None)
        in_tx = callable(active_tx) and active_tx() is not None
        if self._unsynced_supervision and not in_tx:
            self._flush_unsynced_supervision_if_needed(self.clock.now() if self.clock is not None else 0)
            self._pending_cache_version = None
            self._pending_cache_value = None
        version_fn = getattr(repo, 'task_version', None)
        version = None if in_tx else (version_fn(self.task_id) if callable(version_fn) else None)
        if version is not None and version == self._pending_cache_version and self._pending_cache_value is not None:
            return [dict(item) for item in self._pending_cache_value]

        messages = [{'id': row['message_id'], 'text': row['text']}
                    for row in pending_messages(self.store, self.task_id, self.agent_id)
                    if row['message_id'] not in self.initial_ids]
        if self.role == 'lead':
            # Lead never receives phase-report supervision requests or delegated environment-gap
            # repair routes; skipping those projections avoids per-notification DB scans.
            result = messages
        else:
            from plumb.kernel.repair_input import pending_repair_inputs

            supervision = [{
                'id': 'supervision:' + row['request_id'],
                'text': ('Lead requests a concise phase report. Start a new interim public message '
                         'with this exact first line:\n'
                         f'[plumb-phase-report:{row["request_id"]}]\n'
                         'Then state the current phase, new evidence, '
                         'the concrete blocker if any, why the next step is justified, and what would '
                         'falsify the current route. Tie the handoff to your original criterion IDs, '
                         'existing evidence references and unresolved checks. State whether you have '
                         'an evidence-backed candidate Delivery or a concrete unresolved handoff; '
                         'do not keep this work order open just to finish the entire Task. '
                         'Do not reuse this marker in a final answer or '
                         'Delivery. This is an interim report; keep '
                         'working only where the existing authorization and evidence support it.'),
            } for row in pending_requests(self.store, self.task_id, self.session_id)]
            result = messages + supervision + pending_repair_inputs(self.store, self.task_id, self.session_id)
        if version is not None:
            self._pending_cache_version = version
            self._pending_cache_value = tuple(dict(item) for item in result)
        return [dict(item) for item in result]

    def delivered(self, message_id):
        self._pending_cache_version = None
        self._pending_cache_value = None
        if message_id.startswith('environment-gap:'):
            from plumb.kernel.repair_input import record_repair_delivered

            try:
                write_gate.run_settlement_write(
                    lambda: record_repair_delivered(self.store, self.ids, self.task_id, self.session_id, message_id)
                )
            except RepositoryBusy:
                pass
            return
        if message_id.startswith('supervision:'):
            # The message ID alone does not prove which turn accepted this request.
            # Supervision delivery is recorded by the exact input_steer lifecycle instead.
            return
        try:
            write_gate.run_settlement_write(lambda: deliver_messages(self.store, [message_id], self.session_id))
        except RepositoryBusy:
            pass

    def publish(self, event):
        phase = event['phase']
        self.runtime_sequence += 1
        seq = self.runtime_sequence
        first_seen = None
        if event.get('kind') == 'message':
            identity = tuple(event.get(key) for key in ('thread_id', 'turn_id', 'item_id'))
            if all(isinstance(value, str) and value for value in identity):
                first_seen = self.message_first_seen.setdefault(identity, seq)
        receipt = self._receipt_event(event, runtime_sequence=seq, first_seen_sequence=first_seen)
        if (phase.startswith('stream-') or phase == 'host-output') and hasattr(self.runtime, 'publish_stream'):
            reference = self.runtime.publish_stream(receipt)
        else:
            reference = self.runtime.append(receipt)
        self._supervision_event(event, reference, seq=seq, first_seen=first_seen)
        if phase in ('thread', 'turn'):
            try:
                bind_runtime(self.store, self.session_id, event)
            except RepositoryBusy:
                pass
        elif phase == 'native-goal-turn' and event.get('event') == 'started' and event.get('turn_id'):
            try:
                bind_runtime(
                    self.store,
                    self.session_id,
                    {
                        'turn_id': event['turn_id'],
                        **({'thread_id': event['thread_id']} if event.get('thread_id') else {}),
                    },
                )
            except RepositoryBusy:
                pass
        if phase in ('native-goal', 'native-goal-thread'):
            from plumb.kernel.native_goals import record_native_goal

            payload = (
                {**event, 'action': 'running', 'cleanup_confirmed': False}
                if phase == 'native-goal-thread' else event
            )
            try:
                write_gate.run_settlement_write(lambda: record_native_goal(self.store, self.session_id, payload))
            except RepositoryBusy:
                pass
        if phase == 'input_submitted' and self.initial_ids:
            try:
                write_gate.run_settlement_write(lambda: deliver_messages(self.store, self.initial_ids, self.session_id))
            except RepositoryBusy:
                pass
        return reference

    def _flush_unsynced_supervision_if_needed(self, now: float) -> None:
        if not self._unsynced_supervision or self.ids is None:
            return
        try:
            write_gate.run_settlement_write(
                lambda: _replay_supervision_and_steered_receipts(
                    self.store,
                    self.runtime,
                    self.session_id,
                    ids=self.ids,
                    task_id=self.task_id,
                    now=now,
                )
            )
            self._unsynced_supervision = False
        except RepositoryBusy:
            pass

    def _supervision_event(self, event, reference, *, seq: int, first_seen: int | None):
        source = {'id': reference.id, 'uri_or_blob_ref': reference.uri_or_blob_ref, 'sequence': seq}
        if first_seen is not None:
            source['first_seen_sequence'] = first_seen
        now = self.clock.now() if self.clock is not None else 0
        is_report_candidate = (
            event.get('kind') == 'message'
            and _report_request_id(event) is not None
            and _identity_present(event, item=True)
        )
        if is_report_candidate and getattr(self.runtime, 'evidence', None) is not None:
            sidecar = self._receipt_event(
                {
                    'phase': 'supervision_report',
                    'report_event': {
                        key: event.get(key)
                        for key in ('kind', 'event', 'text', 'thread_id', 'turn_id', 'item_id', 'message_phase')
                    },
                    'source': dict(source),
                    'reported_at': now,
                },
                runtime_sequence=seq,
            )
            self.runtime.append(sidecar)
        if self.ids is None:
            return
        self._flush_unsynced_supervision_if_needed(now)
        if event['phase'] == 'input_steer':
            try:
                write_gate.run_settlement_write(
                    lambda: record_steer(self.store, self.ids, self.task_id, self.session_id, event, source, now)
                )
            except RepositoryBusy:
                self._unsynced_supervision = True
        elif event.get('kind') == 'message':
            try:
                write_gate.run_settlement_write(
                    lambda: record_report(self.store, self.ids, self.task_id, self.session_id, event, source, now)
                )
            except RepositoryBusy:
                if is_report_candidate:
                    self._unsynced_supervision = True

    def _receipt_event(self, event, *, runtime_sequence: int | None = None, first_seen_sequence: int | None = None):
        extra = {}
        if runtime_sequence is not None and 'runtime_sequence' not in event:
            extra['runtime_sequence'] = runtime_sequence
        if first_seen_sequence is not None and 'first_seen_sequence' not in event:
            extra['first_seen_sequence'] = first_seen_sequence
        if event['phase'].startswith('stream-') or event['phase'] == 'host-output':
            # Model notifications and host command output share one append-only UI sequence.
            self.stream_sequence += 1
            return {**event, **extra, 'phase': f'stream-{self.stream_sequence}'}
        phase = event['phase']
        base_event = (
            {**event, **extra, 'initial_ids': sorted(self.initial_ids)}
            if phase == 'input_submitted' and self.initial_ids and 'initial_ids' not in event
            else ({**event, **extra} if extra else event)
        )
        count = self.phase_counts.get(phase, 0) + 1
        self.phase_counts[phase] = count
        # Preserve legacy ownership markers while allowing more than one turn per Session.
        return base_event if count == 1 else {**base_event, 'phase': f'{phase}-{count}', 'runtime_phase': phase}

    def interim_messages(self, thread_id, turn_id):
        now = self.clock.now() if self.clock is not None else 0
        self._flush_unsynced_supervision_if_needed(now)
        return interim_messages(self.store, self.task_id, self.session_id, thread_id, turn_id)

    def fields(self):
        agent = self.store._repo.load(AGENTS, self.agent_id) if self.agent_id else None
        return {'agent_id': self.agent_id,
                'thread_id': agent[0]['thread_id'] if agent else None,
                'agent_dir': agent[0]['agent_dir'] if agent else None,
                'tool_contract_version': agent[0].get('tool_contract_version', 1) if agent else 1,
                'prior_tool_contract': agent[0].get('tool_contract') if agent else None,
                'pending_input': self.pending, 'input_delivered': self.delivered,
                'publish_runtime': self.publish, 'interim_messages': self.interim_messages}


def _legacy_steer_sequence_floor(store, request_id: str) -> int:
    repo = getattr(store, '_repo', None)
    load_fn = getattr(repo, 'load', None)
    if not callable(load_fn) or not request_id:
        return 0
    loaded = load_fn(SUPERVISION_REQUESTS, request_id)
    if not (isinstance(loaded, tuple) and isinstance(loaded[0], dict)):
        return 0
    attempt = loaded[0].get('delivery_attempt')
    if not isinstance(attempt, dict):
        return 0
    sending_src = attempt.get('sending_source')
    seq = sending_src.get('sequence') if isinstance(sending_src, dict) else None
    return seq if type(seq) is int and seq > 0 else 0


def _replay_supervision_and_steered_receipts(
    store,
    runtime: SessionRuntime,
    session_id: str,
    *,
    ids=None,
    task_id: str | None = None,
    now: float = 0.0,
    steered_messages_out: list[str] | None = None,
) -> None:
    supervision_ops: list[tuple[int, int, int, str, dict, dict, float]] = []
    for idx, phase_key, steer_rec in _iter_phase_receipts(runtime, 'input_steer'):
        ev_kind = steer_rec.get('event')
        mid = str(steer_rec.get('message_id') or '')
        if not mid:
            continue
        if mid.startswith('supervision:'):
            if ids is not None and task_id and ev_kind in ('sending', 'acknowledged', 'failed'):
                raw_seq = steer_rec.get('runtime_sequence')
                if type(raw_seq) is int and raw_seq > 0:
                    seq = raw_seq
                else:
                    floor = _legacy_steer_sequence_floor(store, mid.removeprefix('supervision:'))
                    seq = max(idx, floor + idx)
                ev_id = f'{session_id}-process-{phase_key}'
                src = {'id': ev_id, 'uri_or_blob_ref': f'{task_id}/{ev_id}.blob', 'sequence': seq}
                supervision_ops.append((seq, 0, idx, 'steer', {**steer_rec, 'phase': 'input_steer'}, src, now))
            continue
        if ev_kind != 'acknowledged':
            continue
        if mid.startswith('environment-gap:'):
            if task_id:
                from plumb.kernel.repair_input import record_repair_delivered

                record_repair_delivered(store, ids, task_id, session_id, mid)
        elif steered_messages_out is not None and mid not in steered_messages_out:
            steered_messages_out.append(mid)

    if ids is not None and task_id:
        for idx, _phase_key, rep_rec in _iter_phase_receipts(runtime, 'supervision_report'):
            rep_event = rep_rec.get('report_event')
            rep_src = rep_rec.get('source')
            if not (isinstance(rep_event, dict) and isinstance(rep_src, dict)):
                continue
            seq = rep_src.get('sequence')
            if type(seq) is not int:
                raw_seq = rep_rec.get('runtime_sequence')
                if type(raw_seq) is not int:
                    continue
                seq = raw_seq
                rep_src = {**rep_src, 'sequence': seq}
            rep_at = rep_rec.get('reported_at')
            at_val = float(rep_at) if isinstance(rep_at, (int, float)) and not isinstance(rep_at, bool) else now
            supervision_ops.append((seq, 1, idx, 'report', rep_event, rep_src, at_val))

    supervision_ops.sort(key=lambda item: (item[0], item[1], item[2]))
    for _seq, _prio, _idx, kind, ev_body, src_body, at_val in supervision_ops:
        if kind == 'steer':
            record_steer(store, ids, task_id, session_id, ev_body, src_body, at_val)
        else:
            record_report(store, ids, task_id, session_id, ev_body, src_body, at_val)


def _latest_phase(runtime, *phases, required_key=None):
    """Legacy receipts lack sequence numbers. Preserve their phase and file order."""
    latest, latest_order = None, None
    for rank, phase in enumerate(phases):
        for index, _, receipt in _iter_phase_receipts(runtime, phase):
            if required_key and not receipt.get(required_key):
                continue
            sequence = receipt.get('runtime_sequence')
            order = (sequence if type(sequence) is int else 0, rank, index)
            if latest_order is None or order > latest_order:
                latest, latest_order = receipt, order
    return latest


def _restore_bindings(store, runtime, session_id):
    for _, _, thread in _iter_phase_receipts(runtime, 'thread'):
        if thread.get('thread_id'):
            bind_runtime(store, session_id, thread)

    # A terminal receipt names the final turn even when the runtime emitted several turns.
    for phase in ('settlement_busy', 'result'):
        turn = _read_receipt(runtime, phase)
        if turn and turn.get('turn_id'):
            break
    else:
        turn = _latest_phase(runtime, 'turn', 'native-goal-turn', required_key='turn_id')
    if turn:
        bind_runtime(store, session_id, {'turn_id': turn['turn_id'], 'thread_id': turn.get('thread_id')})

    goal = _latest_phase(runtime, 'native-goal-thread', 'native-goal')
    if goal:
        from plumb.kernel.native_goals import record_native_goal

        if (goal.get('runtime_phase') or goal.get('phase')) == 'native-goal-thread':
            goal = {**goal, 'action': 'running', 'cleanup_confirmed': False}
        record_native_goal(store, session_id, goal)


def reconcile_submitted_session_inputs(
    store,
    runtime: SessionRuntime | None,
    session_id: str,
    *,
    fallback_initial_ids=(),
    ids=None,
    task_id: str | None = None,
    now: float = 0.0,
    force_deliver_fallback: bool = False,
    result=None,
) -> None:
    """Replay durable bindings and acknowledgements before a session can be released."""
    evidence = getattr(runtime, 'evidence', None)
    has_receipts = callable(getattr(evidence, 'exists', None))
    to_deliver = []
    submitted = False
    if has_receipts:
        _restore_bindings(store, runtime, session_id)
        for _, _, receipt in _iter_phase_receipts(runtime, 'input_submitted'):
            submitted = True
            to_deliver.extend(receipt.get('initial_ids') or ())
    thread_id = getattr(result, 'thread_id', None)
    turn_id = getattr(result, 'turn_id', None)
    if thread_id or turn_id:
        bind_runtime(store, session_id, {'thread_id': thread_id, 'turn_id': turn_id})
    if submitted or force_deliver_fallback:
        to_deliver.extend(fallback_initial_ids or ())
    if has_receipts:
        _replay_supervision_and_steered_receipts(
            store, runtime, session_id, ids=ids, task_id=task_id, now=now,
            steered_messages_out=to_deliver,
        )
    if to_deliver:
        deliver_messages(store, to_deliver, session_id)

"""Adversarial cross-component regression suite for report_04.md (P1-1..P1-4, P2-1..P2-7, P3-1)
and 5-team horizontal findings (H1..H12).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from plumb.cli.constrained_display import constrained_lines
from plumb.cli.doctor_display import format_doctor_notice
from plumb.cli.i18n import set_lang
from plumb.cli.terminal_chat import ChatController
from plumb.cli.terminal_render import conversation_reply, report_text, status_text
from plumb.contracts import SessionResult, UsageRecord
from plumb.contracts.card_copy import localize_pending_card
from plumb.executor.base import Executor, ExecutorError
from plumb.kernel import KernelStore, ManualClock, statuses
from plumb.kernel.pause import pause_details
from plumb.kernel.product_material_index import read_product_material_index
from plumb.kernel.records import Session, Task, WorkOrder
from plumb.kernel.runtime_failures import execution_failures, retry_state
from plumb.metering import MeteringStore
from plumb.persistence.provider_cooldown import record_quota_exhaustion
from plumb.persistence.repository import Repository
from plumb.persistence.session_runtime import SessionRuntime, append_jsonl_frame
from plumb.persistence.write_gate import RepositoryBusy, gate_diagnostics
from plumb.service.facade import build_service
from plumb.service.ui_stream import _StreamSubscriptionState
from plumb.workflow.conductor.impact import freeze_turn, turn_for
from plumb.workflow.conductor.planning_protocol import choices_for, freeze_choices
from plumb.workflow.conductor.planning_status import record_problem

_CJK_RE = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]')


class _FunctionalExecutor(Executor):
    runtime_protocol = 'executor/v1'
    supports_host_tools = False

    def __init__(self, handler):
        self._handler = handler
        self.calls: list[tuple[str, str]] = []

    def run(self, request) -> SessionResult:
        sid = Path(request.session_dir).name if getattr(request, 'session_dir', None) else 'sess-unknown'
        role = getattr(request, 'role', 'expert')
        self.calls.append((sid, role))
        return self._handler(request, sid)


def _build_test_env(tmp: str, handler, *, clock: ManualClock | None = None):
    clk = clock or ManualClock(1000.0)
    ex = _FunctionalExecutor(handler)
    svc = build_service(
        db_path=Path(tmp) / 'plumb.sqlite3',
        evidence_root=Path(tmp) / 'evidence',
        executor=ex,
        product_id='default',
        clock=clk,
    )
    return svc, ex, clk


def _shutdown(svc) -> None:
    try:
        svc.shutdown_worker()
    finally:
        svc._store._repo.close()


def _valid_expert_delivery(svc, request, sid: str) -> dict:
    from plumb.kernel.artifact_staging import default_media_type, stage_artifact

    session_dir = Path(request.session_dir)
    session = svc._store.load_session(sid).record
    work = svc._store.load_work_order(session.work_order_id).record
    obs_id = f'obs-{sid}'
    svc._evidence.put(request.task_id, obs_id, b'verified extractor observation', kind='host_observation')
    work_dir = session_dir / 'work'
    work_dir.mkdir(parents=True, exist_ok=True)
    archive_file = (work_dir / 'extracted_tree.tar.gz').resolve()
    archive_file.write_bytes(b'gzip-placeholder-bytes')
    loc_json = json.dumps({
        'version': 1,
        'kind': 'host_archive',
        'archive_path': str(archive_file),
        'archive_bytes': archive_file.stat().st_size,
        'source_ref': f'task-target:{request.task_id}',
        'evidence_refs': [obs_id],
    })
    receipt = stage_artifact(
        svc._store,
        svc._evidence,
        svc._ids,
        session,
        {
            'relative_path': 'extraction_location.json',
            'media_type': default_media_type('extraction_location.json') or 'application/json',
            'content': loc_json,
            'evidence_refs': [obs_id],
        },
        call_id='stage-1',
    )
    assert receipt['staging_status'] == 'staged', f'staging failed: {receipt}'
    art_ref = receipt['artifact_ref']
    gate_items = (work.expert_exit_gate or {}).get('items', ())
    gate_id = (work.expert_exit_gate or {}).get('id', f'gate-{work.expert_id}')
    output = {
        'work_order_id': work.work_order_id,
        'status': 'complete',
        'findings': [],
        'goal_coverage': [
            {
                'criterion_id': item['id'],
                'verdict': 'met',
                'evidence_ref': [obs_id, art_ref],
                'reason': f'{work.expert_id} completed {item["id"]}',
            }
            for item in session.acceptance_items
        ],
        'open_items': [],
        'evidence_produced': [],
        'material_dependencies': [],
        'prerequisite_requests': [],
        'exit_gate_coverage': [
            {
                'gate_id': gate_id,
                'item_id': item['id'],
                'verdict': 'met',
                'reason': f'{work.expert_id} satisfied {item["id"]}',
                'evidence_refs': [obs_id, art_ref],
                'artifact_paths': ['extraction_location.json'],
            }
            for item in gate_items
        ],
        'artifacts': [],
        'artifact_refs': [art_ref],
        'external_input_requests': [],
        'runtime_prerequisite_gaps': [],
        'host_control_waits': [],
    }
    allowed_keys = set((request.output_schema or {}).get('properties', output))
    return {k: v for k, v in output.items() if k in allowed_keys}


class Report04P1KernelAndSchedulerRemediationTests(unittest.TestCase):
    def tearDown(self):
        set_lang('zh')

    def test_p1_1_adaptive_convergence_recovers_after_double_busy_settlement_multi_round(self):
        """P1-1: After double write-busy leaves result + settlement_busy, _drive_convergence
        reconciles the orphaned Lead session (both past lease expiry and immediately) and converges.
        """
        for advance_past_lease in (True, False):
            with self.subTest(advance_past_lease=advance_past_lease), tempfile.TemporaryDirectory() as tmp:
                clk = ManualClock(1000.0)
                lead_turns = {'count': 0}
                svc_ref: dict = {}

                def _handler(req, sid):
                    svc = svc_ref['svc']
                    SessionRuntime(svc._evidence, req.task_id, sid).append(
                        {'phase': 'finished', 'cleanup_confirmed': True}
                    )
                    if req.role == 'lead':
                        lead_turns['count'] += 1
                        wos = svc._store.list_work_orders(req.task_id)
                        has_done = any(w.record.status == statuses.COMPLETED for w in wos)
                        if not has_done:
                            payload = {
                                'progress_narrative': 'dispatching initial extraction order',
                                'next_work_orders': [{
                                    'profile_id': 'extractor',
                                    'goal': 'extract workspace bundle',
                                    'priority': 1,
                                    'acceptance': ['Deliver extraction_location.json.'],
                                }],
                                'stop_recommendation': False,
                            }
                        else:
                            payload = {
                                'progress_narrative': 'all open avenues settled cleanly',
                                'next_work_orders': [],
                                'stop_recommendation': True,
                            }
                        return SessionResult(
                            task_id=req.task_id,
                            output=payload,
                            thread_id=f'th-{sid}',
                            turn_id=f'tu-{sid}',
                            usage=UsageRecord(input_tokens=9100, output_tokens=1200, cached_input_tokens=300, complete=True),
                        )
                    return SessionResult(
                        task_id=req.task_id,
                        output=_valid_expert_delivery(svc, req, sid),
                        thread_id=f'th-{sid}',
                        turn_id=f'tu-{sid}',
                        usage=UsageRecord(input_tokens=400, output_tokens=150, complete=True),
                    )

                svc, ex, _ = _build_test_env(tmp, _handler, clock=clk)
                svc_ref['svc'] = svc
                try:
                    tid = svc.start(
                        scope='local', goal='audit adaptive target', read_roots=(tmp,), _initialize_materials=False,
                    )['task_id']
                    svc._record_control(tid, 'approved')
                    self.assertEqual(svc._store.list_work_orders(tid), [])

                    orig_tx = svc._store.transaction
                    inject = {'active': True}

                    def _double_busy_tx(*args, **kwargs):
                        if inject['active'] and kwargs.get('label') in (
                            'conductor.lead_settle', 'kernel.record_executor_error',
                        ):
                            raise RepositoryBusy('injected double write busy')
                        return orig_tx(*args, **kwargs)

                    with patch('plumb.persistence.write_gate.time.sleep'), \
                         patch.object(svc._store, 'transaction', side_effect=_double_busy_tx):
                        first_out = svc._conductor.plan_round(tid)

                    first_lead = first_out.lead_session_id
                    self.assertTrue(first_out.waiting)
                    self.assertEqual(svc._store.load_session(first_lead).record.status, statuses.SESSION_RUNNING)
                    self.assertIsNotNone(SessionRuntime(svc._evidence, tid, first_lead).read('settlement_busy'))
                    self.assertNotIn(first_lead, MeteringStore(svc._store._repo).by_session(tid))

                    inject['active'] = False
                    if advance_past_lease:
                        clk.advance(350.0)  # 1000 -> 1350 > lease expiry 1300
                    orig_wait = svc._kernel.wait_for_activity

                    def _advancing_wait(task_id, timeout=0.1):
                        clk.advance(max(float(timeout or 0.1), 1.0))
                        return orig_wait(task_id, timeout=0.01)

                    with patch.object(svc._kernel, 'wait_for_activity', side_effect=_advancing_wait):
                        svc._conductor._drive_convergence(tid)

                    self.assertEqual(svc._store.load_session(first_lead).record.status, statuses.SESSION_BLOCKED)
                    by_sess = MeteringStore(svc._store._repo).by_session(tid)
                    self.assertIn(first_lead, by_sess)
                    self.assertEqual((by_sess[first_lead].complete, by_sess[first_lead].input_tokens), (True, 9100))
                    fails = [f for f in execution_failures(svc._store, tid) if f['session_id'] == first_lead]
                    self.assertEqual(len(fails), 1)
                    self.assertEqual(fails[0]['error_kind'], 'repository_busy')
                    self.assertGreaterEqual(lead_turns['count'], 2)
                    self.assertTrue(
                        any(w.record.expert_id == 'extractor' and w.record.status == statuses.COMPLETED
                            for w in svc._store.list_work_orders(tid))
                    )
                finally:
                    _shutdown(svc)

    def test_p1_1_four_consecutive_double_busy_rounds_auto_pause_cleanly(self):
        """4 consecutive double-busy Lead settlements reconcile and trigger repository_busy_exhausted pause."""
        with tempfile.TemporaryDirectory() as tmp:
            clk = ManualClock(1000.0)
            svc_ref: dict = {}

            def _handler(req, sid):
                SessionRuntime(svc_ref['svc']._evidence, req.task_id, sid).append(
                    {'phase': 'finished', 'cleanup_confirmed': True}
                )
                return SessionResult(
                    task_id=req.task_id,
                    output={'progress_narrative': 'plan', 'next_work_orders': [], 'stop_recommendation': True},
                    usage=UsageRecord(input_tokens=500, output_tokens=80, complete=True),
                )

            svc, ex, _ = _build_test_env(tmp, _handler, clock=clk)
            svc_ref['svc'] = svc
            try:
                tid = svc.start(scope='local', goal='audit', read_roots=(tmp,), _initialize_materials=False)['task_id']
                orig_tx = svc._store.transaction
                block_error_tx = {'on': False}

                def _selective_tx(*args, **kwargs):
                    lbl = kwargs.get('label')
                    if lbl == 'conductor.lead_settle':
                        raise RepositoryBusy('settle busy')
                    if lbl == 'kernel.record_executor_error' and block_error_tx['on']:
                        raise RepositoryBusy('error tx busy')
                    return orig_tx(*args, **kwargs)

                with patch('plumb.persistence.write_gate.time.sleep'), \
                     patch.object(svc._store, 'transaction', side_effect=_selective_tx):
                    for step_advance in (0.0, 2.5, 4.5, 8.5):
                        if step_advance:
                            clk.advance(step_advance)
                        block_error_tx['on'] = False
                        # Reconcile previous settlement_busy, then block error tx for new Lead
                        svc._conductor._reconcile_planning_sessions(tid)
                        if svc._store.load_task(tid).record.status == statuses.PAUSED:
                            break
                        block_error_tx['on'] = True
                        svc._conductor.plan_round(tid)
                    block_error_tx['on'] = False
                    svc._conductor._reconcile_planning_sessions(tid)

                task = svc._store.load_task(tid).record
                self.assertEqual(task.status, statuses.PAUSED)
                self.assertEqual(pause_details(svc._store, task)['source'], 'repository_busy_exhausted')
                self.assertEqual(len(ex.calls), 4)
            finally:
                _shutdown(svc)

    def test_p1_2_and_h2_sync_executor_error_no_name_error_and_retry_safe_append_only_evidence(self):
        """P1-2 + H2: Real executor.run raising ExecutorError on sync Lead & sync Expert paths never raises
        NameError or EvidenceStore append-only ValueError when record_executor_error retries on write-busy.
        """
        with tempfile.TemporaryDirectory() as tmp:
            clk = ManualClock(1000.0)
            svc_ref: dict = {}

            def _raising_executor(req, sid):
                SessionRuntime(svc_ref['svc']._evidence, req.task_id, sid).append(
                    {'phase': 'finished', 'cleanup_confirmed': True}
                )
                clk.advance(3.25)
                partial = SessionResult(
                    req.task_id,
                    None,
                    UsageRecord(input_tokens=19, output_tokens=5, complete=False),
                    stop_reason='executor_error',
                )
                raise ExecutorError(
                    'simulated sync transport fault',
                    cleanup_confirmed=False,
                    partial_result=partial,
                    raw_stdout='{"event":"partial"}',
                    diagnostics={'error_kind': 'transport_dropped'},
                )

            svc, _ex, _ = _build_test_env(tmp, _raising_executor, clock=clk)
            svc_ref['svc'] = svc
            try:
                # 1. Sync Lead path (disable research_reform so _execute calls kernel.execute_session directly)
                tid_sync = svc.start(
                    scope='local', goal='sync lead test', read_roots=(tmp,),
                    _research_reform=False, _initialize_materials=False,
                )['task_id']
                orig_tx = svc._store.transaction
                flaky = {'count': 0}

                def _flaky_err_tx(*args, **kwargs):
                    if kwargs.get('label') == 'kernel.record_executor_error' and flaky['count'] == 0:
                        flaky['count'] += 1
                        raise RepositoryBusy('first failure record busy')
                    return orig_tx(*args, **kwargs)

                with patch('plumb.persistence.write_gate.time.sleep'), \
                     patch.object(svc._store, 'transaction', side_effect=_flaky_err_tx):
                    out = svc._conductor.plan_round(tid_sync)

                self.assertEqual(flaky['count'], 1)
                self.assertTrue(out.execution_failed)
                lead_fails = execution_failures(svc._store, tid_sync)
                self.assertEqual(len(lead_fails), 1)
                self.assertEqual(lead_fails[0]['error_kind'], 'transport_dropped')
                self.assertNotEqual(lead_fails[0]['error_kind'], 'internal_prestart_error')
                self.assertIs(lead_fails[0]['cleanup_confirmed'], False)
                lead_sid = lead_fails[0]['session_id']
                lead_usage = MeteringStore(svc._store._repo).by_session(tid_sync)[lead_sid]
                lead_acct = svc._store._repo.load('session_accounting', lead_sid)[0]
                self.assertEqual((lead_usage.input_tokens, lead_acct['elapsed_s']), (19, 3.25))

                # 2. Sync Expert path via real kernel.run_round -> execute_claimed
                tid_exp = svc.start(
                    scope='local', goal='expert sync error', read_roots=(tmp,),
                    _research_reform=False, _initialize_materials=False,
                )['task_id']
                svc._store.create_work_order(
                    WorkOrder('wo-sync-1', tid_exp, 'extract files', ('extracted',), 'extractor',
                              targets=(tmp,), status=statuses.PENDING)
                )
                flaky['count'] = 0
                with patch('plumb.persistence.write_gate.time.sleep'), \
                     patch.object(svc._store, 'transaction', side_effect=_flaky_err_tx):
                    svc._kernel.run_round(tid_exp)

                exp_fails = execution_failures(svc._store, tid_exp)
                self.assertEqual(len(exp_fails), 1)
                self.assertEqual(exp_fails[0]['error_kind'], 'transport_dropped')
                self.assertIs(exp_fails[0]['cleanup_confirmed'], False)
                exp_sid = exp_fails[0]['session_id']
                exp_usage = MeteringStore(svc._store._repo).by_session(tid_exp)[exp_sid]
                exp_acct = svc._store._repo.load('session_accounting', exp_sid)[0]
                self.assertEqual((exp_usage.input_tokens, exp_acct['elapsed_s']), (19, 3.25))
            finally:
                _shutdown(svc)

    def test_p1_3_and_h1_async_lead_fault_accounting_write_busy_preserves_error_usage_and_unconfirmed_cleanup(self):
        """P1-3 + H1: Async Lead fault accounting hitting 1 or 4 RepositoryBusy errors preserves original
        error_kind, 7 input tokens, 4.0s elapsed, and cleanup_confirmed=False (never fabricating True).
        """
        for busy_budget in (1, 4):
            with self.subTest(busy_budget=busy_budget), tempfile.TemporaryDirectory() as tmp:
                clk = ManualClock(2000.0)
                svc_ref: dict = {}

                def _async_fault_executor(req, sid):
                    SessionRuntime(svc_ref['svc']._evidence, req.task_id, sid).append(
                        {'phase': 'finished', 'cleanup_confirmed': True}
                    )
                    clk.advance(4.0)
                    partial = SessionResult(
                        req.task_id,
                        None,
                        UsageRecord(input_tokens=7, output_tokens=0, complete=False),
                        stop_reason='executor_error',
                    )
                    raise ExecutorError(
                        'remote side effect unconfirmed',
                        cleanup_confirmed=False,
                        partial_result=partial,
                        diagnostics={'error_kind': 'remote_cleanup_unconfirmed'},
                    )

                svc, _ex, _ = _build_test_env(tmp, _async_fault_executor, clock=clk)
                svc_ref['svc'] = svc
                try:
                    tid = svc.start(
                        scope='local', goal='async lead fault busy', read_roots=(tmp,), _initialize_materials=False,
                    )['task_id']
                    orig_tx = svc._store.transaction
                    remaining = {'n': busy_budget}

                    def _busy_err_tx(*args, **kwargs):
                        if kwargs.get('label') == 'kernel.record_executor_error' and remaining['n'] > 0:
                            remaining['n'] -= 1
                            raise RepositoryBusy('injected fault accounting busy')
                        return orig_tx(*args, **kwargs)

                    with patch('plumb.persistence.write_gate.time.sleep'), \
                         patch.object(svc._store, 'transaction', side_effect=_busy_err_tx):
                        out = svc._conductor.plan_round(tid)

                    self.assertEqual(remaining['n'], 0)
                    self.assertEqual(out.reason, 'remote side effect unconfirmed')
                    sid = out.lead_session_id
                    self.assertFalse(SessionRuntime(svc._evidence, tid, sid).cleanup_receipt()['cleanup_confirmed'])
                    fails = [f for f in execution_failures(svc._store, tid) if f['session_id'] == sid]
                    self.assertEqual(len(fails), 1)
                    self.assertEqual(fails[0]['error_kind'], 'remote_cleanup_unconfirmed')
                    self.assertIs(fails[0]['cleanup_confirmed'], False)
                    self.assertIsNone(fails[0]['retry_at'])
                    r_state = retry_state(svc._store, tid)
                    self.assertIsNone(r_state['retry_at'])
                    self.assertIs(r_state['cleanup_confirmed'], False)
                    usage_rec = MeteringStore(svc._store._repo).by_session(tid)[sid]
                    acct_rec = svc._store._repo.load('session_accounting', sid)[0]
                    self.assertEqual((usage_rec.input_tokens, acct_rec['elapsed_s']), (7, 4.0))
                finally:
                    _shutdown(svc)

    def test_h3_expert_double_write_busy_reconciles_without_pausing_deadlock(self):
        """H3: Expert double write-busy returns settlement_busy sentinel, never wedges task in PAUSING,
        and reconciles + completes on subsequent rounds.
        """
        with tempfile.TemporaryDirectory() as tmp:
            clk = ManualClock(3000.0)
            svc_ref: dict = {}

            def _expert_ok(req, sid):
                svc = svc_ref['svc']
                SessionRuntime(svc._evidence, req.task_id, sid).append({'phase': 'finished', 'cleanup_confirmed': True})
                if req.role == 'lead':
                    return SessionResult(
                        task_id=req.task_id,
                        output={
                            'progress_narrative': 'dispatch extractor',
                            'next_work_orders': [{
                                'profile_id': 'extractor',
                                'goal': 'extract archive',
                                'priority': 1,
                                'acceptance': ['Deliver extraction_location.json.'],
                            }],
                            'stop_recommendation': False,
                        },
                        usage=UsageRecord(input_tokens=200, output_tokens=60, complete=True),
                    )
                return SessionResult(
                    task_id=req.task_id,
                    output=_valid_expert_delivery(svc, req, sid),
                    usage=UsageRecord(input_tokens=320, output_tokens=90, complete=True),
                )

            svc, ex, _ = _build_test_env(tmp, _expert_ok, clock=clk)
            svc_ref['svc'] = svc
            try:
                tid = svc.start(scope='local', goal='expert double busy', read_roots=(tmp,), _initialize_materials=False)['task_id']
                svc._record_control(tid, 'approved')
                plan_out = svc._conductor.plan_round(tid)
                wo_id = plan_out.materialized[0]
                ex.calls.clear()
                orig_tx = svc._store.transaction
                inject = {'on': True}

                def _double_busy(*args, **kwargs):
                    if inject['on'] and kwargs.get('label') in ('kernel.commit_delivery', 'kernel.record_executor_error'):
                        raise RepositoryBusy('expert double busy')
                    return orig_tx(*args, **kwargs)

                with patch('plumb.persistence.write_gate.time.sleep'), \
                     patch.object(svc._store, 'transaction', side_effect=_double_busy):
                    r1 = svc._conductor.dispatch_batch(tid)

                self.assertNotIn(svc._store.load_task(tid).record.status, (statuses.PAUSING, statuses.CANCELLING))
                self.assertEqual(r1.dispatched, (wo_id,))
                self.assertEqual(r1.completed, ())
                first_sid = ex.calls[0][0]
                self.assertIsNotNone(SessionRuntime(svc._evidence, tid, first_sid).read('settlement_busy'))

                inject['on'] = False
                svc._conductor.dispatch_batch(tid)
                self.assertEqual(svc._store.load_session(first_sid).record.status, statuses.SESSION_BLOCKED)
                self.assertEqual(svc._store.load_work_order(wo_id).record.status, statuses.PENDING)
                self.assertEqual(svc._store.load_work_order(wo_id).record.waiting_for, 'storage_retry')

                clk.advance(2.5)
                svc._conductor.dispatch_batch(tid)
                self.assertEqual(svc._store.load_work_order(wo_id).record.status, statuses.COMPLETED)
            finally:
                _shutdown(svc)

    def test_p1_4_scheduler_terminal_write_busy_returns_settlement_pending_and_reconciles_without_redispatch(self):
        """P1-4: PersistentScheduler never returns 'completed' on unpersisted terminal state, reconciles
        via run_once() without re-running dispatch(), and mints a new queued row when re-enqueued.
        """
        with tempfile.TemporaryDirectory() as tmp:
            svc, _ex, _clk = _build_test_env(tmp, lambda req, _sid: SessionResult(req.task_id, output={}))
            try:
                tid = svc.start(scope='local', goal='scheduler p1-4', read_roots=(tmp,), _initialize_materials=False)['task_id']
                dispatch_calls = {'n': 0}

                def _pausing_dispatch(task_id, _mode, _opts):
                    dispatch_calls['n'] += 1
                    with svc._store.transaction() as tx:
                        t = tx.load_task(task_id)
                        tx.save_task(type(t)(t.record.with_status(statuses.PAUSED), t.revision))
                    return {'task_id': task_id, 'status': 'paused', 'converged': False}

                svc._scheduler.dispatch = _pausing_dispatch
                orig_tx = svc._store.transaction

                # Case 1: Single write-busy retries in-round and returns committed 'paused'
                inv1 = svc.enqueue(tid)['invocation_id']
                once_busy = {'n': 1}

                def _flaky_finish(*args, **kwargs):
                    if kwargs.get('label') == 'scheduler.finish_invocation' and once_busy['n'] > 0:
                        once_busy['n'] -= 1
                        raise RepositoryBusy('finish busy once')
                    return orig_tx(*args, **kwargs)

                with patch('plumb.persistence.write_gate.time.sleep'), \
                     patch.object(svc._store, 'transaction', side_effect=_flaky_finish):
                    res1 = svc.run_invocation(inv1)
                self.assertEqual((res1['status'], svc._store._repo.load('dispatch_requests', inv1)[0]['status']), ('paused', 'paused'))
                self.assertEqual(dispatch_calls['n'], 1)

                # Reset task to RUNNING for Case 2: All 3 finish_invocation attempts fail -> settlement_pending
                with svc._store.transaction() as tx:
                    t = tx.load_task(tid)
                    tx.save_task(type(t)(t.record.with_status(statuses.RUNNING), t.revision))
                inv2 = svc.enqueue(tid)['invocation_id']

                def _always_busy_finish(*args, **kwargs):
                    if kwargs.get('label') == 'scheduler.finish_invocation':
                        raise RepositoryBusy('finish busy exhausted')
                    return orig_tx(*args, **kwargs)

                with patch('plumb.persistence.write_gate.time.sleep'), \
                     patch.object(svc._store, 'transaction', side_effect=_always_busy_finish):
                    res2 = svc.run_invocation(inv2)
                self.assertEqual(res2['status'], 'settlement_pending')
                self.assertNotEqual(res2['status'], 'completed')
                self.assertTrue(res2.get('settlement_pending'))
                self.assertTrue(res2.get('error'))
                self.assertEqual(svc._store._repo.load('dispatch_requests', inv2)[0]['status'], 'running')
                self.assertEqual(dispatch_calls['n'], 2)

                # Lock clears -> run_once() finalizes inv2 to 'paused' WITHOUT re-calling dispatch()
                reconciled_res = svc._scheduler.run_once()
                self.assertEqual(reconciled_res['invocation_id'], inv2)
                self.assertEqual(reconciled_res['status'], 'paused')
                self.assertEqual(svc._store._repo.load('dispatch_requests', inv2)[0]['status'], 'paused')
                self.assertEqual(dispatch_calls['n'], 2)

                # Case 3: Exact report_04.md experiment — flip task back to RUNNING and enqueue directly
                with svc._store.transaction() as tx:
                    t = tx.load_task(tid)
                    tx.save_task(type(t)(t.record.with_status(statuses.RUNNING), t.revision))
                inv3 = svc.enqueue(tid)['invocation_id']
                with patch('plumb.persistence.write_gate.time.sleep'), \
                     patch.object(svc._store, 'transaction', side_effect=_always_busy_finish):
                    res3 = svc.run_invocation(inv3)
                self.assertEqual(res3['status'], 'settlement_pending')
                self.assertEqual(svc._store._repo.load('dispatch_requests', inv3)[0]['status'], 'running')

                with svc._store.transaction() as tx:
                    t = tx.load_task(tid)
                    tx.save_task(type(t)(t.record.with_status(statuses.RUNNING), t.revision))
                inv4_body = svc.enqueue(tid)
                self.assertNotEqual(inv4_body['invocation_id'], inv3)
                self.assertEqual(inv4_body['status'], 'queued')
                self.assertEqual(svc._store._repo.load('dispatch_requests', inv3)[0]['status'], 'paused')
            finally:
                _shutdown(svc)


class Report04P2AndP3CrossComponentTests(unittest.TestCase):
    def tearDown(self):
        set_lang('zh')

    def test_p2_1_and_h8_empty_messages_skip_write_tx_and_nonempty_messages_survive_single_busy(self):
        """P2-1 + H8: Empty initial_ids opens 0 messages.deliver write transactions; non-empty initial_ids
        survives a single messages.deliver RepositoryBusy in the first Lead turn without rerunning Lead.
        """
        with tempfile.TemporaryDirectory() as tmp:
            def _plan_handler(req, _sid):
                return SessionResult(
                    task_id=req.task_id,
                    output={
                        'progress_narrative': 'planned extraction',
                        'next_work_orders': [{
                            'profile_id': 'extractor',
                            'goal': 'extract bundle',
                            'priority': 1,
                            'acceptance': ['extracted'],
                            'targets': [tmp],
                        }],
                        'stop_recommendation': False,
                    },
                    thread_id='th-p21',
                    turn_id='tu-p21',
                    usage=UsageRecord(input_tokens=100, output_tokens=40, complete=True),
                )

            svc, ex, _clk = _build_test_env(tmp, _plan_handler)
            try:
                tid1 = svc.start(scope='local', goal='empty msgs', read_roots=(tmp,), _initialize_materials=False)['task_id']
                tx_labels: list[str] = []
                orig_tx = svc._store.transaction

                def _spy_tx(*args, **kwargs):
                    tx_labels.append(str(kwargs.get('label') or ''))
                    return orig_tx(*args, **kwargs)

                with patch.object(svc._store, 'transaction', side_effect=_spy_tx):
                    svc._conductor.plan_round(tid1)
                self.assertNotIn('messages.deliver', tx_labels)

                # Non-empty queued user message + 1 write-busy on messages.deliver
                tid2 = svc.start(scope='local', goal='with user msg', read_roots=(tmp,), _initialize_materials=False)['task_id']
                svc._store._repo.save('conversation_messages', 'msg-101', {
                    'message_id': 'msg-101', 'conversation_id': 'conv-p21', 'task_id': tid2,
                    'role': 'user', 'agent_id': None, 'text': 'focus on auth routes', 'status': 'queued',
                }, 0)
                ex.calls.clear()
                busy_once = {'n': 1}

                def _busy_deliver_once(*args, **kwargs):
                    if kwargs.get('label') == 'messages.deliver' and busy_once['n'] > 0:
                        busy_once['n'] -= 1
                        raise RepositoryBusy('deliver busy once')
                    return orig_tx(*args, **kwargs)

                with patch('plumb.persistence.write_gate.time.sleep'), \
                     patch.object(svc._store, 'transaction', side_effect=_busy_deliver_once):
                    out2 = svc._conductor.plan_round(tid2)

                self.assertEqual(busy_once['n'], 0)
                self.assertFalse(out2.waiting)
                self.assertEqual(len(ex.calls), 1)
                self.assertTrue(any(w.record.expert_id == 'extractor' for w in svc._store.list_work_orders(tid2)))
                self.assertEqual(svc._store._repo.load('conversation_messages', 'msg-101')[0]['status'], 'delivered')
            finally:
                _shutdown(svc)

    def test_p2_2_and_h4_uncommitted_material_index_never_leaks_to_disk_on_rollback(self):
        """P2-2 + H4: Pre-commit write-busy rollback leaves zero materials/index.json on disk;
        committed retry publishes disk files matching committed SQLite state.
        """
        with tempfile.TemporaryDirectory() as tmp:
            def _material_plan_handler(req, _sid):
                return SessionResult(
                    task_id=req.task_id,
                    output={
                        'progress_narrative': 'publish empty valid material index',
                        'materials_index': {
                            'version': 1,
                            'product_id': 'default',
                            'entries': [],
                        },
                        'next_work_orders': [{
                            'profile_id': 'extractor',
                            'goal': 'extract source',
                            'priority': 1,
                            'acceptance': ['extracted'],
                            'targets': [tmp],
                        }],
                        'stop_recommendation': False,
                    },
                    usage=UsageRecord(input_tokens=220, output_tokens=60, complete=True),
                )

            svc, _ex, clk = _build_test_env(tmp, _material_plan_handler)
            try:
                tid = svc.start(
                    scope='local', goal='material index atomicity', read_roots=(tmp,),
                    _research_reform=False, _initialize_materials=False,
                )['task_id']
                # Legacy non-PortBus mode exercises Lead-published materials_index
                index_disk_path = svc._store.sessions_root / 'default' / 'materials' / 'index.json'
                orig_commit = sqlite3.Connection.commit
                fail_commits = {'n': 3}

                # Inject RepositoryBusy right at COMMIT boundary of conductor.lead_settle
                orig_repo_tx = svc._store._repo.transaction

                def _commit_fail_lead_settle(*args, **kwargs):
                    if kwargs.get('label') == 'conductor.lead_settle' and fail_commits['n'] > 0:
                        from contextlib import contextmanager

                        @contextmanager
                        def _wrapped():
                            with orig_repo_tx(*args, **kwargs) as tx:
                                yield tx
                                fail_commits['n'] -= 1
                                raise RepositoryBusy(
                                    'Repository write lock remained busy during COMMIT and rolled back (transaction_started=True).',
                                    diagnostics={'failed_stage': 'commit', 'transaction_started': True},
                                )

                        return _wrapped()
                    return orig_repo_tx(*args, **kwargs)

                _ = orig_commit
                with patch('plumb.persistence.write_gate.time.sleep'), \
                     patch.object(svc._store._repo, 'transaction', side_effect=_commit_fail_lead_settle):
                    out_fail = svc._conductor.plan_round(tid)

                self.assertEqual(fail_commits['n'], 0)
                self.assertTrue(out_fail.waiting)
                self.assertEqual(svc._store.list_work_orders(tid), [])
                self.assertEqual(svc._store.list_events(tid, kinds=('product_material_index_updated',)), [])
                self.assertFalse(index_disk_path.exists())
                self.assertIsNone(read_product_material_index(svc._store, 'default'))

                # Advance past 2s backoff; fail once before commit, succeed on 2nd attempt
                clk.advance(2.5)
                fail_commits['n'] = 1
                with patch('plumb.persistence.write_gate.time.sleep'), \
                     patch.object(svc._store._repo, 'transaction', side_effect=_commit_fail_lead_settle):
                    out_ok = svc._conductor.plan_round(tid)

                self.assertFalse(out_ok.waiting)
                self.assertEqual(len(svc._store.list_events(tid, kinds=('product_material_index_updated',))), 1)
                self.assertTrue(index_disk_path.is_file())
                self.assertEqual(read_product_material_index(svc._store, 'default')['product_id'], 'default')

                # H4: write_validated_vulnerability_registry inside a bare store.transaction() rolls back cleanly without disk leak
                from plumb.kernel.validated_vulnerability_registry import (
                    REGISTRY_COLUMNS, registry_path, write_validated_vulnerability_registry,
                )

                vuln_csv_path = registry_path(svc._store.sessions_root, 'default')
                sample_row = {col: '' for col in REGISTRY_COLUMNS}
                sample_row.update({
                    'row_key': 'rk-1', 'registry_id': 'reg-1', 'row_state': 'active',
                    'product_id': 'default', 'source_expert_id': 'vuln_access_control',
                    'point_id': 'P-1', 'verdict': 'exists', 'source_task_id': tid,
                    'source_work_order_id': 'wo-1', 'source_session_id': 'sess-1', 'delivery_id': 'del-1',
                })
                with self.assertRaises(RepositoryBusy):
                    with svc._store.transaction() as tx:
                        write_validated_vulnerability_registry(
                            [sample_row], sessions_root=svc._store.sessions_root, product_id='default', store=tx,
                        )
                        raise RepositoryBusy('simulated commit rollback')
                self.assertFalse(vuln_csv_path.exists())

                with svc._store.transaction() as tx:
                    write_validated_vulnerability_registry(
                        [sample_row], sessions_root=svc._store.sessions_root, product_id='default', store=tx,
                    )
                self.assertTrue(vuln_csv_path.is_file())
            finally:
                _shutdown(svc)

    def test_p2_3_and_h6_h11_resolved_busy_isolation_and_honest_unknown_cleanup_copy(self):
        """P2-3 + H6 + H11: Resolved repository_busy never shadows planning_rejected (even if reason
        mentions 'database is locked'), never disables empty_model_output auto-retry, and synthetic
        unknown-cleanup reports never claim archive & cleanup are confirmed.
        """
        with tempfile.TemporaryDirectory() as tmp:
            clk = ManualClock(4000.0)
            script: list = []

            def _scripted(req, _sid):
                fn = script.pop(0)
                return fn(req)

            svc, ex, _ = _build_test_env(tmp, _scripted, clock=clk)
            try:
                cid = svc.new_conversation(title='p2-3 test')['conversation_id']
                tid = svc.start(scope='local', goal='audit target', read_roots=(tmp,), _initialize_materials=False)['task_id']
                with svc._store.transaction() as tx:
                    c_row, c_rev = tx._repo.load('conversations', cid)
                    tx._repo.save('conversations', cid, {**c_row, 'task_id': tid}, c_rev)

                # Step 1: First Lead round hits settlement write-busy -> records retry_state(error_kind='repository_busy')
                valid_plan = SessionResult(
                    task_id=tid,
                    output={
                        'progress_narrative': 'valid plan',
                        'next_work_orders': [{
                            'profile_id': 'extractor', 'goal': 'extract', 'priority': 1,
                            'acceptance': ['done'], 'targets': [tmp],
                        }],
                        'stop_recommendation': False,
                    },
                    usage=UsageRecord(input_tokens=100, output_tokens=30, complete=True),
                )
                script.append(lambda _req: valid_plan)
                orig_tx = svc._store.transaction
                with patch('plumb.persistence.write_gate.time.sleep'), \
                     patch.object(svc._store, 'transaction', side_effect=lambda *a, **kw: (_ for _ in ()).throw(RepositoryBusy('busy')) if kw.get('label') == 'conductor.lead_settle' else orig_tx(*a, **kw)):
                    svc._conductor.plan_round(tid)
                self.assertEqual(retry_state(svc._store, tid)['error_kind'], 'repository_busy')

                # Step 2 (H6): After backoff, Lead returns empty output once, then valid plan -> auto-retries on clean thread!
                clk.advance(2.5)
                script.append(lambda _req: SessionResult(task_id=tid, output=None, final_text='', usage=UsageRecord(input_tokens=20, output_tokens=0, complete=True)))
                script.append(lambda _req: valid_plan)
                out_recovered = svc._conductor.plan_round(tid)
                self.assertFalse(out_recovered.plan_rejected)
                self.assertTrue(retry_state(svc._store, tid)['resolved'])

                # Step 3 (P2-3A + H11): Task later blocks on planning_rejected mentioning target 'database is locked'
                with svc._store.transaction() as tx:
                    record_problem(
                        tx, svc._ids, tid, 'lead-999',
                        'Rejected proposal targeting worker where SQLite database is locked under load.',
                        clk.now(), kind='planning_rejected',
                    )
                    t = tx.load_task(tid)
                    tx.save_task(type(t)(t.record.with_status(statuses.BLOCKED), t.revision))

                cards = svc.pending_interaction_cards(cid)
                self.assertFalse(any(c.kind == 'task_recovery' for c in cards))
                rep = svc.report(tid)
                blockers = (rep.get('research_summary') or {}).get('current_blockers') or ()
                self.assertFalse(any(b.get('code') == 'repository_busy' for b in blockers))

                # Step 4 (P2-3B + BLOCKER-UX-1/3): Real write_gate RepositoryBusy reason translates cleanly in both zh & en
                synthetic_report = {
                    'task_id': tid,
                    'goal': None,
                    'status': 'blocked',
                    'stop_reason': 'Task paused.',
                    'planning': {
                        'state': 'blocked', 'failure_kind': 'repository_busy',
                        'reason': 'Repository write lock remained busy; no transaction was started.',
                        'active_expert_count': 0,
                    },
                    'settlement': {'cleanup': {'status': 'unknown', 'cleanup_confirmed': None}},
                    'research_summary': {},
                    'expert_deliveries': [],
                }
                set_lang('zh')
                zh_reply = conversation_reply(synthetic_report)
                self.assertNotIn('均已确认安全', zh_reply)
                self.assertIn('未知', zh_reply)
                self.assertIn('本地状态库写锁持续繁忙', zh_reply)
                zh_rep_txt = report_text(synthetic_report)
                self.assertIn('任务已暂停。', zh_rep_txt)
                set_lang('en')
                en_reply = conversation_reply(synthetic_report)
                self.assertNotIn('confirmed safe', en_reply)
                self.assertIn('unknown', en_reply)
                self.assertIsNone(_CJK_RE.search(en_reply), en_reply)
                en_rep_txt = report_text(svc.report(tid))
                self.assertIsNone(_CJK_RE.search(en_rep_txt), en_rep_txt)
            finally:
                _shutdown(svc)

    def test_p2_4_external_sqlite_connection_begin_busy_doctor_separates_begin_wait_from_db_hold(self):
        """P2-4: External SQLite connection holding write lock causes BEGIN failure at ~85ms;
        /doctor records max_begin_immediate_ms >= 70ms while DB transaction max_hold_ms stays 0.0ms.
        """
        with tempfile.TemporaryDirectory() as tmp:
            svc, _ex, _clk = _build_test_env(tmp, lambda req, _sid: SessionResult(req.task_id, output={}))
            ext_conn = sqlite3.connect(str(Path(tmp) / 'plumb.sqlite3'), timeout=0.0, isolation_level=None)
            try:
                # Reset diagnostic peaks from service startup migrations so we isolate the external lock contention
                gate = gate_diagnostics(svc._store._repo.path)
                _ = gate
                from plumb.persistence.write_gate import _gate_for

                g_obj = _gate_for(svc._store._repo.path)
                with g_obj.lock:
                    g_obj.max_hold_ms = 0.0
                    g_obj.last_hold_ms = 0.0
                    g_obj.max_gate_hold_ms = 0.0
                    g_obj.max_begin_immediate_ms = 0.0
                    g_obj.max_commit_ms = 0.0

                ext_conn.execute('BEGIN IMMEDIATE')
                with self.assertRaises(RepositoryBusy) as ctx:
                    with svc._store.transaction(timeout_s=0.085, label='contending_begin_writer'):
                        pass
                self.assertEqual(ctx.exception.diagnostics.get('failed_stage'), 'begin_immediate')
                self.assertFalse(ctx.exception.diagnostics.get('transaction_started'))
            finally:
                if ext_conn.in_transaction:
                    ext_conn.rollback()
                ext_conn.close()

            try:
                diag = gate_diagnostics(svc._store._repo.path)
                self.assertGreaterEqual(diag['max_begin_immediate_ms'], 70.0)
                self.assertEqual(diag['max_hold_ms'], 0.0)
                self.assertGreaterEqual(diag['max_gate_hold_ms'], 70.0)

                doc_payload = svc.doctor()
                doc_payload['sqlite'] = {
                    'version': '3.45.1', 'recommended': '3.51.3',
                    'advisory_code': 'sqlite_below_recommended', 'wal_reset_advisory': True,
                }
                set_lang('en')
                en_doc = format_doctor_notice(doc_payload)
                self.assertIn('db_hold 0.0ms', en_doc)
                self.assertIn('WAL-reset', en_doc)
                sqlite_line = next(line for line in en_doc.splitlines() if line.startswith('SQLite:'))
                self.assertLessEqual(len(sqlite_line), 80, sqlite_line)
                self.assertIsNone(_CJK_RE.search(en_doc), en_doc)
            finally:
                _shutdown(svc)

    def test_p2_5_and_h5_choices_for_single_pk_query_with_64_historical_choices_and_zero_write_tx_preassembly(self):
        """P2-5 + H5: With 64 historical planning choices, PK hit = 1 query, new session miss = 1 query
        (0 body fallback scans), supervision.planning_context opens 0 write transactions, and turn_for
        pushes session_id down to SQLite.
        """
        with tempfile.TemporaryDirectory() as tmp:
            svc, _ex, clk = _build_test_env(tmp, lambda req, _sid: SessionResult(req.task_id, output={}))
            try:
                tid = svc.start(scope='local', goal='choices scale', read_roots=(tmp,), _initialize_materials=False)['task_id']
                for idx in range(1, 65):
                    sid = f'lead-{idx}'
                    sess = Session(sid, '', tid, role='lead', status=statuses.SESSION_FINISHED, delivery_contract_version=6)
                    svc._store.create_session(sess)
                    with svc._store.transaction() as tx:
                        freeze_choices(tx, sess, evidence=svc._evidence)
                        freeze_turn(tx, svc._ids, sess, now=clk.now(), interval_s=30.0)

                hit_sess = svc._store.load_session('lead-64').record
                miss_sess = Session('lead-65', '', tid, role='lead', status=statuses.SESSION_RUNNING, delivery_contract_version=6)
                svc._store.create_session(miss_sess)

                orig_connect = svc._store._repo._connect
                executed_sqls: list[str] = []

                from contextlib import contextmanager

                @contextmanager
                def _counting_connect(*args, **kwargs):
                    with orig_connect(*args, **kwargs) as conn:
                        class _ConnProxy:
                            def __init__(self, inner):
                                self._inner = inner

                            def execute(self, sql, *a, **kw):
                                executed_sqls.append(sql)
                                return self._inner.execute(sql, *a, **kw)

                            def __getattr__(self, name):
                                return getattr(self._inner, name)

                        yield _ConnProxy(conn)

                with patch.object(svc._store._repo, '_connect', side_effect=_counting_connect):
                    executed_sqls.clear()
                    hit = choices_for(svc._store, hit_sess)
                    hit_queries = [s for s in executed_sqls if s.lstrip().upper().startswith('SELECT')]

                    executed_sqls.clear()
                    miss = choices_for(svc._store, miss_sess)
                    miss_queries = [s for s in executed_sqls if s.lstrip().upper().startswith('SELECT')]

                self.assertEqual(hit['session_id'], 'lead-64')
                self.assertIsNone(miss)
                self.assertEqual(len(hit_queries), 1)
                self.assertEqual(len(miss_queries), 1)

                # turn_for miss with 64 historical turns decodes 0 JSON bodies via session_id pushdown
                from plumb.persistence.repository_schema import build_causal_header_query

                eqp_sql, eqp_params = build_causal_header_query(
                    'events', has_created_seq=True, task_id=tid,
                    kinds_tuple=('research_lead_turn',), session_id='lead-65',
                )
                with svc._store._repo._connect(read_only=True) as conn:
                    eqp_plan = ' '.join(
                        str(r) for r in conn.execute('EXPLAIN QUERY PLAN ' + eqp_sql, eqp_params).fetchall()
                    )
                self.assertIn('records_coll_task_kind', eqp_plan)
                self.assertNotIn('SCAN records', eqp_plan)

                decode_calls = {'n': 0}
                orig_loads = json.loads
                with patch('plumb.persistence.repository.json.loads', side_effect=lambda *a, **kw: (decode_calls.__setitem__('n', decode_calls['n'] + 1) or orig_loads(*a, **kw))):
                    self.assertIsNone(turn_for(svc._store, tid, 'lead-65'))
                self.assertEqual(decode_calls['n'], 0)

                # _preassemble_lead_snapshot opens 0 write transactions (supervision.planning_context is lock-free)
                from plumb.workflow.conductor.lead_preparation import _preassemble_lead_snapshot

                report = svc._kernel.mount_report(tid)
                acquisitions_before = gate_diagnostics(svc._store._repo.path)['total_acquisitions']
                pre = _preassemble_lead_snapshot(svc._conductor, report, tid, 'lead-65', False, '', False)
                acquisitions_after = gate_diagnostics(svc._store._repo.path)['total_acquisitions']
                self.assertIsNotNone(pre)
                self.assertEqual(acquisitions_after, acquisitions_before)
            finally:
                _shutdown(svc)

    def test_p2_6_stream_subscription_recovers_frame_after_transient_oserror_on_session_finish(self):
        """P2-6: Transient OSError on .jsonl read when session transitions to finished retains sid in
        undrained_sids, recovers frame 2 on next poll, and thereafter performs 0 lstat calls.
        """
        with tempfile.TemporaryDirectory() as tmp:
            svc, _ex, _clk = _build_test_env(tmp, lambda req, _sid: SessionResult(req.task_id, output={}))
            try:
                cid = svc.new_conversation(title='p2-6 stream')['conversation_id']
                tid = svc.start(scope='local', goal='stream oserror', read_roots=(tmp,), _initialize_materials=False)['task_id']
                with svc._store.transaction() as tx:
                    c_row, c_rev = tx._repo.load('conversations', cid)
                    tx._repo.save('conversations', cid, {**c_row, 'task_id': tid}, c_rev)
                    tx.create_session(Session('sess-flaky', 'wo-1', tid, role='expert', status=statuses.SESSION_RUNNING))

                stream_path = svc._evidence.root / tid / 'streams' / 'sess-flaky.jsonl'
                append_jsonl_frame(svc._evidence.root, stream_path, {'seq': 1, 'session_id': 'sess-flaky', 'wall': 1.0, 'kind': 'assistant', 'text': 'frame-1'})

                sub_state = _StreamSubscriptionState()
                b1 = svc.poll_updates(cid, None, wake_reason='initial', _sub_state=sub_state)
                self.assertEqual([f['seq'] for f in b1.research_frames], [1])

                # Write frame 2 and settle session to FINISHED, then inject one transient OSError on os.open
                append_jsonl_frame(svc._evidence.root, stream_path, {'seq': 2, 'session_id': 'sess-flaky', 'wall': 2.0, 'kind': 'assistant', 'text': 'frame-2'})
                with svc._store.transaction() as tx:
                    s = tx.load_session('sess-flaky')
                    tx.save_session(type(s)(s.record.with_status(statuses.SESSION_FINISHED), s.revision))

                orig_open = os.open
                fail_once = {'on': True}

                def _flaky_open(path, flags, *args, **kwargs):
                    if fail_once['on'] and str(path).endswith('sess-flaky.jsonl'):
                        fail_once['on'] = False
                        raise OSError('simulated transient stream read failure')
                    return orig_open(path, flags, *args, **kwargs)

                with patch('plumb.persistence.session_runtime.os.open', side_effect=_flaky_open):
                    b2 = svc.poll_updates(cid, b1.cursor, wake_reason='repo_write', _sub_state=sub_state)
                self.assertEqual(b2.research_frames, ())
                self.assertIn('sess-flaky', sub_state.undrained_sids)

                # Next poll (no new DB write, no new stream frame): recovers frame 2!
                b3 = svc.poll_updates(cid, b2.cursor, wake_reason='fallback_check', _sub_state=sub_state)
                self.assertEqual([f['seq'] for f in b3.research_frames], [2])
                self.assertEqual(sub_state.undrained_sids, set())

                # Subsequent 3 polls perform 0 lstat calls on settled sess-flaky.jsonl
                lstat_hits: list[str] = []
                orig_lstat = Path.lstat
                with patch.object(Path, 'lstat', lambda p, *a, **kw: (lstat_hits.append(p.name) if p.name.endswith('.jsonl') else None) or orig_lstat(p, *a, **kw)):
                    cur = b3.cursor
                    for _ in range(3):
                        cur = svc.poll_updates(cid, cur, wake_reason='fallback_check', _sub_state=sub_state).cursor
                self.assertEqual(lstat_hits, [])
            finally:
                _shutdown(svc)

    def test_p2_7_and_p3_1_agent_history_version_guard_quota_expiry_wakeup_and_nine_message_sig(self):
        """P2-7 + P3-1 + H10:
        (1) Stale ensure_agent_history response never overwrites a newer paused/idle snapshot.
        (2) Non-default provider quota cooldown expiry wakes delta stream and invalidates ChatController card cache with 0 DB writes.
        (3) Dismissing message #1 in a 9-message conversation immediately invalidates terminal card cache.
        """
        with tempfile.TemporaryDirectory() as tmp:
            clk = ManualClock(5000.0)
            svc, _ex, _ = _build_test_env(tmp, lambda req, _sid: SessionResult(req.task_id, output={}), clock=clk)
            try:
                cid = svc.new_conversation(title='tui p2-7 & p3-1')['conversation_id']
                tid = svc.start(scope='local', goal='tui races', read_roots=(tmp,), _initialize_materials=False)['task_id']
                with svc._store.transaction() as tx:
                    c_row, c_rev = tx._repo.load('conversations', cid)
                    tx._repo.save('conversations', cid, {**c_row, 'task_id': tid}, c_rev)
                    tx.create_work_order(WorkOrder('wo-tui-1', tid, 'extract', ('done',), 'extractor', status=statuses.RUNNING, attempts=1))
                    tx.create_session(Session('sess-tui-1', 'wo-tui-1', tid, role='expert', status=statuses.SESSION_RUNNING, agent_id='agent-1'))
                    tx._repo.save('agents', 'agent-1', {
                        'agent_id': 'agent-1', 'task_id': tid, 'expert_id': 'extractor',
                        'role': 'expert', 'status': 'running', 'active_session_id': 'sess-tui-1',
                    }, 0)

                terminal = SimpleNamespace(
                    _service=lambda: svc, service=svc, settings=None,
                    args=SimpleNamespace(workspace=Path(tmp), product='default'),
                )
                ctrl = ChatController(terminal)
                ctrl._open(svc.open_conversation(cid), historical_resume=True)
                snap_running = ctrl._fetch_research_snapshot(svc, tid, include_history=False)
                with ctrl._io_lock:
                    ctrl._apply_research_snapshot_locked(snap_running)
                self.assertFalse(ctrl._agents_history_loaded)

                # 1. P2-7: Concurrent pause during unlocked agents(include_history=True)
                orig_agents = svc.agents
                intercepted = {'done': False}

                def _slow_stale_agents(task_id, *, include_history=True):
                    if intercepted['done']:
                        return orig_agents(task_id, include_history=include_history)
                    intercepted['done'] = True
                    stale_running = orig_agents(task_id, include_history=include_history)
                    # While stale_running is in flight, task settles to PAUSED and agent becomes idle
                    with svc._store.transaction() as tx:
                        s = tx.load_session('sess-tui-1')
                        tx.save_session(type(s)(s.record.with_status(statuses.SESSION_BLOCKED), s.revision))
                        w = tx.load_work_order('wo-tui-1')
                        tx.save_work_order(type(w)(w.record.with_status(statuses.PAUSED), w.revision))
                        ag, ag_rev = tx._repo.load('agents', 'agent-1')
                        tx._repo.save('agents', 'agent-1', {**ag, 'status': 'paused', 'active_session_id': None}, ag_rev)
                    svc.pause(task_id, source='provider_quota_exhausted')
                    with svc._store.transaction() as tx:
                        record_quota_exhaustion(
                            tx, 'openai', now=clk.now(), until=clk.now() + 60.0,
                            reason='daily quota reached', source_task_id=task_id, source_session_id='sess-tui-1',
                        )
                    ctrl.poll()
                    return stale_running

                with patch.object(svc, 'agents', side_effect=_slow_stale_agents):
                    applied = ctrl.ensure_agent_history(expected_task_id=tid)
                self.assertFalse(applied)
                self.assertNotEqual(ctrl.agents[0]['status'], 'running')

                # 2. P3-1(A) + H10 + BLOCKER-UX-2: Pre-synced cursor (card_expiry_at=None) seeds expiry on initial wake
                from plumb.cli.inspector_drawer import InspectorDrawerState
                from plumb.contracts.ui_stream import UpdateCursor

                ctrl._bump_cards_locked(svc)
                self.assertEqual(ctrl.pending_cards(), ())
                self.assertEqual(ctrl._cards_expiry_at, 5060.0)
                sub = _StreamSubscriptionState()
                presynced_cur = UpdateCursor(
                    repo_version=svc._store._repo.task_version(None),
                    conversation_id=cid,
                    task_id=tid,
                    card_expiry_at=None,
                )
                u0 = svc.poll_updates(cid, presynced_cur, wake_reason='initial', _sub_state=sub)
                self.assertEqual(u0.cursor.card_expiry_at, 5060.0)
                self.assertFalse(u0.cards_changed)

                # Advance ManualClock past 5060.0 with ZERO SQLite writes!
                clk.advance(61.0)
                self.assertTrue(ctrl.pending_cards_stale())
                u1 = svc.poll_updates(cid, u0.cursor, wake_reason='fallback_check', _sub_state=sub)
                self.assertTrue(u1.cards_changed)
                self.assertTrue(u1.has_changes)
                # Next fallback tick stays quiet (no redraw storm)
                u2 = svc.poll_updates(cid, u1.cursor, wake_reason='fallback_check', _sub_state=sub)
                self.assertFalse(u2.cards_changed)
                self.assertFalse(u2.has_changes)
                cards_after_expiry = ctrl.pending_cards()
                self.assertTrue(any(c.kind == 'task_recovery' and c.metadata.get('reason_code') == 'provider_quota_exhausted' for c in cards_after_expiry))

                # BLOCKER-TUI-1: When _last_task_version is None (e.g. after /pause) and _agents_history_loaded is False,
                # ensure_agent_history succeeds on the very first call instead of spinning False forever.
                snap_no_hist = ctrl._fetch_research_snapshot(svc, tid, include_history=False)
                with ctrl._io_lock:
                    ctrl._apply_research_snapshot_locked(snap_no_hist)
                    ctrl._last_task_version = None
                self.assertFalse(ctrl._agents_history_loaded)
                self.assertTrue(ctrl.ensure_agent_history(expected_task_id=tid))
                self.assertTrue(ctrl._agents_history_loaded)
                self.assertIsNone(InspectorDrawerState(ctrl).needs_background_load())

                set_lang('en')
                for card in ctrl.pending_cards(allow_io=False):
                    loc = localize_pending_card(card)
                    blob = ' '.join((loc.title, loc.summary, *loc.detail_lines))
                    self.assertIsNone(_CJK_RE.search(blob), blob)
                en_st = status_text(svc.status(tid))
                self.assertIsNone(_CJK_RE.search(en_st), en_st)
                set_lang('zh')

                # 3. P3-1(B): 9 messages in chat-only conversation; dismissing message #1 invalidates cached card
                cid9 = svc.new_conversation(title='9-msg sig')['conversation_id']
                msg_ids = []
                for idx in range(1, 10):
                    m = svc.post_message(cid9, f'question-{idx}')
                    msg_ids.append(m['message_id'])
                    with svc._store.transaction() as tx:
                        body, rev = tx._repo.load('conversation_messages', m['message_id'])
                        tx._repo.save('conversation_messages', m['message_id'], {
                            **body,
                            'reply_status': 'failed' if idx == 1 else 'answered',
                            'reply_error': 'timeout on first msg' if idx == 1 else '',
                        }, rev)
                ctrl._open(svc.open_conversation(cid9), historical_resume=True)
                ctrl._bump_cards_locked(svc)
                self.assertTrue(any(c.card_id == f'reply:{msg_ids[0]}' for c in ctrl.pending_cards(allow_io=False)))

                sub9 = _StreamSubscriptionState()
                c9_0 = svc.poll_updates(cid9, None, wake_reason='initial', _sub_state=sub9)
                svc.dismiss_message(cid9, msg_ids[0])
                c9_1 = svc.poll_updates(cid9, c9_0.cursor, wake_reason='repo_write', _sub_state=sub9)
                ctrl.apply_delta_batch(c9_1, coalesce_task_poll=True)
                self.assertFalse(any(c.card_id == f'reply:{msg_ids[0]}' for c in ctrl.pending_cards(allow_io=False)))
            finally:
                _shutdown(svc)

    def test_five_team_review_edge_cases_cleanup_reconcile_material_split_brain_and_busy_guards(self):
        """Regression coverage for 5-team Step 5 review findings:
        - BLOCKER-RD-1: Tracked lab_operations cleanup reconciliation unblocks takeover(), goal_review, and report_cleanup,
          while untracked remote_cleanup_unconfirmed stays fail-closed False.
        - BLOCKER-RD-2 + BLOCKER-ARCH-2: Uncleaned settlement_busy does not spam decisions or report false reclaimed;
          non-retryable settlement_busy reaped by LeaseManager stays BLOCKED; bare LeaseManager.reap() invalidates ready env on 4th busy pause.
        - BLOCKER-RD-3: Stale interrupted .pending_final.json does not short-circuit run_invocation; rolled-back supersede preserves file.
        - BLOCKER-ARCH-1: _read_consumer_index reads committed DB material index over stale disk file and isolates post-commit callback exceptions.
        - BLOCKER-WF-1 + BLOCKER-WF-2: Fatal ExecutorError surviving 4th-attempt _record_busy keeps execution_failed kind (no fake busy card);
          _consume_parallel_completed preserves sibling completions/errors when reconcile_inflight hits RepositoryBusy.
        """
        from plumb.contracts.environment import environment_for
        from plumb.kernel import LeaseManager
        from plumb.kernel.attempt_execution import SETTLEMENT_BUSY_DISPOSITION, reconcile_settlement_busy_sessions
        from plumb.kernel.goal_review import cleanup_confirmed as goal_cleanup_confirmed
        from plumb.kernel.parallel import Completion
        from plumb.kernel.product_material_index import _read_consumer_index, publish_product_material_index_document
        from plumb.persistence.environment_state import initialize as init_env, save as save_env
        from plumb.service.recovery import supersede_dormant_invocations
        from plumb.workflow.conductor.planning_status import blocked_problem
        from plumb.workflow.report_cleanup import recorded_cleanup

        with tempfile.TemporaryDirectory() as tmp:
            clk = ManualClock(6000.0)
            svc, _ex, _ = _build_test_env(tmp, lambda req, _sid: SessionResult(req.task_id, output={}), clock=clk)
            try:
                # 1. BLOCKER-RD-1: Tracked lab_operations reconciled after AppServer partial_result ExecutorError
                tid1 = svc.start(scope='local', goal='rd1 tracked lab', read_roots=(tmp,), _initialize_materials=False)['task_id']
                svc._store.create_work_order(WorkOrder('wo-rd1', tid1, 'probe', ('done',), 'extractor', status=statuses.RUNNING, attempts=1))
                svc._store.create_session(Session('sess-rd1', 'wo-rd1', tid1, role='expert', status=statuses.SESSION_RUNNING, lease_owner='w1', lease_expires_at=6300.0))
                svc._store._repo.save('lab_operations', 'lab-rd1', {
                    'operation_id': 'lab-rd1', 'task_id': tid1, 'session_id': 'sess-rd1',
                    'work_order_id': 'wo-rd1', 'status': 'running', 'cleanup_confirmed': False,
                }, 0)
                rt1 = SessionRuntime(svc._evidence, tid1, 'sess-rd1')
                rt1.append({'phase': 'finished', 'cleanup_confirmed': True})
                rt1.append({
                    'phase': 'result', 'cleanup_confirmed': False,
                    'usage': UsageRecord(input_tokens=10, output_tokens=2, complete=False).as_dict(),
                    'elapsed_s': 1.5, 'stop_reason': 'executor_error',
                })
                rt1.append({'phase': 'settlement_busy', 'cleanup_confirmed': False, 'reason': 'ssh drop during lab op'})
                # Before lab-rd1 is confirmed, goal_cleanup_confirmed is False
                self.assertFalse(goal_cleanup_confirmed(svc._store, tid1, svc._evidence))
                # Remote lab receipt reconciled -> takeover() settles sess-rd1 and records recovery receipt!
                op_row, op_rev = svc._store._repo.load('lab_operations', 'lab-rd1')
                svc._store._repo.save('lab_operations', 'lab-rd1', {**op_row, 'status': 'finished', 'cleanup_confirmed': True}, op_rev)
                rec_out = svc.takeover(tid1, resume=False)
                self.assertTrue(rec_out['recovered'])
                self.assertEqual(svc._store.load_session('sess-rd1').record.status, statuses.SESSION_BLOCKED)
                self.assertTrue(goal_cleanup_confirmed(svc._store, tid1, svc._evidence))
                self.assertEqual(recorded_cleanup(svc._store, svc._evidence, tid1)['status'], 'confirmed')

                # 2. BLOCKER-RD-2 + BLOCKER-ARCH-2: Uncleaned local-unconfirmed settlement_busy + non-retryable reap + 4th busy env invalidate
                tid2 = svc.start(scope='local', goal='rd2 arch2', read_roots=(tmp,), _initialize_materials=False)['task_id']
                env_st = init_env(svc._store, svc._ids, tid2)
                save_env(svc._store, svc._ids, {
                    **env_st, 'stage': 'readiness', 'status': 'ready', 'needs_reverify': False,
                    'verification': {'generation': env_st['generation'], 'status': 'succeeded', 'checks': {'ready': True}, 'evidence_ids': ['ev-r']},
                }, text='ready')
                svc._store.create_work_order(WorkOrder('wo-unclean', tid2, 'extract', ('done',), 'extractor', status=statuses.RUNNING, attempts=1))
                svc._store.create_session(Session('sess-unclean', 'wo-unclean', tid2, role='expert', status=statuses.SESSION_RUNNING, lease_owner='w1', lease_expires_at=6300.0))
                SessionRuntime(svc._evidence, tid2, 'sess-unclean').append({
                    'phase': 'settlement_busy', 'cleanup_confirmed': False, 'reason': 'local kill unconfirmed',
                })
                first_rec = reconcile_settlement_busy_sessions(svc._kernel, task_id=tid2)
                self.assertEqual(first_rec, ['sess-unclean'])
                self.assertEqual(svc._store.load_session('sess-unclean').record.status, statuses.SESSION_RUNNING)
                dec_count_1 = len(svc._store.list_decisions(tid2))
                # Second reconcile & bare LeaseManager.reap() do not spam decisions or report false reclaimed
                self.assertEqual(reconcile_settlement_busy_sessions(svc._kernel, task_id=tid2), [])
                bare_lease = LeaseManager(svc._store, clk, evidence=svc._evidence)
                self.assertEqual(bare_lease.reap(task_id=tid2), [])
                self.assertEqual(len(svc._store.list_decisions(tid2)), dec_count_1)

                # Non-retryable dynamic_prober settlement_busy settled via LeaseManager.reap() + KernelLoop.reconcile_inflight
                # keeps WO BLOCKED AND rolls VERIFYING ledger entry back to STATIC_CANDIDATE (BLOCKER-RD-4 / BLOCKER-WF-3)
                from plumb.kernel.vuln_ledger import STATE_STATIC_CANDIDATE, VULN_LEDGER, VulnLedgerReducer, vuln_record_id

                tid2b = svc.start(scope='local', goal='non-retryable reap', read_roots=(tmp,), _initialize_materials=False)['task_id']
                svc._store.create_work_order(WorkOrder('wo-fatal', tid2b, 'probe', ('done',), 'dynamic_prober', status=statuses.RUNNING, attempts=1))
                VulnLedgerReducer.mark_verifying(svc._store, tid2b, ['vuln_access_control:P-1'], work_order_id='wo-fatal')
                svc._store.create_session(Session('sess-fatal', 'wo-fatal', tid2b, role='expert', status=statuses.SESSION_RUNNING, lease_owner='w1', lease_expires_at=5900.0))
                rt_fatal = SessionRuntime(svc._evidence, tid2b, 'sess-fatal')
                rt_fatal.append({'phase': 'finished', 'cleanup_confirmed': True})
                rt_fatal.append({
                    'phase': 'settlement_busy', 'cleanup_confirmed': True,
                    'reason': 'fatal config', 'error_kind': 'executor_config_invalid',
                    'diagnostics': {'error_kind': 'executor_config_invalid'},
                })
                with patch('plumb.kernel.loop.reconcile_settlement_busy_sessions', return_value=[]):
                    svc._kernel.reconcile_inflight(tid2b)
                self.assertEqual(svc._store.load_work_order('wo-fatal').record.status, statuses.BLOCKED)
                ledger_row = svc._store._repo.load(VULN_LEDGER, vuln_record_id(tid2b, 'vuln_access_control', 'P-1'))[0]
                self.assertEqual(ledger_row['state'], STATE_STATIC_CANDIDATE)

                # BLOCKER-RD-5: Non-handshake registered receipt without finished never fabricates local_process_cleanup_confirmed=True
                rt_non_hs = SessionRuntime(svc._evidence, tid2b, 'sess-non-hs')
                rt_non_hs.append({'phase': 'registered', 'protocol': 'executor/v1'})
                rt_non_hs.append({'phase': 'settlement_busy', 'cleanup_confirmed': False, 'reason': 'busy'})
                self.assertFalse(rt_non_hs.lifecycle_receipt()['local_process_cleanup_confirmed'])

                # Bare LeaseManager(ids=None).reap() triggering 4th repository_busy_exhausted unconditionally invalidates ready env
                tid2c = svc.start(scope='local', goal='4th busy reap env', read_roots=(tmp,), _initialize_materials=False)['task_id']
                st2c = init_env(svc._store, svc._ids, tid2c)
                save_env(svc._store, svc._ids, {
                    **st2c, 'stage': 'readiness', 'status': 'ready', 'needs_reverify': False,
                    'verification': {'generation': st2c['generation'], 'status': 'succeeded', 'checks': {'ready': True}, 'evidence_ids': ['ev-r']},
                }, text='ready')
                svc._store.append_event('evt-hold-2c', {
                    'task_id': tid2c, 'kind': 'environment_change_held', 'hold_id': 'h-2c', 'work_order_id': 'wo-e', 'session_id': 's-e',
                })
                for idx in range(1, 5):
                    sid_b = f'lead-b-{idx}'
                    svc._store.create_session(Session(sid_b, '', tid2c, role='lead', status=statuses.SESSION_RUNNING, lease_owner='w1', lease_expires_at=5900.0))
                    rt_b = SessionRuntime(svc._evidence, tid2c, sid_b)
                    rt_b.append({'phase': 'finished', 'cleanup_confirmed': True})
                    rt_b.append({
                        'phase': 'settlement_busy', 'cleanup_confirmed': True,
                        'reason': 'Repository write lock remained busy.', 'error_kind': 'repository_busy',
                        'diagnostics': {'error_kind': 'repository_busy', 'phase': 'settlement'},
                    })
                    clk.advance(10.0)
                    LeaseManager(svc._store, clk, evidence=svc._evidence, ids=None).reap(task_id=tid2c)
                self.assertTrue(environment_for(svc._store, tid2c)['needs_reverify'])

                # 3. BLOCKER-RD-3: Stale interrupted .pending_final.json & rolled-back supersede_dormant_invocations
                tid3 = svc.start(scope='local', goal='rd3 scheduler', read_roots=(tmp,), _initialize_materials=False)['task_id']
                inv_stale = 'dispatch-9901'
                svc._store._repo.save('dispatch_requests', inv_stale, {
                    'invocation_id': inv_stale, 'task_id': tid3, 'product_id': 'default',
                    'mode': 'adaptive', 'options': {}, 'status': 'interrupted', 'simulation': True,
                }, 0)
                stale_path = svc._scheduler._pending_final_path(inv_stale)
                stale_path.parent.mkdir(parents=True, exist_ok=True)
                stale_path.write_text(json.dumps({'invocation_id': inv_stale, 'task_id': tid3, 'dispatch_state': 'completed'}), encoding='utf-8')
                self.assertEqual(svc._scheduler.reconcile_pending(task_id=tid3), [])
                self.assertFalse(stale_path.exists())

                inv_dorm = 'dispatch-9902'
                svc._store._repo.save('dispatch_requests', inv_dorm, {
                    'invocation_id': inv_dorm, 'task_id': tid3, 'product_id': 'default',
                    'mode': 'adaptive', 'options': {}, 'status': 'paused', 'simulation': True,
                }, 0)
                dorm_path = svc._scheduler._pending_final_path(inv_dorm)
                dorm_path.write_text(json.dumps({'invocation_id': inv_dorm, 'task_id': tid3}), encoding='utf-8')
                with self.assertRaises(RepositoryBusy):
                    with svc._store.transaction() as tx:
                        supersede_dormant_invocations(tx, tid3)
                        raise RepositoryBusy('rollback supersede')
                self.assertTrue(dorm_path.is_file())
                with svc._store.transaction() as tx:
                    supersede_dormant_invocations(tx, tid3)
                self.assertFalse(dorm_path.exists())

                # 4. BLOCKER-ARCH-1: _read_consumer_index prefers DB over stale disk & post-commit isolates callback errors
                ran_second = {'ok': False}
                with self.assertRaises(RuntimeError):
                    with svc._store.transaction() as tx:
                        tx._repo.register_post_commit('cb1', lambda: (_ for _ in ()).throw(RuntimeError('cb1 boom')))
                        tx._repo.register_post_commit('cb2', lambda: ran_second.__setitem__('ok', True))
                        tx._repo.save('events', 'evt-cb-iso', {'task_id': tid3, 'kind': 'test'}, 0)
                self.assertTrue(ran_second['ok'])
                self.assertIsNotNone(svc._store._repo.load('events', 'evt-cb-iso'))

                with svc._store.transaction() as tx:
                    publish_product_material_index_document(
                        {'version': 1, 'product_id': 'default', 'entries': []},
                        sessions_root=svc._store.sessions_root, product_id='default', store=tx,
                    )
                disk_idx = svc._store.sessions_root / 'default' / 'materials' / 'index.json'
                disk_idx.write_text('{"corrupt_stale_disk": true', encoding='utf-8')
                wo_cons = WorkOrder('wo-cons', tid3, 'consume', ('done',), 'vuln_access_control')
                doc_read, _raw = _read_consumer_index(wo_cons, svc._store)
                self.assertEqual(doc_read['product_id'], 'default')
                self.assertEqual(json.loads(disk_idx.read_text(encoding='utf-8'))['product_id'], 'default')

                # 5. BLOCKER-WF-1 + BLOCKER-WF-2: Fatal ExecutorError + 3 busy retries keeps execution_failed; sibling completion preserved
                cid_wf = svc.new_conversation(title='wf1')['conversation_id']
                tid_wf = svc.start(scope='local', goal='wf1 fatal', read_roots=(tmp,), _initialize_materials=False)['task_id']
                with svc._store.transaction() as tx:
                    cr, crev = tx._repo.load('conversations', cid_wf)
                    tx._repo.save('conversations', cid_wf, {**cr, 'task_id': tid_wf}, crev)

                def _fatal_cap_exec(_req):
                    raise ExecutorError(
                        'fatal capability unsupported',
                        cleanup_confirmed=True,
                        diagnostics={'error_kind': 'executor_capability_unsupported'},
                    )

                svc._conductor._executor = SimpleNamespace(run=_fatal_cap_exec, supports_host_tools=False, runtime_protocol='executor/v1')
                orig_tx = svc._store.transaction
                busy_3 = {'n': 3}

                def _busy_3_err(*args, **kwargs):
                    if kwargs.get('label') == 'kernel.record_executor_error' and busy_3['n'] > 0:
                        busy_3['n'] -= 1
                        raise RepositoryBusy('Repository write lock remained busy; no transaction was started.')
                    return orig_tx(*args, **kwargs)

                with patch('plumb.persistence.write_gate.time.sleep'), \
                     patch.object(svc._store, 'transaction', side_effect=_busy_3_err):
                    wf_out = svc._conductor.plan_round(tid_wf)
                self.assertEqual(wf_out.reason, 'fatal capability unsupported')
                prob = blocked_problem(svc._store, tid_wf)
                self.assertIsNotNone(prob)
                self.assertNotEqual(prob.get('failure_kind'), 'repository_busy')
                self.assertFalse(any(c.kind == 'task_recovery' for c in svc.pending_interaction_cards(cid_wf)))

                # BLOCKER-WF-2: Sibling completion & error survive RepositoryBusy inside _consume_parallel_completed
                svc._kernel._parallel._completed[tid_wf].append(
                    Completion('wo-sib-1', disposition='accepted', session_id='sess-sib-1')
                )
                svc._kernel._parallel._completed[tid_wf].append(
                    Completion('wo-sib-2', disposition=SETTLEMENT_BUSY_DISPOSITION, session_id='sess-sib-2')
                )
                with patch.object(svc._kernel, 'reconcile_inflight', side_effect=RepositoryBusy('still busy')):
                    settled_batch = svc._kernel._consume_parallel_completed(tid_wf)
                self.assertEqual([c.work_order_id for c in settled_batch], ['wo-sib-1'])
            finally:
                _shutdown(svc)


if __name__ == '__main__':
    unittest.main()

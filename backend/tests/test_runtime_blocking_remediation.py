"""Cross-component regression suite for runtime write-lock contention, settlement retries,
protective auto-pause, incremental stream cursors, restrained recovery cards, and /doctor.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import re
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from plumb.cli.chat_commands import COMMANDS, parse_operator_input, resolve_slash_command
from plumb.cli.constrained_display import constrained_lines
from plumb.cli.doctor_display import format_doctor_notice
from plumb.cli.i18n import current_lang, set_lang
from plumb.cli.inspector_drawer import InspectorDrawerState
from plumb.cli.research_members import member_category, member_phase
from plumb.cli.terminal_chat import ChatController
from plumb.cli.terminal_render import Transcript, conversation_reply, report_text, status_text
from plumb.cli.ui_core import ChatUICore
from plumb.cli.view_model import SwarmSlotScheduler, build_research_view_model, render_hud_expanded_lines
from plumb.contracts import SessionResult, UsageRecord
from plumb.contracts.card_copy import localize_pending_card
from plumb.contracts.environment import environment_for
from plumb.executor.base import Executor, ExecutorError
from plumb.executor.host_calls import answer_tool
from plumb.kernel import IdSequencer, KernelStore, LeaseManager, ManualClock, statuses
from plumb.kernel.artifact_staging import stage_artifact
from plumb.kernel.attempt_execution import execute_claimed
from plumb.kernel.impact_basis import completed_work_basis_sentinel, contract_matches_frozen, work_basis
from plumb.kernel.pause import pause_details
from plumb.kernel.records import Session, Task, WorkOrder
from plumb.kernel.runtime_failures import execution_failures, record_failure, retry_state, settle_failed_session
from plumb.kernel.runtime_recovery import recover_startup_failures
from plumb.metering import MeteringStore
from plumb.persistence.environment_state import initialize as init_env_state, save as save_env_state
from plumb.persistence.evidence_store import EvidenceStore
from plumb.persistence.repository import Repository
from plumb.persistence.session_runtime import SessionRuntime, append_jsonl_frame
from plumb.persistence.write_gate import RepositoryBusy, gate_diagnostics
from plumb.service.facade import build_service
from plumb.service.tool_runtime import HostTools
from plumb.service.ui_stream import _StreamSubscriptionState
from plumb.workflow.conductor.impact import freeze_turn, turn_for
from plumb.workflow.conductor.planning_protocol import choices_for, freeze_choices

_CJK_RE = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]')


class _ScriptedExecutor(Executor):
    runtime_protocol = 'executor/v1'
    supports_host_tools = False

    def __init__(self, handler):
        self._handler = handler
        self.calls: list[str] = []

    def run(self, request) -> SessionResult:
        sid = Path(request.session_dir).name if getattr(request, 'session_dir', None) else 'sess-unknown'
        self.calls.append(sid)
        return self._handler(request)


def _open_test_service(tmp: str, handler=None, *, clock: ManualClock | None = None):
    clk = clock or ManualClock(1000.0)
    ex = _ScriptedExecutor(handler or (lambda req: SessionResult(task_id=req.task_id, output={})))
    svc = build_service(
        db_path=Path(tmp) / 'plumb.sqlite3', evidence_root=Path(tmp) / 'evidence',
        executor=ex, product_id='default', clock=clk,
    )
    return svc, ex, clk


def _seed_ready_env(store, ids, task_id: str) -> dict:
    state = init_env_state(store, ids, task_id)
    ready = {
        **state, 'stage': 'readiness', 'status': 'ready', 'needs_reverify': False,
        'verification': {'generation': state['generation'], 'status': 'succeeded',
                         'checks': {'ready': True}, 'evidence_ids': ['ev-ready']},
    }
    return save_env_state(store, ids, ready, text='ready verified')


def _close_test_service(svc) -> None:
    try:
        svc.shutdown_worker()
    finally:
        svc._store._repo.close()


class StorageDualBudgetAndLargeDbScaleTests(unittest.TestCase):
    def test_dual_budget_commit_does_not_suicide_when_tx_body_exceeds_admission_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'plumb.sqlite3'
            repo = Repository(db_path)
            try:
                with patch('plumb.persistence.write_gate.SLOW_TX_THRESHOLD_MS', 10.0):
                    with repo.transaction(timeout_s=0.04, label='heavy_settle_tx') as tx:
                        time.sleep(0.07)
                        tx.save('events', 'evt-1', {'task_id': 'task-1', 'kind': 'demo'}, 0)
                self.assertIsNotNone(repo.load('events', 'evt-1'))
                diag = gate_diagnostics(db_path)
                self.assertTrue(any(row['label'] == 'heavy_settle_tx' for row in diag['recent_slow_txs']))
            finally:
                repo.close()

    def test_four_stage_busy_diagnostics_identify_active_holder_and_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Repository(Path(tmp) / 'plumb.sqlite3')
            entered, release = threading.Event(), threading.Event()

            def _holder():
                with repo.transaction(timeout_s=5.0, label='lead_settle_holder') as tx:
                    tx.save('events', 'evt-hold', {'task_id': 'task-1', 'kind': 'hold'}, 0)
                    entered.set()
                    release.wait(timeout=5.0)

            worker = threading.Thread(target=_holder, daemon=True)
            worker.start()
            try:
                self.assertTrue(entered.wait(timeout=2.0))
                with self.assertRaises(RepositoryBusy) as ctx:
                    with repo.transaction(timeout_s=0.06, label='contending_writer'):
                        pass
                diag = ctx.exception.diagnostics
                self.assertEqual((diag.get('failed_stage'), diag.get('transaction_started')), ('inproc_gate', False))
                self.assertEqual(diag.get('caller_label'), 'contending_writer')
                self.assertEqual((diag.get('active_holder') or {}).get('label'), 'lead_settle_holder')
            finally:
                release.set()
                worker.join(timeout=2.0)
                repo.close()

    def test_find_latest_event_two_phase_lookup_and_completed_basis_sentinel(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Repository(Path(tmp) / 'plumb.sqlite3')
            store = KernelStore(repo)
            try:
                store.create_task(Task('task-1', 'default', 'audit app', 'scope', 'simulation_only'))
                for idx in range(1, 65):
                    store.append_event(f'evt-{idx}', {
                        'task_id': 'task-1', 'kind': 'research_lead_turn', 'session_id': f'lead-{idx}', 'blob': 'x' * 512,
                    })
                with repo._connect(read_only=True) as conn:
                    sql = ("SELECT id, created_seq FROM records WHERE collection = 'events' "
                           "AND json_extract(body, '$.task_id') = ? AND json_extract(body, '$.kind') IN (?) "
                           "ORDER BY created_seq DESC LIMIT 8")
                    plan = ' '.join(str(r) for r in conn.execute('EXPLAIN QUERY PLAN ' + sql, ('task-1', 'research_lead_turn')).fetchall())
                self.assertNotIn('SCAN records', plan)
                decode_calls, orig_loads = 0, json.loads

                def _counting_loads(raw, *args, **kwargs):
                    nonlocal decode_calls
                    decode_calls += 1
                    return orig_loads(raw, *args, **kwargs)

                with patch('plumb.persistence.repository.json.loads', side_effect=_counting_loads):
                    latest = store.find_latest_event('task-1', kinds=('research_lead_turn',))
                self.assertEqual((latest['session_id'], decode_calls), ('lead-64', 1))
            finally:
                repo.close()

    def test_completed_work_basis_sentinel_and_choices_pk_lookup(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc, _ex, clk = _open_test_service(tmp)
            try:
                tid = svc.start(scope='local', goal='audit', read_roots=(tmp,), _initialize_materials=False)['task_id']
                wo_t = WorkOrder('wo-done-2', tid, 'map routes', ('routes mapped',), 'surface_mapper', status=statuses.COMPLETED)
                svc._store.create_work_order(wo_t)
                lead_sess = Session('lead-65', '', tid, role='lead', status=statuses.SESSION_RUNNING,
                                    lease_owner='w-1', delivery_contract_version=6)
                svc._store.create_session(lead_sess)
                freeze_turn(svc._store, svc._ids, lead_sess, now=clk.now(), interval_s=30.0)
                sentinel = turn_for(svc._store, tid, 'lead-65')['candidates']['wo-done-2']
                self.assertEqual(sentinel, completed_work_basis_sentinel(work_basis(wo_t)))
                self.assertTrue(contract_matches_frozen(svc._store, tid, 'wo-done-2', work_basis(wo_t), sentinel))
                self.assertFalse(contract_matches_frozen(svc._store, tid, 'wo-done-2', {**work_basis(wo_t), 'goal': 'x'}, sentinel))
                with svc._store.transaction() as tx:
                    freeze_choices(tx, lead_sess, evidence=svc._evidence)
                with patch.object(svc._store._repo, 'list_collection', side_effect=AssertionError('must not scan events')):
                    loaded = choices_for(svc._store, lead_sess)
                self.assertEqual(loaded['session_id'], 'lead-65')
            finally:
                _close_test_service(svc)


class SettlementRetryUsagePreservationAndAutoPauseTests(unittest.TestCase):
    def _lead_plan_result(self, task_id: str, target_root: str = '') -> SessionResult:
        payload = {
            'progress_narrative': 'planned next step',
            'next_work_orders': [{
                'profile_id': 'extractor', 'goal': 'extract bundle', 'priority': 1,
                'acceptance': ['extracted tree produced'],
                **({'targets': [target_root]} if target_root else {}),
            }],
            'stop_recommendation': False,
        }
        return SessionResult(
            task_id=task_id, output=payload, thread_id='thread-lead-1', turn_id='turn-lead-1',
            usage=UsageRecord(input_tokens=12400, output_tokens=1850, cached_input_tokens=4000, complete=True),
        )

    def test_lead_settle_in_session_retry_recovers_with_zero_extra_model_turns(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc, ex, _clk = _open_test_service(tmp, lambda req: self._lead_plan_result(req.task_id, tmp))
            try:
                tid = svc.start(scope='local', goal='audit target', read_roots=(tmp,), _initialize_materials=False)['task_id']
                orig_tx, flaky = svc._store.transaction, {'failed_once': False}

                def _flaky_tx(*args, **kwargs):
                    if kwargs.get('label') == 'conductor.lead_settle' and not flaky['failed_once']:
                        flaky['failed_once'] = True
                        raise RepositoryBusy('busy', diagnostics={'failed_stage': 'inproc_gate', 'transaction_started': False})
                    return orig_tx(*args, **kwargs)

                with patch('plumb.persistence.write_gate.time.sleep'), patch.object(svc._store, 'transaction', side_effect=_flaky_tx):
                    svc._conductor.plan_round(tid)
                self.assertTrue(flaky['failed_once'])
                lead_sids = [sid for sid in ex.calls if svc._store.load_session(sid).record.role == 'lead']
                self.assertEqual(len(lead_sids), 1)
                self.assertTrue(MeteringStore(svc._store._repo).by_session(tid)[lead_sids[0]].complete)
                self.assertTrue(any(w.record.expert_id == 'extractor' for w in svc._store.list_work_orders(tid)))
            finally:
                _close_test_service(svc)

    def test_lead_settle_exhausted_preserves_usage_retries_backoff_and_auto_pauses(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc, ex, clk = _open_test_service(tmp, lambda req: self._lead_plan_result(req.task_id))
            try:
                tid = svc.start(scope='local', goal='audit target', read_roots=(tmp,), _initialize_materials=False)['task_id']
                _seed_ready_env(svc._store, svc._ids, tid)
                svc._store.append_event('evt-hold-1', {
                    'task_id': tid, 'kind': 'environment_change_held', 'hold_id': 'hold-1', 'work_order_id': 'wo-e', 'session_id': 's-e',
                })
                orig_tx = svc._store.transaction

                def _always_busy(*args, **kwargs):
                    if kwargs.get('label') == 'conductor.lead_settle':
                        raise RepositoryBusy('busy', diagnostics={'failed_stage': 'inproc_gate', 'transaction_started': False})
                    return orig_tx(*args, **kwargs)

                with patch('plumb.persistence.write_gate.time.sleep'), patch.object(svc._store, 'transaction', side_effect=_always_busy):
                    out1 = svc._conductor.plan_round(tid)
                    self.assertTrue(out1.waiting)
                    r1 = retry_state(svc._store, tid)
                    self.assertEqual((r1['error_kind'], r1['phase'], r1['repository_busy_failures']), ('repository_busy', 'settlement', 1))
                    self.assertAlmostEqual(r1['retry_at'] - clk.now(), 2.0, places=2)
                    self.assertTrue(MeteringStore(svc._store._repo).by_session(tid)[ex.calls[0]].complete)
                    for step_s, expected_cnt in ((2.5, 2), (4.5, 3)):
                        clk.advance(step_s)
                        svc._conductor.plan_round(tid)
                        self.assertEqual(retry_state(svc._store, tid)['repository_busy_failures'], expected_cnt)
                    clk.advance(8.5)
                    svc._conductor.plan_round(tid)

                self.assertEqual(svc._store.load_task(tid).record.status, statuses.PAUSED)
                self.assertEqual(pause_details(svc._store, svc._store.load_task(tid).record)['source'], 'repository_busy_exhausted')
                self.assertTrue(environment_for(svc._store, tid)['needs_reverify'])
                self.assertFalse(any(w.record.research_stage == 'host:limited_report' for w in svc._store.list_work_orders(tid)))
                set_lang('en')
                try:
                    en_status = status_text(svc.status(tid))
                    self.assertIsNone(_CJK_RE.search(en_status), en_status)
                    self.assertNotIn('verify execution and cleanup state', en_status)
                finally:
                    set_lang('zh')
            finally:
                _close_test_service(svc)

    def test_secondary_repository_busy_writes_settlement_busy_and_preserves_fail_closed_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc, _ex, _clk = _open_test_service(tmp, lambda req: self._lead_plan_result(req.task_id))
            try:
                tid = svc.start(scope='local', goal='audit target', read_roots=(tmp,), _initialize_materials=False)['task_id']
                orig_tx = svc._store.transaction

                def _double_busy(*args, **kwargs):
                    if kwargs.get('label') == 'conductor.lead_settle':
                        raise RepositoryBusy('settle busy')
                    return orig_tx(*args, **kwargs)

                with patch('plumb.persistence.write_gate.time.sleep'), \
                     patch.object(svc._store, 'transaction', side_effect=_double_busy), \
                     patch.object(svc._kernel, '_record_executor_error', side_effect=RepositoryBusy('error tx busy')):
                    out = svc._conductor.plan_round(tid)
                self.assertTrue(out.waiting)
                self.assertFalse(out.interrupted)
                receipt = SessionRuntime(svc._evidence, tid, out.lead_session_id).read('settlement_busy')
                self.assertIsNotNone(receipt)
                self.assertEqual(receipt.get('error_kind'), 'repository_busy')

                from plumb.service.task_health import _is_protective_clean_failure

                for prior_clean, prior_kind in ((False, 'native_goal_cleanup'), (None, 'repository_busy')):
                    wid, sid = f'wo-fc-{prior_clean}', f'sess-fc-{prior_clean}'
                    svc._store.create_work_order(WorkOrder(wid, tid, 'probe', ('done',), 'dynamic_prober', status=statuses.RUNNING, attempts=1))
                    svc._store.create_session(Session(sid, wid, tid, role='expert', status=statuses.SESSION_RUNNING))
                    SessionRuntime(svc._evidence, tid, sid).append({'phase': 'finished', 'cleanup_confirmed': True})
                    orig_rec_err, calls = svc._kernel._record_executor_error, {'n': 0}

                    def _flaky_rec_err(*a, **kw):
                        calls['n'] += 1
                        if calls['n'] <= 4:
                            raise RepositoryBusy('first error write busy')
                        return orig_rec_err(*a, **kw)

                    unclean_err = ExecutorError('post-invoke commit busy', cleanup_confirmed=prior_clean, diagnostics={'error_kind': prior_kind})
                    with patch('plumb.persistence.write_gate.time.sleep'), \
                         patch.object(svc._kernel, '_execute_locked', side_effect=unclean_err), \
                         patch.object(svc._kernel, '_record_executor_error', side_effect=_flaky_rec_err):
                        execute_claimed(svc._kernel, svc._store.load_work_order(wid), None, tid, svc._store.load_session(sid), None)
                    last_fail = next(f for f in execution_failures(svc._store, tid) if f['session_id'] == sid)
                    self.assertIs(last_fail['cleanup_confirmed'], prior_clean)
                    self.assertEqual(last_fail['error_kind'], prior_kind)
                    self.assertFalse(_is_protective_clean_failure(last_fail))
            finally:
                _close_test_service(svc)

    def test_lease_reap_recovers_archived_result_usage_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Repository(Path(tmp) / 'plumb.sqlite3')
            evidence, store = EvidenceStore(Path(tmp) / 'evidence'), KernelStore(repo)
            try:
                store.create_task(Task('task-1', 'default', 'goal', 'scope', 'simulation_only'))
                store.create_work_order(WorkOrder('wo-1', 'task-1', 'extract', ('done',), 'extractor', status=statuses.RUNNING, attempts=1))
                store.create_session(Session('sess-1', 'wo-1', 'task-1', role='expert',
                                             status=statuses.SESSION_RUNNING, lease_owner='w-a', lease_expires_at=50.0))
                rt = SessionRuntime(evidence, 'task-1', 'sess-1')
                rt.append({'phase': 'finished', 'cleanup_confirmed': True})
                rt.append({'phase': 'result', 'cleanup_confirmed': True, 'elapsed_s': 47.5,
                           'usage': {'input_tokens': 3200, 'output_tokens': 640, 'cached_input_tokens': 800,
                                     'model': 'gpt-test', 'provider': 'openai', 'duration_seconds': 47.5, 'complete': True}})
                self.assertEqual(len(LeaseManager(store, ManualClock(100.0), ttl_s=30.0, evidence=evidence).reap('task-1')), 1)
                usage_rec = MeteringStore(repo).by_session('task-1')['sess-1']
                self.assertEqual((usage_rec.complete, usage_rec.input_tokens), (True, 3200))
            finally:
                repo.close()


class DynamicToolProtectionAndRecoveryClosureTests(unittest.TestCase):
    def test_pure_db_dynamic_tools_return_structured_retryable_busy_and_refund_quota(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc, _ex, _clk = _open_test_service(tmp)
            try:
                tid = svc.start(scope='local', goal='audit', read_roots=(tmp,), _initialize_materials=False)['task_id']
                svc._store.create_work_order(WorkOrder('wo-1', tid, 'extract', ('done',), 'extractor', status=statuses.RUNNING, attempts=1))
                svc._store.create_session(Session('sess-1', 'wo-1', tid, role='expert', status=statuses.SESSION_RUNNING))
                stored_sess = svc._store.load_session('sess-1')

                def _real_tool(name, args, call_id):
                    if name == 'plumb_artifact_submit':
                        return stage_artifact(svc._store, svc._evidence, svc._ids, stored_sess.record, args, call_id)
                    raise RepositoryBusy('plan_impact busy')

                req = SimpleNamespace(task_id=tid, session_id='sess-1', work_order_id='wo-1', role='expert',
                                      tool_profile='expert', dynamic_tools=[], max_tool_calls=1, finalization_only=False,
                                      tool_result_projection=None, publish_runtime=None, call_tool=_real_tool)
                sent: list[dict] = []
                rt = SimpleNamespace(
                    request=req, transport=SimpleNamespace(write=sent.append), tool_calls_count=0, _cancelled=lambda: False,
                    state=SimpleNamespace(thread_id='th-1', turn_id='tu-1', completed=None, turns={},
                                          publisher=SimpleNamespace(emit=lambda *_a, **_kw: None)),
                )
                with patch('plumb.persistence.write_gate.time.sleep'), patch.object(svc._store, 'transaction', side_effect=RepositoryBusy('busy')):
                    answer_tool(rt, {'id': 'c-art', 'params': {'tool': 'plumb_artifact_submit', 'threadId': 'th-1', 'turnId': 'tu-1',
                                                               'callId': 'c-art', 'arguments': {'relative_path': 'n.txt', 'media_type': 'text/plain', 'content': 'ok'}}})
                    answer_tool(rt, {'id': 'c-imp', 'params': {'tool': 'plumb_plan_impact', 'threadId': 'th-1', 'turnId': 'tu-1', 'callId': 'c-imp', 'arguments': {}}})
                self.assertEqual((len(sent), rt.tool_calls_count, rt._busy_quota_refunds), (2, 0, 2))
                self.assertIn('"code": "repository_busy"', sent[0]['result']['contentItems'][0]['text'])
            finally:
                _close_test_service(svc)

    def test_post_invoke_remote_lab_tool_stays_fail_closed_on_repository_busy(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = KernelStore(Repository(Path(tmp) / 'plumb.sqlite3'))
            try:
                host = object.__new__(HostTools)
                host.store = store
                host._record_persistence_failure = lambda *_a, **_kw: None

                @contextmanager
                def _busy_tx(*_args, **_kwargs):
                    raise RepositoryBusy('commit busy')
                    yield

                store.transaction = _busy_tx
                with patch('plumb.service.tool_runtime.time.sleep'):
                    for comp_res, expected_clean in ((None, None), ({'cleanup_confirmed': False}, False)):
                        with self.assertRaises(ExecutorError) as ctx:
                            host._retry_persistence(
                                lambda _store: None, phase='host_tool_completion',
                                execution_started=True, completion_observed=True, completion_result=comp_res,
                            )
                        self.assertIs(ctx.exception.cleanup_confirmed, expected_clean)
                        self.assertIsNot(ctx.exception.cleanup_confirmed, True)
                        self.assertEqual(ctx.exception.diagnostics.get('error_kind'), 'repository_busy')
            finally:
                store._repo.close()

    def test_dialogue_pre_spawn_claim_runtime_busy_keeps_cleanup_confirmed_and_allows_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc, _ex, _clk = _open_test_service(tmp)
            try:
                conv = svc.new_conversation(title='dialogue busy test')
                cid = conv['conversation_id']
                msg = svc.post_message(cid, 'hello leader')
                with patch('plumb.persistence.write_gate.time.sleep'), \
                     patch('plumb.service.dialogue_runtime.claim_runtime', side_effect=RepositoryBusy('claim busy')):
                    res = svc.respond_conversation(cid)
                self.assertEqual(res['status'], 'failed')
                self.assertIs(res['cleanup_confirmed'], True)
                retried = svc.retry_message(cid, msg['message_id'])
                self.assertEqual(retried['reply_status'], 'queued')
            finally:
                _close_test_service(svc)

    def test_exit_review_auto_verify_and_requeue_paused_recover_repository_busy_in_place(self):
        from plumb.service.task_controls import _requeue_paused

        with tempfile.TemporaryDirectory() as tmp:
            clk, ids = ManualClock(500.0), IdSequencer()
            repo = Repository(Path(tmp) / 'plumb.sqlite3')
            evidence, store = EvidenceStore(Path(tmp) / 'evidence'), KernelStore(repo)
            try:
                store.create_task(Task('task-1', 'default', 'audit', 'scope', 'simulation_only', status=statuses.BLOCKED))
                for item in (
                    WorkOrder('wo-1', 'task-1', 'write poc', ('poc works',), 'poc_author', status=statuses.WAITING, waiting_for='exit_gate_review', attempts=1),
                    WorkOrder('wo-rev-1', 'task-1', 'verify poc', ('blind replay',), 'review_attack_validator', status=statuses.BLOCKED, exit_review_for='wo-1', exit_review_attempt=1, attempts=1),
                    WorkOrder('wo-1:auto_verify', 'task-1', 'auto verify', ('probed',), 'dynamic_prober', status=statuses.BLOCKED, attempts=1),
                    WorkOrder('wo-retry', 'task-1', 'extract', ('done',), 'extractor', status=statuses.PAUSED, waiting_for='storage_retry', wait_reason='local db busy', attempts=1),
                ):
                    store.create_work_order(item)
                for idx, wid in enumerate(('wo-rev-1', 'wo-1:auto_verify'), start=1):
                    sid = f'sess-b-{idx}'
                    store.create_session(Session(sid, wid, 'task-1', role='expert', status=statuses.SESSION_RUNNING))
                    stored_sess = store.load_session(sid)
                    err = ExecutorError('Repository write lock remained busy.', cleanup_confirmed=True,
                                        diagnostics={'error_kind': 'repository_busy', 'phase': 'settlement'})
                    with store.transaction() as tx:
                        settle_failed_session(tx, stored_sess, err, record_failure(tx, stored_sess.record, err, clk.now()), ids=ids, now=clk.now())
                with store.transaction() as tx:
                    recover_startup_failures(tx, evidence, 'task-1', clk.now(), explicit_resume=True, ids=ids)
                    _requeue_paused(tx, 'task-1')
                self.assertEqual(store.load_work_order('wo-rev-1').record.status, statuses.PENDING)
                self.assertEqual(store.load_work_order('wo-1:auto_verify').record.status, statuses.PENDING)
                self.assertEqual((store.load_work_order('wo-retry').record.status, store.load_work_order('wo-retry').record.waiting_for), (statuses.PENDING, 'storage_retry'))
            finally:
                repo.close()


class TuiStreamCursorRecoveryCardDoctorAndZeroCjkTests(unittest.TestCase):
    def tearDown(self):
        set_lang('zh')

    def test_incremental_stream_subscription_skips_settled_jsonl_stats(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc, _ex, _clk = _open_test_service(tmp)
            try:
                conv = svc.new_conversation(title='stream test')
                tid = svc.start(scope='local', goal='audit stream', read_roots=(tmp,), _initialize_materials=False)['task_id']
                with svc._store.transaction() as tx:
                    c_row, c_rev = tx._repo.load('conversations', conv['conversation_id'])
                    tx._repo.save('conversations', conv['conversation_id'], {**c_row, 'task_id': tid}, c_rev)
                streams_dir = svc._evidence.root / tid / 'streams'
                for idx in range(12):
                    sid = f'sess-settled-{idx}'
                    svc._store.create_session(Session(sid, 'wo-1', tid, role='expert', status=statuses.SESSION_FINISHED))
                    append_jsonl_frame(svc._evidence.root, streams_dir / f'{sid}.jsonl', {'seq': 1, 'session_id': sid, 'wall': 1.0, 'kind': 'assistant', 'text': 'done'})
                live_sid, live_path = 'sess-live-1', streams_dir / 'sess-live-1.jsonl'
                svc._store.create_session(Session(live_sid, 'wo-1', tid, role='expert', status=statuses.SESSION_RUNNING))
                append_jsonl_frame(svc._evidence.root, live_path, {'seq': 1, 'session_id': live_sid, 'wall': 2.0, 'kind': 'assistant', 'text': 'tok-1'})

                sub_state = _StreamSubscriptionState()
                first = svc.poll_updates(conv['conversation_id'], None, wake_reason='initial', _sub_state=sub_state)
                append_jsonl_frame(svc._evidence.root, live_path, {'seq': 2, 'session_id': live_sid, 'wall': 3.0, 'kind': 'assistant', 'text': 'tok-2'})
                sub_state.mark_dirty_path(live_path)

                lstat_paths, orig_lstat = [], Path.lstat

                def _spy_lstat(path_obj: Path, *args, **kwargs):
                    if path_obj.name.endswith('.jsonl'):
                        lstat_paths.append(path_obj.name)
                    return orig_lstat(path_obj, *args, **kwargs)

                with patch.object(Path, 'lstat', _spy_lstat):
                    second = svc.poll_updates(conv['conversation_id'], first.cursor, wake_reason='stream_frame', _sub_state=sub_state)
                self.assertEqual((len(second.research_frames), lstat_paths), (1, [f'{live_sid}.jsonl']))
            finally:
                _close_test_service(svc)

    def test_coalesced_delta_batches_and_history_backoff_avoid_jsonl_or_retry_storms(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc, _ex, _clk = _open_test_service(tmp)
            try:
                conv = svc.new_conversation(title='coalesce test')
                cid = conv['conversation_id']
                tid = svc.start(scope='local', goal='audit', read_roots=(tmp,), _initialize_materials=False)['task_id']
                with svc._store.transaction() as tx:
                    c_row, c_rev = tx._repo.load('conversations', cid)
                    tx._repo.save('conversations', cid, {**c_row, 'task_id': tid}, c_rev)
                    tx.create_session(Session('sess-s-1', 'wo-1', tid, role='expert', status=statuses.SESSION_FINISHED))
                append_jsonl_frame(svc._evidence.root, svc._evidence.root / tid / 'streams' / 'sess-s-1.jsonl',
                                   {'seq': 1, 'session_id': 'sess-s-1', 'wall': 1.0, 'kind': 'assistant', 'text': 'ok'})
                terminal = SimpleNamespace(_service=lambda: svc, service=svc, settings=None,
                                           args=SimpleNamespace(workspace=Path(tmp), product='default'))
                ctrl = ChatController(terminal)
                ctrl._open(svc.open_conversation(cid), historical_resume=True)
                sub_state = _StreamSubscriptionState()
                b0 = svc.poll_updates(cid, None, wake_reason='initial', _sub_state=sub_state)
                ctrl._last_research_poll_at = 0.0
                svc._store.create_work_order(WorkOrder('wo-c-1', tid, 'g1', ('a1',), 'extractor', status=statuses.PENDING))
                b1 = svc.poll_updates(cid, b0.cursor, wake_reason='poll_fallback', _sub_state=sub_state)
                self.assertTrue(b1.conversation_changed)
                ctrl.apply_delta_batch(b1, coalesce_task_poll=True)
                svc._store.create_work_order(WorkOrder('wo-c-2', tid, 'g2', ('a2',), 'vuln_sqli', status=statuses.PENDING))
                b2 = svc.poll_updates(cid, b1.cursor, wake_reason='poll_fallback', _sub_state=sub_state)
                self.assertTrue(b2.conversation_changed)
                ctrl.apply_delta_batch(b2, coalesce_task_poll=True)
                self.assertTrue(ctrl._deferred_task_poll)

                lstat_paths, orig_lstat = [], Path.lstat
                with patch.object(Path, 'lstat', lambda p, *a, **kw: (lstat_paths.append(p.name) if p.name.endswith('.jsonl') else None) or orig_lstat(p, *a, **kw)):
                    self.assertTrue(ctrl.flush_deferred_research_poll())
                self.assertFalse(ctrl._deferred_task_poll)
                self.assertEqual(lstat_paths, [])

                ctrl.agents = [{'agent_id': 'agent-1', 'expert_id': 'extractor'}]
                ctrl._agents_history_loaded = False
                self.assertTrue(ctrl.needs_agent_history())
                with patch.object(svc, 'agents', side_effect=RuntimeError('transient')):
                    with self.assertRaises(RuntimeError):
                        ctrl.ensure_agent_history()
                self.assertFalse(ctrl.needs_agent_history())
                InspectorDrawerState(ctrl).open_drawer()
                self.assertTrue(ctrl.needs_agent_history())
            finally:
                _close_test_service(svc)

    def test_restrained_task_recovery_card_and_unified_continue_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            clk = ManualClock(2000.0)
            svc, _ex, _clk = _open_test_service(tmp, clock=clk)
            try:
                cid = svc.new_conversation(title='recovery card test')['conversation_id']
                tid = svc.start(scope='local', goal='audit app', read_roots=(tmp,), _initialize_materials=False)['task_id']
                _seed_ready_env(svc._store, svc._ids, tid)
                with svc._store.transaction() as tx:
                    c_row, c_rev = tx._repo.load('conversations', cid)
                    tx._repo.save('conversations', cid, {**c_row, 'task_id': tid}, c_rev)
                    tx.create_work_order(WorkOrder('wo-p-1', tid, 'check sqli', ('checked',), 'vuln_sqli', status=statuses.PENDING))

                svc.pause(tid, source='command_pause')
                self.assertFalse(any(c.kind == 'task_recovery' for c in svc.pending_interaction_cards(cid)))

                svc.continue_conversation(cid)
                svc.pause(tid, source='repository_busy_exhausted')
                rec_cards = [c for c in svc.pending_interaction_cards(cid) if c.kind == 'task_recovery']
                self.assertEqual((len(rec_cards), rec_cards[0].metadata['reason_code']), (1, 'repository_busy_exhausted'))
                svc._store.append_event('evt-hold-p', {'task_id': tid, 'kind': 'environment_change_held', 'hold_id': 'h-p', 'work_order_id': 'wo-e', 'session_id': 's-e'})
                svc.continue_conversation(cid)
                self.assertTrue(environment_for(svc._store, tid)['needs_reverify'])
                svc._store.append_event('evt-hold-r', {'task_id': tid, 'kind': 'environment_change_released', 'hold_id': 'h-p'})
                _seed_ready_env(svc._store, svc._ids, tid)

                d_run, d_blk = svc._ids.mint('dispatch'), svc._ids.mint('dispatch')
                with svc._store.transaction() as tx:
                    loaded = tx.load_task(tid)
                    tx.save_task(type(loaded)(loaded.record.with_status(statuses.BLOCKED), loaded.revision))
                    tx._repo.save('planning_status', tid, {
                        'task_id': tid, 'session_id': 'lead-1024', 'state': 'blocked', 'failure_kind': 'execution_failed',
                        'recorded_at': clk.now(), 'reason': 'Repository write lock remained busy; no transaction was started.',
                    }, 0)
                    tx._repo.save('dispatch_requests', d_run, {'invocation_id': d_run, 'task_id': tid, 'status': 'running'}, 0)
                    tx._repo.save('dispatch_requests', d_blk, {'invocation_id': d_blk, 'task_id': tid, 'status': 'blocked'}, 0)

                self.assertIn('/continue', conversation_reply(svc.report(tid)))
                terminal = SimpleNamespace(_service=lambda: svc, service=svc, settings=None, args=SimpleNamespace(workspace=Path(tmp), product='default'))
                ctrl = ChatController(terminal)
                ctrl._open(svc.open_conversation(cid), historical_resume=True)
                self.assertIn('本地存储', build_research_view_model(ctrl).mode_label)
                ui = ChatUICore(ctrl)
                ui.sync_view_requests()
                self.assertEqual(ui.execute_card_action('d'), 'recovery_dismissed')
                self.assertEqual(ctrl.pending_cards(allow_io=False), ())
                ctrl._dismissed_recovery_cards.clear()
                ctrl._bump_cards_locked(svc)
                ui.sync_view_requests()
                run_inv: list[str] = []
                with patch.object(svc, 'run_invocation', side_effect=lambda inv_id: (run_inv.append(inv_id) or {'status': 'paused'})):
                    self.assertEqual(ui.execute_card_action('enter'), 'research_continued')
                    if ctrl.worker is not None:
                        ctrl.worker.join(timeout=2.0)
                self.assertEqual(len(run_inv), 1)
                self.assertEqual(svc._store._repo.load('dispatch_requests', d_run)[0]['status'], 'interrupted')
                self.assertEqual(svc._store._repo.load('dispatch_requests', d_blk)[0]['status'], 'superseded')
                self.assertEqual(environment_for(svc._store, tid)['status'], 'ready')
            finally:
                _close_test_service(svc)

    def test_halted_specialist_projection_doctor_command_and_strict_english_zero_cjk(self):
        self.assertNotIn('/doctor', COMMANDS)
        self.assertEqual((resolve_slash_command('/doctor'), resolve_slash_command('/diag')), ('/doctor', '/doctor'))
        self.assertEqual(parse_operator_input('/doctor').command, '/doctor')
        innocent_agent = {
            'agent_id': 'agent-2', 'expert_id': 'vuln_sqli', 'role': 'expert', 'status': 'idle',
            'task_status': 'blocked', 'current_work_id': 'wo-2',
            'work_orders': [{'work_order_id': 'wo-2', 'status': 'pending', 'phase': 'blocked', 'halted_by_task': True, 'wait_reason': '任务已阻塞，当前工单暂停调度。'}],
        }
        self.assertEqual((member_phase(innocent_agent, {'status': 'blocked'}), member_category('halted')), ('halted', 'paused'))

        with tempfile.TemporaryDirectory() as tmp:
            svc, _ex, _clk = _open_test_service(tmp)
            try:
                cid = svc.new_conversation(title='en zero cjk')['conversation_id']
                tid = svc.start(scope='local', goal='audit target', read_roots=(tmp,), _initialize_materials=False)['task_id']
                with svc._store.transaction() as tx:
                    c_row, c_rev = tx._repo.load('conversations', cid)
                    tx._repo.save('conversations', cid, {**c_row, 'task_id': tid}, c_rev)
                    tx.create_work_order(WorkOrder('wo-en-1', tid, 'check sql injection', ('verified',), 'vuln_sqli', status=statuses.PENDING))
                svc.pause(tid, source='repository_busy_exhausted')

                set_lang('en')
                doc_txt = format_doctor_notice(svc.doctor())
                self.assertIn('Write gate:', doc_txt)
                self.assertIsNone(_CJK_RE.search(doc_txt), doc_txt)
                for card in svc.pending_interaction_cards(cid):
                    loc = localize_pending_card(card)
                    blob = ' '.join((loc.title, loc.summary, *loc.detail_lines, *(a.label for a in loc.actions)))
                    self.assertIsNone(_CJK_RE.search(blob), blob)
                rep, st = svc.report(tid), svc.status(tid)
                for rendered in (status_text(st), report_text(rep), conversation_reply(rep), '\n'.join(constrained_lines(rep.get('research_summary', {})))):
                    self.assertIsNone(_CJK_RE.search(rendered), rendered)
                ctrl = SimpleNamespace(task_id=tid, state=st, agents=[innocent_agent], working=False, exiting=False, transcript=Transcript(),
                                       conversation={'messages': []}, state_since=10.0, dialogue=SimpleNamespace(reply_state_text=''), queued_messages=lambda: [])
                vm = build_research_view_model(ctrl, scheduler=SwarmSlotScheduler(), now=20.0)
                hud_plain = '\n'.join(''.join(text for _s, text in line) for line in render_hud_expanded_lines(vm, width=100))
                self.assertIsNone(_CJK_RE.search(vm.mode_label + '\n' + hud_plain), vm.mode_label + '\n' + hud_plain)
            finally:
                _close_test_service(svc)


if __name__ == '__main__':
    unittest.main()

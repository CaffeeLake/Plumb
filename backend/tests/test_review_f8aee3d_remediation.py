"""Cross-component adversarial regression tests for review.md (f8aee3d) P1/P2/P3 + horizontal fixes."""

from __future__ import annotations

from dataclasses import replace
import errno
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from plumb.cli.card_deck import CardDeckController, render_card_deck_lines
from plumb.cli.conversation_runner import _finished as runner_finished
from plumb.cli.i18n import set_lang
from plumb.cli.inspector_drawer import InspectorDrawerState
from plumb.cli.terminal_chat import ChatController
from plumb.cli.terminal_render import status_label
from plumb.cli.view_model import (
    EXPERT_STATUS_LABELS,
    EXPERT_STATUS_LABELS_EN,
    SwarmSlotScheduler,
    build_research_view_model,
)
from plumb.contracts.budget import Budget
from plumb.contracts.terminal_settings import TerminalSettings
from plumb.contracts.card_copy import (
    build_proposal_card,
    localize_pending_card,
    translate_system_text,
)
from plumb.kernel.ledger import BudgetLedger
from plumb.contracts.executor import SessionResult, UsageRecord
from plumb.contracts.io_registry import PortType
from plumb.contracts.scheduling import SchedulingPolicy
from plumb.executor.base import ExecutorError
from plumb.kernel import (
    IdSequencer,
    KernelLoop,
    KernelStore,
    LeaseManager,
    ManualClock,
    statuses,
)
from plumb.kernel.attempt_execution import (
    _extract_receipt_group_snapshots,
    reconcile_settlement_busy_sessions,
    session_cleanup_confirmed_with_store,
    settle_deferred_busy_session,
)
from plumb.kernel.session_input import SessionInput
from plumb.persistence.supervision import REQUESTS as SUPERVISION_REQUESTS, request_phase_report
from plumb.kernel.lab_blockers import cleanup_dependency_blockers
from plumb.kernel.port_bus import PACKET_ACCEPTED, list_packets
from plumb.kernel.port_publication import (
    _schedule_vuln_registry,
    defer_port_disk_exports,
)
from plumb.kernel.product_material_index import (
    _write_validated_vulnerability_registry_context,
    publish_product_material_index_document,
    read_product_material_index,
)
from plumb.kernel.records import Session, Task, WorkOrder
from plumb.kernel.runtime_failures import (
    execution_failures,
    record_failure,
    retry_state,
    settle_failed_session,
)
from plumb.kernel.runtime_recovery import _quota_blocked, _reconcile_quota_circuits
from plumb.kernel.store import Stored
from plumb.metering import MeteringStore
from plumb.contracts.environment import COLLECTION as ENV_COLLECTION, environment_for
from plumb.persistence.environment_state import initialize as init_env_state, invalidate
from plumb.persistence.evidence_store import EvidenceStore
from plumb.persistence.provider_cooldown import (
    active_task_quota_circuit,
    quota_circuit_status,
    record_quota_exhaustion,
    resolve_task_provider_id,
    task_has_explicit_provider_context,
)
from plumb.persistence.repository import Repository
from plumb.persistence.repository_schema import build_collection_query
from plumb.persistence.session_runtime import SessionRuntime, stream_frames
from plumb.persistence.write_gate import RepositoryBusy
from plumb.service.cleanup_progress import cleanup_status
from plumb.service.facade import build_service
from plumb.service.recovery import _recover_session, recover_task
from plumb.service.task_controls import _requeue_paused
from plumb.service.ui_stream import _StreamSubscriptionState
from plumb.workflow.conductor import ConductorLoop
from plumb.workflow.report_cleanup import recorded_cleanup


def _minimal_mount(stub_dir: Path):
    stub_dir.mkdir(parents=True, exist_ok=True)
    (stub_dir / 'AGENTS.md').write_text('# Stub Expert\n', encoding='utf-8')
    (stub_dir / 'MANIFEST.json').write_text('{"must_read": []}', encoding='utf-8')
    path_str = str(stub_dir)

    def _loader(product_id: str = '') -> dict:
        _ = product_id
        return {
            'experts': [
                {
                    'expert_id': 'conductor',
                    'role': 'lead',
                    'path': path_str,
                    'tools': [],
                    'must_read': [],
                    'policy': {'budget': {'max_rounds': 10}},
                },
                {
                    'expert_id': 'vuln_code_exec',
                    'role': 'expert',
                    'path': path_str,
                    'tools': [],
                    'must_read': [],
                    'policy': {'budget': {'max_rounds': 10}},
                },
                {
                    'expert_id': 'dynamic_prober',
                    'role': 'expert',
                    'path': path_str,
                    'tools': [],
                    'must_read': [],
                    'policy': {'budget': {'max_rounds': 10}},
                },
                {
                    'expert_id': 'surface_mapper',
                    'role': 'expert',
                    'path': path_str,
                    'tools': [],
                    'must_read': [],
                    'policy': {'budget': {'max_rounds': 10}},
                },
            ],
        }

    return _loader


class _ScriptedExecutor:
    runtime_protocol = 'executor/v1'
    supports_host_tools = False

    def __init__(self, handler=None):
        self._handler = handler
        self.calls = 0

    def run(self, request):
        self.calls += 1
        if self._handler is not None:
            return self._handler(request, self.calls)
        return SessionResult(
            task_id=request.task_id,
            output={'progress_narrative': 'done', 'next_work_orders': [], 'stop_recommendation': True},
            usage=UsageRecord(input_tokens=5, output_tokens=5, complete=True),
        )


class ReviewF8aee3dRemediationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = ManualClock(1_700_000_000.0)
        set_lang('zh')
        self.addCleanup(lambda: set_lang('zh'))

    def _new_stack(self, name: str = 'main', *, provider_id: str = 'default', handler=None):
        sub = self.root / name
        sub.mkdir(parents=True, exist_ok=True)
        svc = build_service(
            db_path=sub / 'plumb.db',
            evidence_root=sub / 'evidence',
            executor=_ScriptedExecutor(handler),
            product_id='prod-demo',
            mount=_minimal_mount(sub / 'expert_stub'),
            clock=self.clock,
        )
        if provider_id != 'default':
            svc._kernel.scheduling = SchedulingPolicy(4, 4, 4, provider_id)
            svc._scheduler.scheduling = svc._kernel.scheduling
        self.addCleanup(svc.shutdown_worker)
        return svc

    @staticmethod
    def _seed_task_with_budget(store: KernelStore, task_id: str, *, status: str = statuses.RUNNING) -> None:
        store.create_task(Task(task_id, 'prod-demo', 'audit target', 'authorized', 'simulation_only', status=status))
        ledger = BudgetLedger(Budget(unlimited=True)).as_dict()
        store.save_budget(task_id, ledger, 0)

    def test_p1_01_causal_cleanup_attribution_blocks_prior_success_whitewash_and_released_sessions(self):
        svc = self._new_stack('p1_01')
        store, evidence, repo, ids = svc._store, svc._evidence, svc._store._repo, svc._ids
        tid = 'task-p1-1'
        store.create_task(Task(tid, 'prod-demo', 'audit target', 'authorized', 'simulation_only', status=statuses.PAUSING))
        store.create_work_order(WorkOrder('wo-a', tid, 'audit a', ('ok',), 'vuln_code_exec', status=statuses.BLOCKED, attempts=1))
        store.create_work_order(WorkOrder('wo-b', tid, 'audit b', ('ok',), 'vuln_code_exec', status=statuses.BLOCKED, attempts=1))

        # (A) Legitimate transition: unconfirmed lab-a transitions False -> True AFTER unconfirmed receipt.
        store.create_session(Session('sess-a', 'wo-a', tid, 'expert', statuses.SESSION_BLOCKED))
        repo.save('lab_operations', 'lab-a', {
            'operation_id': 'lab-a', 'task_id': tid, 'session_id': 'sess-a',
            'work_order_id': 'wo-a', 'status': 'failed', 'cleanup_confirmed': False,
        }, 0)
        rt_a = SessionRuntime(evidence, tid, 'sess-a')
        rt_a.append({'phase': 'finished', 'cleanup_confirmed': True})
        rt_a.append({'phase': 'result', 'cleanup_confirmed': False, 'stop_reason': 'executor_error'})
        err_a = ExecutorError('lab lost', cleanup_confirmed=False, diagnostics={'error_kind': 'lab_cleanup_unconfirmed', 'local_process_cleanup_confirmed': True})
        with store.transaction() as tx:
            record_failure(tx, tx.load_session('sess-a').record, err_a, self.clock.now())
        self.assertFalse(session_cleanup_confirmed_with_store(store, evidence, tid, 'sess-a'))
        row_a, rev_a = repo.load('lab_operations', 'lab-a')
        repo.save('lab_operations', 'lab-a', {**row_a, 'status': 'recovered', 'cleanup_confirmed': True}, rev_a)
        self.assertTrue(session_cleanup_confirmed_with_store(store, evidence, tid, 'sess-a'))

        # (B) Adversarial case: prior op-old ALREADY succeeded (cleanup_confirmed=True), THEN a new unconfirmed
        # untracked fault occurs in the same session! Must NEVER be whitewashed to True.
        store.create_session(Session('sess-b', 'wo-b', tid, 'expert', statuses.SESSION_BLOCKED))
        repo.save('lab_operations', 'lab-old-ok', {
            'operation_id': 'lab-old-ok', 'task_id': tid, 'session_id': 'sess-b',
            'work_order_id': 'wo-b', 'status': 'succeeded', 'cleanup_confirmed': True,
        }, 0)
        rt_b = SessionRuntime(evidence, tid, 'sess-b')
        rt_b.append({'phase': 'finished', 'cleanup_confirmed': True})
        rt_b.append({'phase': 'result', 'cleanup_confirmed': False, 'stop_reason': 'executor_error'})
        err_b = ExecutorError('subagent orphaned', cleanup_confirmed=False, diagnostics={'local_process_cleanup_confirmed': True})
        with store.transaction() as tx:
            record_failure(tx, tx.load_session('sess-b').record, err_b, self.clock.now())
        self.assertFalse(session_cleanup_confirmed_with_store(store, evidence, tid, 'sess-b'))

        # Also test bare unbound EvidenceStore (Layer-2 Lamport causal clock without snapshot key):
        bare_ev = EvidenceStore(self.root / 'bare_ev')
        store.create_session(Session('sess-bare', 'wo-b', tid, 'expert', statuses.SESSION_BLOCKED))
        repo.save('lab_operations', 'lab-bare-old', {
            'operation_id': 'lab-bare-old', 'task_id': tid, 'session_id': 'sess-bare',
            'work_order_id': 'wo-b', 'status': 'succeeded', 'cleanup_confirmed': True,
        }, 0)
        rt_bare = SessionRuntime(bare_ev, tid, 'sess-bare')
        rt_bare.append({'phase': 'finished', 'cleanup_confirmed': True})
        rt_bare.append({'phase': 'settlement_busy', 'cleanup_confirmed': False})
        self.assertFalse(session_cleanup_confirmed_with_store(store, bare_ev, tid, 'sess-bare'))

        # recover_task MUST NOT prematurely mark released sess-b as recovery_cleanup_confirmed or confirm task recovery!
        rec = recover_task(store=store, evidence=evidence, ids=ids, task_id=tid, resume=False, clock=self.clock)
        self.assertFalse(rec['cleanup_confirmed'])
        rs_b = retry_state(store, tid, store.load_work_order('wo-b').record)
        self.assertFalse(bool(rs_b and rs_b.get('recovery_cleanup_confirmed')))
        cl_rep = recorded_cleanup(store, evidence, tid)
        self.assertEqual(cl_rep['status'], 'unconfirmed')

        # H-RD-1: Sibling session's unconfirmed lab op must NOT misclassify another session's fault as external_lab_cleanup_only.
        tid2 = 'task-p1-sibling'
        store.create_task(Task(tid2, 'prod-demo', 'goal', 'authorized', 'simulation_only', status=statuses.RUNNING))
        store.create_work_order(WorkOrder('wo-s1', tid2, 'g1', ('ok',), 'vuln_code_exec', status=statuses.RUNNING, attempts=1))
        store.create_work_order(WorkOrder('wo-s2', tid2, 'g2', ('ok',), 'vuln_code_exec', status=statuses.RUNNING, attempts=1))
        store.create_session(Session('sess-s1', 'wo-s1', tid2, 'expert', statuses.SESSION_RUNNING))
        store.create_session(Session('sess-s2', 'wo-s2', tid2, 'expert', statuses.SESSION_RUNNING))
        repo.save('lab_operations', 'lab-s1', {
            'operation_id': 'lab-s1', 'task_id': tid2, 'session_id': 'sess-s1',
            'work_order_id': 'wo-s1', 'status': 'running', 'cleanup_confirmed': False,
        }, 0)
        err_s2 = ExecutorError('local process kill timeout', cleanup_confirmed=False, diagnostics={'local_process_cleanup_confirmed': False})
        with store.transaction() as tx:
            f_s2 = record_failure(tx, tx.load_session('sess-s2').record, err_s2, self.clock.now())
            settle_failed_session(tx, tx.load_session('sess-s2'), err_s2, f_s2)
        self.assertEqual(store.load_task(tid2).record.status, statuses.CANCELLING)

    def test_p1_02_sqlite_2vl_cleanup_confirmed_four_states_and_index_plan(self):
        svc = self._new_stack('p1_02')
        store, evidence, repo, ids = svc._store, svc._evidence, svc._store._repo, svc._ids
        tid = 'task-2vl'
        store.create_task(Task(tid, 'prod-demo', 'audit 2vl', 'authorized', 'simulation_only', status=statuses.PAUSING))

        repo.save('lab_authorizations', tid, {'task_id': tid, 'node': {'node_id': 'node-1', 'host': 'lab.example.invalid', 'port': 22}}, 0)
        repo.save('lab_operations', 'op-true', {'operation_id': 'op-true', 'task_id': tid, 'node_id': 'node-1', 'status': 'succeeded', 'cleanup_confirmed': True}, 0)
        repo.save('lab_operations', 'op-false', {'operation_id': 'op-false', 'task_id': tid, 'node_id': 'node-1', 'status': 'failed', 'cleanup_confirmed': False}, 0)
        repo.save('lab_operations', 'op-null', {'operation_id': 'op-null', 'task_id': tid, 'node_id': 'node-1', 'status': 'unknown', 'cleanup_confirmed': None}, 0)
        repo.save('lab_operations', 'op-missing', {'operation_id': 'op-missing', 'task_id': tid, 'node_id': 'node-1', 'status': 'unknown'}, 0)

        uncleaned_ids = [rid for rid, _b, _r in repo.list_collection('lab_operations', task_id=tid, cleanup_confirmed=False)]
        self.assertEqual(sorted(uncleaned_ids), ['op-false', 'op-missing', 'op-null'])
        cleaned_ids = [rid for rid, _b, _r in repo.list_collection('lab_operations', task_id=tid, cleanup_confirmed=True)]
        self.assertEqual(cleaned_ids, ['op-true'])

        # Verify EXPLAIN QUERY PLAN hits records_lab_uncleaned (unscoped) and records_task_id (task-scoped) without full scan
        sql_global, vals_global = build_collection_query('lab_operations', has_created_seq=True, cleanup_confirmed=False)
        sql_scoped, vals_scoped = build_collection_query('lab_operations', has_created_seq=True, task_id=tid, cleanup_confirmed=False)
        with repo._connect(read_only=True) as db:
            plan_global = ' | '.join(r[3] for r in db.execute('EXPLAIN QUERY PLAN ' + sql_global, vals_global).fetchall())
            plan_scoped = ' | '.join(r[3] for r in db.execute('EXPLAIN QUERY PLAN ' + sql_scoped, vals_scoped).fetchall())
        self.assertIn('records_lab_uncleaned', plan_global)
        self.assertNotIn('SCAN records', plan_global)
        self.assertNotIn('USE TEMP B-TREE', plan_global)
        self.assertIn('records_task_id', plan_scoped)
        self.assertNotIn('SCAN records', plan_scoped)

        # Even if op-false is fixed, op-null & op-missing MUST block PAUSING->PAUSED and takeover(resume=True)!
        b_f, r_f = repo.load('lab_operations', 'op-false')
        repo.save('lab_operations', 'op-false', {**b_f, 'cleanup_confirmed': True}, r_f)
        from plumb.kernel.execution import finish_stopped_task as kernel_finish_stopped

        with store.transaction() as tx:
            kernel_finish_stopped(tx, tid)
        self.assertEqual(store.load_task(tid).record.status, statuses.PAUSING)

        rec = recover_task(store=store, evidence=evidence, ids=ids, task_id=tid, resume=True, clock=self.clock)
        self.assertFalse(rec['cleanup_confirmed'])
        self.assertFalse(rec['resumed'])
        self.assertEqual(store.load_task(tid).record.status, statuses.PAUSING)

        blockers = cleanup_dependency_blockers(store, tid)
        self.assertEqual(sorted(r['operation_id'] for r in blockers), ['op-missing', 'op-null'])
        prog = cleanup_status(store, store.load_task(tid).record, now=self.clock.now())
        self.assertEqual(len(prog['operations']), 2)
        rep_cl = recorded_cleanup(store, evidence, tid)
        self.assertIs(rep_cl['cleanup_confirmed'], False)
        self.assertEqual(rep_cl['untracked_remote_applications'], 'unknown')

    def test_p1_03_three_path_settlement_busy_parity_and_adaptive_reverify_gate(self):
        outcomes = {}
        for mode in ('reconcile', 'lease_reap', 'takeover'):
            svc = self._new_stack(f'p1_03_{mode}')
            store, evidence, ids = svc._store, svc._evidence, svc._ids
            metering = MeteringStore(store._repo)
            tid = f'task-{mode}'
            store.create_task(Task(tid, 'prod-demo', 'goal', 'authorized', 'simulation_only', status=statuses.RUNNING))
            store.create_work_order(WorkOrder('wo-1', tid, 'probe', ('ok',), 'vuln_code_exec', status=statuses.RUNNING, attempts=1))
            exp = self.clock.now() - 10.0
            store.create_session(Session('sess-1', 'wo-1', tid, 'expert', statuses.SESSION_RUNNING, lease_expires_at=exp))
            rt = SessionRuntime(evidence, tid, 'sess-1')
            rt.append({'phase': 'finished', 'cleanup_confirmed': True})
            rt.append({
                'phase': 'settlement_busy',
                'cleanup_confirmed': True,
                'outcome': 'failed',
                'error_kind': 'executor_config_invalid',
                'reason': 'deterministic bad config',
                'occurred_at': self.clock.now() - 25.0,
                'elapsed_s': 0.0,
                'unstarted': True,
                'diagnostics': {
                    'phase': 'pre_start',
                    'error_kind': 'executor_config_invalid',
                    'process_started': False,
                    'turn_start_attempted': False,
                    'retryable_startup': False,
                },
            })
            if mode == 'reconcile':
                reconcile_settlement_busy_sessions(svc._kernel, tid)
            elif mode == 'lease_reap':
                LeaseManager(store, self.clock, evidence=evidence, ids=ids, metering=True).reap()
            else:
                recover_task(store=store, evidence=evidence, ids=ids, task_id=tid, resume=False, clock=self.clock)
            fail_row = store._repo.load('runtime_failures', 'sess-1')[0]
            wo_status = store.load_work_order('wo-1').record.status
            acct = store._repo.load('session_accounting', 'sess-1')[0]
            usage_by_sid = metering.by_session(tid)
            outcomes[mode] = (
                fail_row['error_kind'],
                fail_row['created_at'],
                wo_status,
                acct['round_debited'],
                acct['elapsed_s'],
                usage_by_sid['sess-1'].complete,
            )

        self.assertEqual(outcomes['reconcile'], outcomes['lease_reap'])
        self.assertEqual(outcomes['reconcile'], outcomes['takeover'])
        self.assertEqual(outcomes['takeover'][0], 'executor_config_invalid')
        # Deterministic unretryable config fault stays BLOCKED (not washed to bare PENDING on takeover)!
        # Note: explicit resume=True rearms executor_config_invalid once for operator probe; verify resume=False keeps BLOCKED:
        svc_nr = self._new_stack('p1_03_noresume')
        st_nr, ev_nr, ids_nr = svc_nr._store, svc_nr._evidence, svc_nr._ids
        st_nr.create_task(Task('t-nr', 'prod-demo', 'g', 'authorized', 'simulation_only', status=statuses.RUNNING))
        st_nr.create_work_order(WorkOrder('wo-nr', 't-nr', 'g', ('ok',), 'vuln_code_exec', status=statuses.RUNNING, attempts=1))
        st_nr.create_session(Session('sess-nr', 'wo-nr', 't-nr', 'expert', statuses.SESSION_RUNNING))
        rt_nr = SessionRuntime(ev_nr, 't-nr', 'sess-nr')
        rt_nr.append({'phase': 'finished', 'cleanup_confirmed': True})
        rt_nr.append({
            'phase': 'settlement_busy', 'cleanup_confirmed': True, 'outcome': 'failed',
            'error_kind': 'protocol_error', 'reason': 'deterministic malformed schema',
            'occurred_at': self.clock.now() - 5.0, 'elapsed_s': 3.5, 'unstarted': False,
            'diagnostics': {'phase': 'execution', 'error_kind': 'protocol_error', 'turn_start_attempted': True},
        })
        recover_task(store=st_nr, evidence=ev_nr, ids=ids_nr, task_id='t-nr', resume=False, clock=self.clock)
        self.assertEqual(st_nr.load_work_order('wo-nr').record.status, statuses.BLOCKED)
        rec_events = st_nr.list_events('t-nr', kinds=('recovery',))
        self.assertEqual(len(rec_events), 1)

        # Redline-4 H-WF-4c: lab_observation is spared by invalidate(), while active readiness stage is invalidated.
        st_nr._repo.save('lab_authorizations', 't-nr', {'task_id': 't-nr', 'lab_observation': True, 'node': {'node_id': 'n1'}}, 0)
        st_nr._repo.save(ENV_COLLECTION, 't-nr', {'task_id': 't-nr', 'status': 'ready', 'service_ready': True}, 0)
        invalidate(st_nr, ids_nr, 't-nr', 'should skip readonly observation')
        self.assertTrue(environment_for(st_nr, 't-nr').get('service_ready'))

    def test_p1_04_shared_product_notes_evidence_written_before_packet_commit(self):
        svc = self._new_stack('p1_04')
        store, evidence, ids = svc._store, svc._evidence, svc._ids
        tid = 'task-notes'
        store.create_task(Task(tid, 'prod-demo', 'audit notes', 'authorized', 'simulation_only', status=statuses.RUNNING))
        with store.transaction() as tx:
            tx.append_event(ids.mint('evt'), {'kind': 'dag_port_bus_initialized', 'task_id': tid, 'simulation': True})
            tx.append_decision('dec-in-1', {
                'task_id': tid, 'by': 'operator', 'audience': 'lead',
                'input_id': 'in-1', 'note': 'check /admin/export endpoint', 'input_status': 'queued',
            })

        # Even if post_commit callbacks were skipped after DB commit, the blob MUST already exist before publish_packet!
        result = SessionResult(
            task_id=tid,
            output={
                'progress_narrative': 'assessed',
                'next_work_orders': [],
                'stop_recommendation': False,
                'input_assessments': [{'input_id': 'in-1', 'disposition': 'accepted', 'next_step': 'inspect export'}],
            },
            usage=UsageRecord(input_tokens=4, output_tokens=4, complete=True),
        )
        from plumb.workflow.conductor.lead_execution import _prestage_shared_product_notes

        prestaged = _prestage_shared_product_notes(svc._conductor, tid, result)
        self.assertIsNotNone(prestaged)
        p_tid, notes_ref, raw_blob = prestaged
        self.assertEqual(p_tid, tid)
        self.assertTrue(evidence.exists(tid, notes_ref))
        svc._conductor._prestaged_shared_notes = prestaged
        with store.transaction() as tx:
            svc._conductor._maybe_publish_shared_product_notes(
                tx, tid, 'lead-1', result.output['input_assessments'],
            )
            # Inside the transaction BEFORE post_commit runs, packet artifact_ref is ALREADY durable on disk!
            pkts = [p for p in list_packets(tx, tid, port_type=PortType.SHARED_PRODUCT_NOTES) if p.status == PACKET_ACCEPTED]
            self.assertEqual(len(pkts), 1)
            self.assertEqual(evidence.read_bytes(tid, pkts[0].artifacts[0]['artifact_ref']), raw_blob)

    def test_p1_05_and_p3_15_outer_tx_deferred_exports_rollback_clean_and_self_heal(self):
        svc = self._new_stack('p1_05')
        store, evidence, ids = svc._store, svc._evidence, svc._ids
        tid = 'task-export'
        from plumb.kernel.validated_vulnerability_registry import registry_path

        store.create_task(Task(tid, 'prod-demo', 'audit export', 'authorized', 'simulation_only', status=statuses.RUNNING))
        prober_wo = WorkOrder('wo-prober', tid, 'probe', ('ok',), 'dynamic_prober', status=statuses.COMPLETED, attempts=1)
        chain_wo = WorkOrder('wo-chain', tid, 'chain', ('ok',), 'chain_analyst', status=statuses.PENDING)
        store.create_work_order(prober_wo)
        store.create_work_order(chain_wo)
        with store.transaction() as tx:
            tx.append_event(ids.mint('evt'), {'kind': 'dag_port_bus_initialized', 'task_id': tid, 'simulation': True})

        csv_file = registry_path(store.sessions_root, 'prod-demo')
        csv_file.parent.mkdir(parents=True, exist_ok=True)
        sentinel_bytes = b'OLD_DISK_SENTINEL_BYTES\n'
        csv_file.write_bytes(sentinel_bytes)

        # 1) Rollback of outer transaction MUST NOT overwrite disk CSV even if inner defer_port_disk_exports exited!
        class _AbortOuterTx(RuntimeError):
            pass

        try:
            with store.transaction() as tx:
                with defer_port_disk_exports(tx, evidence, ids):
                    _schedule_vuln_registry(tx, evidence, ids, prober_wo, product_id='prod-demo', epoch=0)
                # Inner defer_port_disk_exports exited while outer tx is still open -> disk still untouched!
                self.assertEqual(csv_file.read_bytes(), sentinel_bytes)
                raise _AbortOuterTx('simulate rollback')
        except _AbortOuterTx:
            pass
        self.assertEqual(csv_file.read_bytes(), sentinel_bytes)

        # 2) Committed outer transaction publishes fresh in-memory CSV bytes into PortPacket (never stale sentinel!)
        #    and flushes disk CSV post-commit!
        with store.transaction() as tx:
            _schedule_vuln_registry(tx, evidence, ids, prober_wo, product_id='prod-demo', epoch=0)
            self.assertEqual(csv_file.read_bytes(), sentinel_bytes)
        pkts = [p for p in list_packets(store, tid, port_type=PortType.VALIDATED_VULN_REGISTRY) if p.status == PACKET_ACCEPTED]
        self.assertEqual(len(pkts), 1)
        pkt_bytes = evidence.read_bytes(tid, pkts[0].artifacts[0]['artifact_ref'])
        self.assertNotEqual(pkt_bytes, sentinel_bytes)
        self.assertIn(b'row_key,registry_id,row_state', pkt_bytes)
        self.assertEqual(csv_file.read_bytes(), pkt_bytes)

        # 3) P3-#15 + H-ARCH-6: Corrupt INDEX.md and disk CSV; verify read self-heals from SQLite authority!
        doc = {
            'version': 1,
            'product_id': 'prod-demo',
            'entries': [],
        }
        with store.transaction() as tx:
            publish_product_material_index_document(
                doc, sessions_root=tx.sessions_root, product_id='prod-demo', task_id=tid, store=tx,
            )
        md_path = csv_file.parent / 'INDEX.md'
        self.assertTrue(md_path.is_file())
        md_path.write_text('CORRUPTED_STALE_MARKDOWN', encoding='utf-8')
        read_product_material_index(store, 'prod-demo')
        self.assertNotEqual(md_path.read_text(encoding='utf-8'), 'CORRUPTED_STALE_MARKDOWN')

        csv_file.write_bytes(b'POISONED_RETRACTED_VULN_ROW\n')
        ctx_dir = self.root / 'expert_ctx'
        ctx_dir.mkdir(parents=True, exist_ok=True)
        _write_validated_vulnerability_registry_context(
            chain_wo, 'prod-demo', store.sessions_root, ctx_dir, store=store, evidence=evidence,
        )
        self.assertEqual((ctx_dir / 'validated_vulnerability_registry.csv').read_bytes(), pkt_bytes)
        self.assertEqual(csv_file.read_bytes(), pkt_bytes)

    def test_p2_06_scheduler_busy_exit_snapshot_read_failure_preserves_three_valued_requeue(self):
        svc = self._new_stack('p2_06')
        store, sched = svc._store, svc._scheduler
        tid = 'task-sched-3vl'
        store.create_task(Task(tid, 'prod-demo', 'goal', 'authorized', 'simulation_only', status=statuses.RUNNING))
        store.create_work_order(WorkOrder('wo-open', tid, 'open work', ('ok',), 'vuln_code_exec', status=statuses.PENDING))
        inv = svc.enqueue(tid)
        inv_id = inv['invocation_id']
        cur_inv, cur_rev = store._repo.load('dispatch_requests', inv_id)
        store._repo.save('dispatch_requests', inv_id, {**cur_inv, 'status': 'running'}, cur_rev)

        # Persist a pending_final receipt where exit snapshot failed (waiting_at_exit=None, exit_task_status=None)
        sched._write_pending_final(inv_id, {
            'invocation_id': inv_id,
            'product_id': 'prod-demo',
            'task_id': tid,
            'dispatch_state': 'completed',
            'dispatch_error': None,
            'exit_task_status': None,
            'waiting_at_exit': None,
            'recorded_at': self.clock.now(),
        })
        sched.reconcile_pending()
        reconciled_body = store._repo.load('dispatch_requests', inv_id)[0]
        # Because task is RUNNING and has open work order wo-open, None MUST requeue instead of falsely settling completed!
        self.assertEqual(reconciled_body['status'], 'queued')
        self.assertEqual(list(sched._iter_pending_finals()), [])

    def test_p2_07_parallel_round_completion_delivery_and_error_preservation_under_busy(self):
        done_gate = threading.Event()

        def _handler(req, _n):
            done_gate.wait(timeout=2.0)
            return SessionResult(
                task_id=req.task_id,
                output={
                    'schema': 'delivery/v1',
                    'work_order_id': req.work_order_id,
                    'status': 'completed',
                    'findings': [],
                    'goal_coverage': [],
                    'open_items': [],
                    'evidence_produced': [],
                    'material_dependencies': [],
                    'exit_gate_coverage': [],
                    'artifacts': [],
                    'artifact_refs': [],
                    'external_input_requests': [],
                    'runtime_prerequisite_gaps': [],
                },
                usage=UsageRecord(input_tokens=3, output_tokens=3, complete=True),
            )

        svc = self._new_stack('p2_07', handler=_handler)
        store, kernel = svc._store, svc._kernel
        tid = 'task-par'
        self._seed_task_with_budget(store, tid, status=statuses.RUNNING)
        store.create_work_order(WorkOrder('wo-1', tid, 'w1', (), 'surface_mapper', status=statuses.PENDING))
        store.create_work_order(WorkOrder('wo-2', tid, 'w2', (), 'surface_mapper', status=statuses.WAITING, depends_on=('wo-1',)))

        r1 = kernel.run_round(tid)
        self.assertEqual(len(r1.dispatched), 1)
        done_gate.set()
        deadline = time.monotonic() + 3.0
        while not kernel._parallel.peek_completed(tid) and time.monotonic() < deadline:
            time.sleep(0.02)

        # Inject RepositoryBusy on refresh_dependencies AFTER completed item is consumed:
        # Current round MUST still return completed item once (not empty!), and next round MUST NOT duplicate it!
        with mock.patch('plumb.kernel.loop.refresh_dependencies', side_effect=RepositoryBusy('busy dep refresh')):
            r2 = kernel.run_round(tid)
        self.assertEqual(list(r2.completed), ['wo-1'])
        self.assertTrue(r2.scheduling_wait)
        self.assertEqual(svc._kernel._executor.calls, 1)

        r3 = kernel.run_round(tid)
        self.assertEqual(list(r3.completed), [])
        self.assertEqual(r2.dispositions, {'wo-1': 'blocked'})
        self.assertEqual(store.load_work_order('wo-1').record.status, statuses.BLOCKED)

        # Also verify Completion.error is restored (not swallowed!) if interrupt_task hits RepositoryBusy!
        from plumb.kernel.parallel import Completion

        fatal = Completion('wo-2', error=RuntimeError('worker circuit trip'), session_id='sess-fatal')
        kernel._parallel.restore_completed(tid, [fatal])
        with mock.patch.object(kernel, 'interrupt_task', side_effect=RepositoryBusy('busy interrupt')):
            r_busy = kernel.run_round(tid)
        self.assertTrue(r_busy.scheduling_wait)
        self.assertEqual(len(kernel._parallel.peek_completed(tid)), 1)
        # On retry after lock clears, the restored Completion.error still raises RuntimeError!
        with self.assertRaisesRegex(RuntimeError, 'worker circuit trip'):
            kernel.run_round(tid)

    def test_p2_08_and_09_initial_input_delivery_and_unstarted_round_debit_invariance(self):
        # P2-#8: initial_ids persisted in input_submitted receipt survives _record_busy (request=None) reconciliation!
        svc = self._new_stack('p2_08')
        store, evidence, ids = svc._store, svc._evidence, svc._ids
        tid = 'task-input-ack'
        store.create_task(Task(tid, 'prod-demo', 'goal', 'authorized', 'simulation_only', status=statuses.RUNNING))
        store.create_work_order(WorkOrder('wo-in', tid, 'g', ('ok',), 'vuln_code_exec', status=statuses.RUNNING, attempts=1))
        store._repo.save(
            'agents', 'agent-in',
            {'agent_id': 'agent-in', 'task_id': tid, 'expert_id': 'vuln_code_exec', 'role': 'expert', 'status': 'running', 'active_session_id': 'sess-in'},
            0,
        )
        store.create_session(Session('sess-in', 'wo-in', tid, 'expert', statuses.SESSION_RUNNING, agent_id='agent-in'))
        conv_in = svc.new_conversation(title='steer test')
        with store.transaction() as tx:
            cb, cr = tx._repo.load('conversations', conv_in['conversation_id'])
            tx._repo.save('conversations', conv_in['conversation_id'], {**cb, 'task_id': tid}, cr)
        m1 = svc.post_message(conv_in['conversation_id'], 'operator steering msg', agent_id='agent-in')
        m2 = svc.post_message(conv_in['conversation_id'], 'later unsubmitted msg', agent_id='agent-in')

        rt = SessionRuntime(evidence, tid, 'sess-in')
        rt.append({'phase': 'input_submitted', 'initial_ids': [m1['message_id']]})
        rt.append({'phase': 'finished', 'cleanup_confirmed': True})
        rt.append({
            'phase': 'settlement_busy',
            'cleanup_confirmed': True,
            'outcome': 'failed',
            'error_kind': 'repository_busy',
            'reason': 'db locked on settle',
            'occurred_at': self.clock.now(),
            'elapsed_s': 1.0,
            'unstarted': False,
            'diagnostics': {'phase': 'settlement', 'error_kind': 'repository_busy', 'turn_start_attempted': True},
        })
        reconcile_settlement_busy_sessions(svc._kernel, tid)
        msgs_after = {row['message_id']: row['status'] for row in svc.open_conversation(conv_in['conversation_id'])['messages']}
        self.assertEqual(msgs_after[m1['message_id']], 'delivered')
        self.assertEqual(msgs_after[m2['message_id']], 'queued')

        # P2-#9: Identical pre-start failure produces round_debited=False across direct & busy-reconciled paths!
        def _prestart_fail(_req, _n):
            raise ExecutorError(
                'invalid binary path',
                cleanup_confirmed=True,
                diagnostics={'phase': 'spawn', 'error_kind': 'executor_config_invalid', 'process_started': False, 'turn_start_attempted': False},
            )

        svc_direct = self._new_stack('p2_09_direct', handler=_prestart_fail)
        self._seed_task_with_budget(svc_direct._store, 't-dir', status=statuses.RUNNING)
        svc_direct._store.create_work_order(WorkOrder('wo-d', 't-dir', 'g', ('ok',), 'surface_mapper', status=statuses.PENDING))
        svc_direct._kernel.run_round('t-dir')
        deadline = time.monotonic() + 3.0
        while svc_direct._kernel.has_active('t-dir') and time.monotonic() < deadline:
            time.sleep(0.02)
        svc_direct._kernel.run_round('t-dir')
        acct_rows = [b for _k, b, _r in svc_direct._store._repo.list_collection('session_accounting', task_id='t-dir')]
        self.assertEqual(len(acct_rows), 1)
        self.assertFalse(acct_rows[0]['round_debited'])
        self.assertEqual(acct_rows[0]['elapsed_s'], 0.0)

    def test_p2_10_11_standalone_tui_auto_reconcile_finish_retry_and_torn_version_gate(self):
        svc = self._new_stack('p2_10')
        ws = self.root / 'ws_p2_10'
        ws.mkdir(parents=True, exist_ok=True)
        terminal = SimpleNamespace(
            _service=lambda: svc,
            args=SimpleNamespace(workspace=str(ws), product='prod-demo', workflow_profile=''),
            settings=SimpleNamespace(read_roots=(str(ws),), workflow_profile='', as_dict=lambda: {'read_roots': [str(ws)]}),
            profile='default',
            task_id=None,
        )
        ctrl = ChatController(terminal)
        view = svc.new_conversation(title='standalone tui test')
        tid = 'task-tui-10'
        self._seed_task_with_budget(svc._store, tid, status=statuses.COMPLETED)
        with svc._store.transaction() as tx:
            c_body, c_rev = tx._repo.load('conversations', view['conversation_id'])
            tx._repo.save(
                'conversations', view['conversation_id'],
                {**c_body, 'task_id': tid, 'current_task_id': tid, 'linked_tasks': [{'task_id': tid, 'linked_at': 0.0}]}, c_rev,
            )
        ctrl._open(svc.open_conversation(view['conversation_id']))

        # 1) _finished encountering RepositoryBusy on record_reply sets worker=None, retains _pending_run_finish,
        #    and delivers summary EXACTLY ONCE on subsequent settlement poll!
        ctrl.run_task_id = tid
        ctrl.run_conversation_id = view['conversation_id']
        ctrl.run_error = None
        ctrl.run_settlement_pending = False
        ctrl.done = threading.Event()
        ctrl.done.set()
        dummy_t = threading.Thread(target=lambda: None)
        dummy_t.start()
        ctrl.worker = dummy_t

        orig_record = svc.record_reply
        calls = [0]

        def _flaky_record(*args, **kwargs):
            calls[0] += 1
            if calls[0] == 1:
                raise RepositoryBusy('busy summary write')
            return orig_record(*args, **kwargs)

        with mock.patch.object(svc, 'record_reply', side_effect=_flaky_record):
            ctrl.poll()
            self.assertIsNone(ctrl.worker)
            self.assertIsNotNone(ctrl._pending_run_finish)
            ctrl._pending_run_finish_next_at = 0.0
            self.assertTrue(ctrl.needs_settlement_poll())
            self.assertTrue(ctrl.reconcile_pending_settlements())
            self.assertIsNone(ctrl._pending_run_finish)

        msgs = svc.open_conversation(view['conversation_id'])['messages']
        summaries = [m for m in msgs if m.get('kind') == 'summary']
        self.assertEqual(len(summaries), 1)

        # 2) Seed .pending_final.json on COMPLETED task: ViewModel renders settlement_waiting,
        #    and /continue reconciles smoothly without ValueError or launching a duplicate worker!
        inv = {'invocation_id': 'dispatch-99', 'product_id': 'prod-demo', 'task_id': tid, 'status': 'running'}
        svc._store._repo.save('dispatch_requests', 'dispatch-99', inv, 0)
        svc._scheduler._write_pending_final('dispatch-99', {
            'invocation_id': 'dispatch-99', 'product_id': 'prod-demo', 'task_id': tid,
            'dispatch_state': 'completed', 'dispatch_error': None,
            'exit_task_status': statuses.COMPLETED, 'waiting_at_exit': False,
            'recorded_at': self.clock.now(),
        })
        ctrl._settlement_reconcile_needed = True
        vm = build_research_view_model(ctrl)
        self.assertEqual(vm.mode_kind, 'settlement_waiting')
        ctrl.continue_run()
        self.assertIsNone(ctrl.worker)
        self.assertEqual(svc._store._repo.load('dispatch_requests', 'dispatch-99')[0]['status'], 'completed')

        # 3) P2-#11: Torn status snapshot (task paused concurrently mid-status read) MUST NOT cache new version!
        tid_torn = 'task-torn'
        self._seed_task_with_budget(svc._store, tid_torn, status=statuses.RUNNING)
        orig_load_task = svc._store.load_task
        intercepted = [False]

        def _mutating_load_task(t_id):
            loaded = orig_load_task(t_id)
            if t_id == tid_torn and not intercepted[0]:
                intercepted[0] = True
                # Mutate DB AFTER _status_uncached read ver_before & loaded RUNNING task
                svc.pause(tid_torn, source='command_pause')
            return loaded

        with mock.patch.object(svc._store, 'load_task', side_effect=_mutating_load_task):
            snap = ctrl._fetch_research_snapshot(svc, tid_torn)
        self.assertTrue(snap['version_torn'])
        self.assertIsNone(snap['task_version'])
        with ctrl._io_lock:
            ctrl._apply_research_snapshot_locked(snap)
        self.assertIsNone(ctrl._last_task_version)
        self.assertTrue(ctrl._deferred_task_poll)

    def test_p2_12_13_14_and_p3_16_provider_isolation_card_backoff_stream_emfile_and_waiting_counts(self):
        svc = self._new_stack('p2_12', provider_id='provider-a')
        store, repo = svc._store, svc._store._repo
        now = self.clock.now()

        # 1) P2-#12: Unrelated task-b quota on provider-b NEVER pollutes task-a;
        #    switching task-a from provider-a to provider-c (or workspace plumb.json 'default') unblocks immediately!
        self._seed_task_with_budget(store, 'task-a', status=statuses.RUNNING)
        self._seed_task_with_budget(store, 'task-b', status=statuses.PAUSED)
        record_quota_exhaustion(store, 'provider-b', now=now, until=now + 3600.0, reason='b exhausted', source_task_id='task-b')
        self.assertIsNone(active_task_quota_circuit(store, 'task-a', now, default_provider_id='provider-a'))

        # Pause task-a on provider-a quota exhaustion
        svc._conductor._check_and_pause_on_quota_exhaustion('task-a', reason='HTTP 429 insufficient_quota: daily quota exceeded')
        self.assertIsNotNone(active_task_quota_circuit(store, 'task-a', now, default_provider_id='provider-a'))

        # Switch task-a via workspace plumb.json back to 'default' -> immediately unblocked!
        plumb_cfg = (self.root / 'p2_12' / 'plumb.json')
        plumb_cfg.write_text(json.dumps({'models': {'default': 'default'}}), encoding='utf-8')
        self.assertEqual(resolve_task_provider_id(store, 'task-a', default_provider_id='provider-a'), 'default')
        self.assertIsNone(active_task_quota_circuit(store, 'task-a', now, default_provider_id='provider-a'))

        # Explicit resume on task-a MUST NOT wipe task-b's active provider-b quota circuit!
        _reconcile_quota_circuits(store, 'task-a', now, explicit_resume=True)
        self.assertIsNotNone(quota_circuit_status(store, 'provider-b', now))

        # 2) P2-#13: Expiry query failure preserves already-fetched cards and schedules capped backoff!
        ws = self.root / 'ws_p2_13'
        ws.mkdir(parents=True, exist_ok=True)
        terminal = SimpleNamespace(
            _service=lambda: svc,
            args=SimpleNamespace(workspace=str(ws), product='prod-demo', workflow_profile=''),
            settings=SimpleNamespace(read_roots=(str(ws),), workflow_profile='', as_dict=lambda: {'read_roots': [str(ws)]}),
            profile='default',
            task_id='task-a',
        )
        ctrl = ChatController(terminal)
        conv = svc.new_conversation(title='cards test')
        with store.transaction() as tx:
            cb, cr = tx._repo.load('conversations', conv['conversation_id'])
            tx._repo.save('conversations', conv['conversation_id'], {**cb, 'task_id': 'task-a'}, cr)
        ctrl._open(svc.open_conversation(conv['conversation_id']))
        initial_cards = ctrl.pending_cards(allow_io=True)
        self.assertTrue(any(c.kind == 'task_recovery' for c in initial_cards))

        with mock.patch.object(svc, 'next_card_expiry_at', side_effect=RuntimeError('transient sqlite busy')):
            ctrl._cards_version += 1
            survived_cards = ctrl.pending_cards(allow_io=True)
        self.assertEqual(len(survived_cards), len(initial_cards))
        self.assertTrue(ctrl._pending_cards_retry_needed)
        self.assertGreaterEqual(ctrl.pending_cards_retry_delay_s() or 0.0, 0.05)

        # 3) P2-#14: EMFILE on stream_frames & initial poll_updates preserves undrained_sids and recovers final frame!
        tid_stream = 'task-stream'
        self._seed_task_with_budget(store, tid_stream, status=statuses.COMPLETED)
        store.create_session(Session('sess-done', '', tid_stream, 'expert', statuses.SESSION_FINISHED))
        rt_s = SessionRuntime(svc._evidence, tid_stream, 'sess-done')
        rt_s.publish_stream({'phase': 'stream-1', 'kind': 'assistant_delta', 'text': 'final frame payload', 'wall': 10.0})

        undrained = set()
        scan_st = {}
        orig_lstat = os.lstat

        def _emfile_lstat(p, *a, **kw):
            if str(p).endswith('/streams'):
                raise OSError(errno.EMFILE, 'Too many open files')
            return orig_lstat(p, *a, **kw)

        with mock.patch('plumb.persistence.session_runtime.os.lstat', side_effect=_emfile_lstat):
            frames_err, _ = stream_frames(
                svc._evidence, tid_stream, only_session_ids={'sess-done'},
                undrained_out=undrained, scan_status_out=scan_st,
            )
        self.assertEqual(frames_err, [])
        self.assertFalse(scan_st['dir_ok'])
        self.assertIn('sess-done', undrained)

        with store.transaction() as tx:
            cb, cr = tx._repo.load('conversations', conv['conversation_id'])
            tx._repo.save('conversations', conv['conversation_id'], {**cb, 'task_id': tid_stream}, cr)
        sub = _StreamSubscriptionState()
        orig_scandir = os.scandir
        fail_once = [True]

        def _flaky_scandir(p):
            if fail_once[0] and str(p).endswith('/streams'):
                fail_once[0] = False
                raise OSError(errno.EMFILE, 'Too many open files')
            return orig_scandir(p)

        with mock.patch('plumb.persistence.session_runtime.os.scandir', side_effect=_flaky_scandir):
            b0 = svc.poll_updates(conv['conversation_id'], None, wake_reason='initial', _sub_state=sub)
        self.assertTrue(sub.dir_scan_pending)
        self.assertEqual(len(b0.research_frames), 0)
        # Even on wake_reason='stream_frame' with repo unchanged, dir_scan_pending forces rescan and recovers final frame!
        b1 = svc.poll_updates(conv['conversation_id'], b0.cursor, wake_reason='stream_frame', _sub_state=sub)
        self.assertFalse(sub.dir_scan_pending)
        self.assertEqual(len(b1.research_frames), 1)
        self.assertEqual(b1.research_frames[0]['text'], 'final frame payload')

        # 4) P3-#16 + H-WF-3 + Frame-1 /lang en proposal + 80-col/52-col card button highlight preservation:
        tid_wo = 'task-wo-count'
        self._seed_task_with_budget(store, tid_wo, status=statuses.PAUSED)
        store.create_work_order(WorkOrder('wo-ready', tid_wo, 'g1', ('ok',), 'vuln_code_exec', status=statuses.PENDING))
        store.create_work_order(WorkOrder('wo-retry', tid_wo, 'g2', ('ok',), 'vuln_code_exec', status=statuses.PENDING, waiting_for='storage_retry', wait_reason='db busy'))
        store.create_work_order(WorkOrder('wo-labwait', tid_wo, 'g3', ('ok',), 'dynamic_prober', status=statuses.PAUSED, waiting_for='lab_cleanup', wait_reason='cleanup wait'))

        st_view = svc.status(tid_wo)
        work_ax = st_view['progress_axes']['work']
        self.assertEqual(work_ax['pending_work_orders'], 1)
        self.assertEqual(work_ax['waiting_work_orders'], 2)

        # When no lab blockers remain, _requeue_paused restores wo-labwait to PENDING (not WAITING) and clears stale waiting_for!
        with store.transaction() as tx:
            _requeue_paused(tx, tid_wo)
        requeued_lab = store.load_work_order('wo-labwait').record
        self.assertEqual(requeued_lab.status, statuses.PENDING)
        self.assertEqual(requeued_lab.waiting_for, '')

        # Frame-1 /lang en proposal relocalization leaves zero CJK residue and 80/52-col buttons keep styles!
        set_lang('zh')
        prop_zh = build_proposal_card(
            card_id='prop-1', action_name='continue', summary_text='', proposal_reason='', metadata={'action': 'continue'},
        )
        set_lang('en')
        prop_en = localize_pending_card(prop_zh)
        self.assertEqual(prop_en.summary, 'Continue Research')
        deck = CardDeckController()
        deck.sync_cards((prop_zh,))
        for cols in (80, 52):
            lines = render_card_deck_lines(deck, build_research_view_model(ctrl), width=cols)
            styles = {st for row in lines for st, txt in row if 'Confirm' in txt or 'Not Now' in txt}
            self.assertIn('class:work.active', styles)
            self.assertIn('class:state.danger', styles)

    def test_round1_rd_and_wf_review_blockers(self):
        """Regression guard for Round-1 R&D + Workflow + UX blockers (RD-1..4, WF-1..2, UX-1/3a/4a)."""
        svc = self._new_stack('r1_rd_wf')
        store = svc._store

        # 1) BLOCKER-RD-FINAL-1 + BLOCKER-UX-3a:
        # (a) Orphaned RUNNING task with settlement_busy receipt MUST hit takeover() & invalidate service_ready=False!
        tid_orphan = 'task-orphan-busy'
        self._seed_task_with_budget(store, tid_orphan, status=statuses.RUNNING)
        with store.transaction() as tx:
            tx._repo.save(
                'lab_authorizations',
                tid_orphan,
                {'task_id': tid_orphan, 'node': {'node_id': 'n1'}},
                0,
            )
            init_state = init_env_state(tx, svc._ids, tid_orphan)
            tx._repo.save(
                ENV_COLLECTION,
                tid_orphan,
                {
                    **init_state,
                    'stage': 'readiness',
                    'status': 'ready',
                    'service_ready': True,
                    'needs_reverify': False,
                },
                tx._repo.load(ENV_COLLECTION, tid_orphan)[1],
            )
            tx.create_work_order(
                WorkOrder(
                    'wo-orp',
                    tid_orphan,
                    'g',
                    ('ok',),
                    'dynamic_prober',
                    status=statuses.RUNNING,
                    effective_tags=('environment_changing',),
                )
            )
            tx.create_session(
                Session('sess-orp', 'wo-orp', tid_orphan, 'expert', statuses.SESSION_RUNNING, lease_expires_at=0.0)
            )
        rt_orp = SessionRuntime(svc._evidence, tid_orphan, 'sess-orp')
        rt_orp.append({
            'phase': 'settlement_busy',
            'outcome': 'failed',
            'error_message': 'transient error',
            'cleanup_confirmed': True,
            'elapsed_s': 0.5,
        })
        rt_orp.append({'phase': 'finished', 'cleanup_confirmed': True})

        svc.continue_task(tid_orphan)
        env_after = environment_for(store, tid_orphan)
        self.assertFalse(env_after.get('service_ready'))
        self.assertTrue(env_after.get('needs_reverify'))

        # (b) COMPLETED task with pending settlement_busy receipt when write lock stays busy raises honest lock-busy error!
        tid_comp = 'task-comp-busy'
        self._seed_task_with_budget(store, tid_comp, status=statuses.COMPLETED)
        store.create_work_order(WorkOrder('wo-comp', tid_comp, 'g', ('ok',), 'vuln_code_exec', status=statuses.COMPLETED))
        store.create_session(Session('sess-comp', 'wo-comp', tid_comp, 'expert', statuses.SESSION_RUNNING))
        rt_comp = SessionRuntime(svc._evidence, tid_comp, 'sess-comp')
        rt_comp.append({
            'phase': 'settlement_busy',
            'outcome': 'completed',
            'cleanup_confirmed': True,
            'elapsed_s': 0.2,
            'usage': UsageRecord(10, 5, 0, 15, 0.01).as_dict(),
        })
        with mock.patch(
            'plumb.kernel.attempt_execution.reconcile_settlement_busy_sessions',
            side_effect=RepositoryBusy('sqlite write lock held'),
        ):
            with self.assertRaises(ValueError) as ctx_busy:
                svc.continue_task(tid_comp)
        err_msg = str(ctx_busy.exception)
        self.assertTrue('写锁' in err_msg or 'write lock' in err_msg, msg=err_msg)

        # 2) BLOCKER-RD-FINAL-2 & BLOCKER-RD-FINAL-3:
        # (a) _recover_session on already-settled SESSION_BLOCKED with unconfirmed cleanup returns cleanup_confirmed=False
        tid_rec = 'task-rec-guard'
        self._seed_task_with_budget(store, tid_rec, status=statuses.RUNNING)
        store.create_work_order(WorkOrder('wo-rec', tid_rec, 'g', ('ok',), 'dynamic_prober', status=statuses.BLOCKED))
        sess_blocked = Session('sess-blocked-unclean', 'wo-rec', tid_rec, 'expert', statuses.SESSION_BLOCKED)
        store.create_session(sess_blocked)
        store._repo.save(
            'lab_operations',
            'op-unclean',
            {'operation_id': 'op-unclean', 'task_id': tid_rec, 'session_id': 'sess-blocked-unclean', 'cleanup_confirmed': False},
            0,
        )
        rec_receipt = _recover_session(
            store, svc._evidence, sess_blocked, {'cleanup_confirmed': True}, True, 3, 100.0,
            ids=svc._ids, pre_fence_status=statuses.RUNNING, resume=False,
        )
        self.assertFalse(rec_receipt['cleanup_confirmed'])

        # (b) Multi-source _extract_receipt_group_snapshots vetoes immediately if any unconfirmed source has empty snapshot []
        has_snap, snap_ok, snap_ids = _extract_receipt_group_snapshots([
            [{'unconfirmed_external_ops_at_receipt': ['lab_operations:op-1']}],
            [{'unconfirmed_external_ops_at_receipt': []}],
        ])
        self.assertTrue(has_snap)
        self.assertFalse(snap_ok)
        self.assertEqual(snap_ids, [])

        # Even if op-1 is later confirmed, an empty/untracked result snapshot keeps session_cleanup_confirmed_with_store False
        store.create_session(Session('sess-multi-src', 'wo-rec', tid_rec, 'expert', statuses.SESSION_RUNNING))
        store._repo.save(
            'lab_operations',
            'op-multi-1',
            {'operation_id': 'op-multi-1', 'task_id': tid_rec, 'session_id': 'sess-multi-src', 'cleanup_confirmed': True},
            0,
        )
        rt_multi = SessionRuntime(svc._evidence, tid_rec, 'sess-multi-src')
        rt_multi.append({
            'phase': 'result',
            'cleanup_confirmed': False,
            'unconfirmed_external_ops_at_receipt': [],
            'untracked_cleanup_fault': True,
        })
        rt_multi.append({
            'phase': 'settlement_busy',
            'outcome': 'failed',
            'cleanup_confirmed': False,
            'unconfirmed_external_ops_at_receipt': ['lab_operations:op-multi-1'],
        })
        self.assertFalse(session_cleanup_confirmed_with_store(store, svc._evidence, tid_rec, 'sess-multi-src'))

        # (c) settle_deferred_busy_session with cleanup_confirmed_override=True still enforces _has_uncleaned_session_external_ops
        store.create_session(Session('sess-override-guard', 'wo-rec', tid_rec, 'expert', statuses.SESSION_RUNNING))
        store._repo.save(
            'lab_operations',
            'op-still-dirty',
            {'operation_id': 'op-still-dirty', 'task_id': tid_rec, 'session_id': 'sess-override-guard', 'cleanup_confirmed': False},
            0,
        )
        rt_ov = SessionRuntime(svc._evidence, tid_rec, 'sess-override-guard')
        busy_ov = {
            'phase': 'settlement_busy',
            'outcome': 'failed',
            'error_message': 'lab timeout',
            'cleanup_confirmed': False,
            'elapsed_s': 1.0,
        }
        rt_ov.append(busy_ov)
        ov_outcome = settle_deferred_busy_session(
            store,
            svc._evidence,
            session_id='sess-override-guard',
            runtime=rt_ov,
            busy_receipt=busy_ov,
            now=110.0,
            ids=svc._ids,
            cleanup_confirmed_override=True,
            effective_task_status=statuses.RUNNING,
            confirm_recovery=True,
        )
        self.assertIsNotNone(ov_outcome)
        self.assertFalse(ov_outcome['cleanup_confirmed'])

        # 3) BLOCKER-RD-FINAL-4: LeaseManager.reap & recover_task replay input_submitted + input_steer-2 (supervision & user msg)!
        for mode, sid_inp in (('reap', 'sess-inp-reap'), ('recover', 'sess-inp-rec')):
            tid_inp = f'task-inp-{mode}'
            self._seed_task_with_budget(store, tid_inp, status=statuses.RUNNING)
            wo_id = f'wo-inp-{mode}'
            ag_id = f'ag-inp-{mode}'
            m1_id = f'msg-{mode}-1'
            m2_id = f'msg-{mode}-2'
            store.create_work_order(WorkOrder(wo_id, tid_inp, 'g', ('ok',), 'vuln_code_exec', status=statuses.RUNNING))
            store._repo.save(
                'agents',
                ag_id,
                {
                    'agent_id': ag_id,
                    'task_id': tid_inp,
                    'expert_id': 'vuln_code_exec',
                    'role': 'expert',
                    'status': 'running',
                    'active_session_id': sid_inp,
                    'thread_id': None,
                    'turn_id': None,
                },
                0,
            )
            store.create_session(
                Session(sid_inp, wo_id, tid_inp, 'expert', statuses.SESSION_RUNNING, agent_id=ag_id, lease_expires_at=0.0)
            )
            store._repo.save(
                'conversation_messages',
                m1_id,
                {'message_id': m1_id, 'task_id': tid_inp, 'role': 'user', 'agent_id': ag_id, 'status': 'queued', 'text': 'hi 1'},
                0,
            )
            store._repo.save(
                'conversation_messages',
                m2_id,
                {'message_id': m2_id, 'task_id': tid_inp, 'role': 'user', 'agent_id': ag_id, 'status': 'queued', 'text': 'hi 2'},
                0,
            )
            req_id = request_phase_report(store, svc._ids, tid_inp, sid_inp, wo_id, 10.0)
            self.assertIsNotNone(req_id)

            sinp = SessionInput(store, svc._evidence, tid_inp, sid_inp, ids=svc._ids, clock=self.clock)
            # Simulate DB write busy during live execution so receipts exist ONLY in SessionRuntime blobs!
            with mock.patch('plumb.persistence.write_gate.run_settlement_write', side_effect=RepositoryBusy('busy')), \
                 mock.patch('plumb.kernel.session_input.deliver_messages', side_effect=RepositoryBusy('busy')), \
                 mock.patch('plumb.kernel.session_input.bind_runtime', side_effect=RepositoryBusy('busy')):
                sinp.publish({'phase': 'thread', 'thread_id': 'thr-live'})
                sinp.publish({'phase': 'turn', 'turn_id': 'turn-live'})
                sinp.publish({'phase': 'input_submitted'})
                send_ref = sinp.publish({
                    'phase': 'input_steer',
                    'event': 'sending',
                    'message_id': f'supervision:{req_id}',
                    'thread_id': 'thr-live',
                    'turn_id': 'turn-live',
                })
                # Second steer becomes phase='input_steer-2' on disk!
                sinp.publish({
                    'phase': 'input_steer',
                    'event': 'acknowledged',
                    'message_id': f'supervision:{req_id}',
                    'attempt_id': send_ref.id,
                    'thread_id': 'thr-live',
                    'turn_id': 'turn-live',
                    'ack_turn_id': 'turn-live',
                })
                sinp.publish({
                    'phase': 'input_steer',
                    'event': 'acknowledged',
                    'message_id': m2_id,
                    'thread_id': 'thr-live',
                    'turn_id': 'turn-live',
                    'ack_turn_id': 'turn-live',
                })
            SessionRuntime(svc._evidence, tid_inp, sid_inp).append({'phase': 'finished', 'cleanup_confirmed': True})

            self.assertEqual(store._repo.load('conversation_messages', m1_id)[0]['status'], 'queued')
            self.assertEqual(store._repo.load('conversation_messages', m2_id)[0]['status'], 'queued')
            self.assertEqual(store._repo.load(SUPERVISION_REQUESTS, req_id)[0]['status'], 'queued')

            if mode == 'reap':
                LeaseManager(store, self.clock, evidence=svc._evidence, ids=svc._ids, metering=True).reap(tid_inp)
            else:
                recover_task(
                    store=store, evidence=svc._evidence, ids=svc._ids, task_id=tid_inp,
                    resume=False, clock=self.clock,
                )

            self.assertEqual(store._repo.load('conversation_messages', m1_id)[0]['status'], 'delivered')
            self.assertEqual(store._repo.load('conversation_messages', m2_id)[0]['status'], 'delivered')
            self.assertEqual(store._repo.load(SUPERVISION_REQUESTS, req_id)[0]['status'], 'delivered')
            self.assertEqual(store._repo.load('agents', ag_id)[0]['thread_id'], 'thr-live')

        # 4) BLOCKER-WF-FINAL-1: Lead settlement_busy reconciliation preserves 3-attempt retry budget & takeover(resume=True) unblocks planning!
        tid_lead = 'task-lead-reconcile'
        self._seed_task_with_budget(store, tid_lead, status=statuses.RUNNING)
        store.create_session(Session('lead-s1', '', tid_lead, 'lead', statuses.SESSION_RUNNING))
        rt_lead = SessionRuntime(svc._evidence, tid_lead, 'lead-s1')
        rt_lead.append({'phase': 'finished', 'cleanup_confirmed': True})
        rt_lead.append({
            'phase': 'settlement_busy',
            'outcome': 'failed',
            'error_message': 'upstream 502 bad gateway',
            'cleanup_confirmed': True,
            'elapsed_s': 0.4,
        })
        from plumb.workflow.conductor.planning_status import blocked_problem, record_problem

        svc._conductor._reconcile_planning_sessions(tid_lead)
        self.assertIsNone(blocked_problem(store, tid_lead))
        self.assertIn(tid_lead, svc._conductor._reconciled_lead_fault_tasks)

        # And if a task was paused/fenced with blocked planning_status, takeover(resume=True) re-arms planning!
        with store.transaction() as tx:
            record_problem(
                tx, svc._ids, tid_lead, 'lead-s1',
                'repository write lock busy', self.clock.now(), kind='repository_busy',
            )
        self.assertIsNotNone(blocked_problem(store, tid_lead))
        svc.takeover(tid_lead, resume=True, enqueue_resume=False)
        self.assertIsNone(blocked_problem(store, tid_lead))

        # 5) BLOCKER-WF-FINAL-2 + BLOCKER-UX-1 + BLOCKER-UX-4a:
        # Store-only _quota_blocked stays True when configured_provider_id='provider-a', unset env falls back to 'default',
        # and explicit_resume after provider switch preserves BOTH old provider-a and unattributed provider-b circuits!
        svc_q = self._new_stack('r1_quota_cfg', provider_id='provider-a')
        store_q = svc_q._store
        now_q = self.clock.now()
        self._seed_task_with_budget(store_q, 'task-qa', status=statuses.RUNNING)
        record_quota_exhaustion(
            store_q, 'provider-b', now=now_q, until=now_q + 3600.0,
            reason='HTTP 429 insufficient_quota', source_task_id='',
        )
        svc_q._conductor._check_and_pause_on_quota_exhaustion(
            'task-qa', reason='HTTP 429 insufficient_quota: daily limit',
        )
        fail_qa = {'task_id': 'task-qa', 'reason': 'HTTP 429 insufficient_quota: daily limit'}
        self.assertTrue(_quota_blocked(store_q, fail_qa, now_q, explicit_resume=False))
        self.assertTrue(task_has_explicit_provider_context(store_q, 'task-qa'))

        # Switch task-qa via workspace plumb.json to provider-d and explicitly reconcile -> provider-a AND provider-b stay intact!
        (self.root / 'r1_quota_cfg' / 'plumb.json').write_text(
            json.dumps({'models': {'default': 'provider-d'}}), encoding='utf-8',
        )
        self.assertFalse(_quota_blocked(store_q, fail_qa, now_q, explicit_resume=False))
        _reconcile_quota_circuits(
            store_q, 'task-qa', now_q, explicit_resume=True, configured_provider_id='provider-a',
        )
        self.assertIsNotNone(quota_circuit_status(store_q, 'provider-a', now_q))
        self.assertIsNotNone(quota_circuit_status(store_q, 'provider-b', now_q))

        # Unsetting PLUMB_CODEX_PROVIDER after an env-driven quota pause falls back to 'default'
        (self.root / 'r1_quota_cfg' / 'plumb.json').unlink()
        svc_env = self._new_stack('r1_quota_env')
        self._seed_task_with_budget(svc_env._store, 'task-env', status=statuses.RUNNING)
        with mock.patch.dict(os.environ, {'PLUMB_CODEX_PROVIDER': 'env-prov'}, clear=False):
            svc_env._conductor._check_and_pause_on_quota_exhaustion(
                'task-env', reason='HTTP 429 insufficient_quota',
            )
            self.assertEqual(resolve_task_provider_id(svc_env._store, 'task-env'), 'env-prov')
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('PLUMB_CODEX_PROVIDER', None)
            self.assertEqual(resolve_task_provider_id(svc_env._store, 'task-env'), 'default')

    def test_round1_tui_and_ux_review_blockers(self):
        """Regression guard for Round-1 TUI + UX blockers (TUI-1..3, UX-2/3b/4b/5)."""
        svc = self._new_stack('r1_tui_ux')
        store = svc._store
        ws = self.root / 'ws_r1_tui'
        ws.mkdir(parents=True, exist_ok=True)
        saved_settings = {}
        terminal = SimpleNamespace(
            _service=lambda: svc,
            args=SimpleNamespace(workspace=str(ws), product='prod-demo', workflow_profile=''),
            settings=TerminalSettings(scope=f'local:{ws}', read_roots=(str(ws),)),
            save_settings=lambda data: saved_settings.update(data),
            profile=str(ws / 'profile.json'),
            task_id='task-tui-1',
        )
        ctrl = ChatController(terminal)
        self._seed_task_with_budget(store, 'task-tui-1', status=statuses.RUNNING)
        conv = svc.new_conversation(title='tui r1')
        with store.transaction() as tx:
            cb, cr = tx._repo.load('conversations', conv['conversation_id'])
            tx._repo.save('conversations', conv['conversation_id'], {**cb, 'task_id': 'task-tui-1'}, cr)
        ctrl._open(svc.open_conversation(conv['conversation_id']))

        # 1) BLOCKER-TUI-FINAL-1: hydrate_agent_streams EMFILE preserves has_unhydrated_streams=True while throttling Inspector preload for 1.0s!
        insp = InspectorDrawerState(ctrl)
        insp.open = True
        insp.section = 'experts'
        insp.selected_agent_id = 'ag-1'
        ctrl._unhydrated_agent_sessions = {'ag-1': {'sess-h1'}}
        ctrl._hydrate_retry_after = 0.0
        self.assertTrue(ctrl.has_unhydrated_streams('ag-1'))
        self.assertEqual(insp.needs_background_load(), ('hydrate_expert', 'task-tui-1', 'ag-1'))
        with mock.patch.object(svc, 'stream', side_effect=OSError(errno.EMFILE, 'Too many open files')):
            self.assertFalse(ctrl.hydrate_agent_streams('ag-1', expected_task_id='task-tui-1'))
        self.assertGreater(ctrl._hydrate_retry_after, time.monotonic())
        self.assertTrue(ctrl.has_unhydrated_streams('ag-1'))
        self.assertIsNone(insp.needs_background_load())
        ctrl._hydrate_retry_after = 0.0
        self.assertEqual(insp.needs_background_load(), ('hydrate_expert', 'task-tui-1', 'ag-1'))

        # 2) BLOCKER-TUI-FINAL-2 + BLOCKER-UX-3b:
        # conversation_runner._finished stays False while _pending_run_finish or _settlement_reconcile_needed is active,
        # and ChatController.poll() triggers _reconcile_pending_settlements_locked!
        ctrl.conversation = {**ctrl.conversation, 'response_status': 'completed', 'pending_reply': False}
        ctrl._pending_run_finish = {'task_id': 'task-tui-1', 'error': None, 'stopped': False}
        self.assertFalse(runner_finished(ctrl))
        ctrl._pending_run_finish = None
        ctrl._settlement_reconcile_needed = True
        self.assertFalse(runner_finished(ctrl))
        ctrl._settlement_reconcile_needed = False
        self.assertTrue(runner_finished(ctrl))

        reconcile_calls = []
        ctrl._settlement_reconcile_needed = True
        ctrl._settlement_reconcile_next_at = 0.0
        with mock.patch.object(
            ctrl, '_reconcile_pending_settlements_locked',
            side_effect=lambda *a, **kw: reconcile_calls.append(True),
        ):
            ctrl.poll()
        self.assertEqual(len(reconcile_calls), 1)

        # 3) BLOCKER-TUI-FINAL-3 + BLOCKER-UX-5: 'settlement_busy_pending' labels & Tier-3 SwarmSlotScheduler visibility!
        set_lang('zh')
        self.assertEqual(status_label('settlement_busy_pending'), '收尾回执待落库')
        self.assertEqual(EXPERT_STATUS_LABELS.get('settlement_busy_pending'), '收尾回执待落库')
        set_lang('en')
        self.assertEqual(status_label('settlement_busy_pending'), 'Receipt Pending')
        self.assertEqual(EXPERT_STATUS_LABELS_EN.get('settlement_busy_pending'), 'Receipt Pending')

        sched = SwarmSlotScheduler()
        slots, _active, _extra = sched.schedule(
            [{
                'agent_id': 'ag-busy',
                'expert_id': 'vuln_code_exec',
                'name': 'vuln_code_exec',
                'status': 'settlement_busy_pending',
                'work_order_id': 'wo-1',
            }],
            now=50.0,
        )
        self.assertEqual(len(slots), 1)
        self.assertEqual(slots[0].tier, 3)

        # 4) BLOCKER-UX-2 & BLOCKER-UX-4b:
        # All newly registered kernel wait reasons translate to English with zero CJK residue, and save_onboard_scope bumps _cards_version!
        wait_reasons_zh = (
            '输入或运行环境已变化，需重新取得对应观测。',
            '等待 Lead 处理新消息；现有专家继续，未解决的输入可重试或忽略。',
            '等待目标服务通过实际就绪检查，再开始动态研究。',
            '等待材料准备完成并确认文件可读取，再开始静态研究。',
            '等待材料准备完成，再制定安装或复用方案。',
            '等待当前材料重新读取并确认可用，再继续环境准备或安装。',
            '等待安装或复用方案补齐运行方式、产品要求与环境兼容性检查，再执行部署准备。',
            '等待兼容性准备与实际环境观测确认，再执行安装或复用方案。',
            '等待独立专家核验本次准出条件。',
            '等待环境重新通过实际就绪检查。',
            '上游材料已接纳，等待宿主装配所需制品后继续原工单。',
            '前置事实已取得，待宿主装配结果后继续原工单。',
        )
        for zh_text in wait_reasons_zh:
            en_text = translate_system_text(zh_text, lang='en')
            self.assertTrue(en_text and en_text != zh_text, msg=zh_text)
            self.assertFalse(any(0x4E00 <= ord(ch) <= 0x9FFF for ch in en_text), msg=en_text)

        v_before = ctrl._cards_version
        ctrl.save_onboard_scope(str(ws))
        self.assertGreater(ctrl._cards_version, v_before)


if __name__ == '__main__':
    unittest.main()

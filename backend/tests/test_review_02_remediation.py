"""End-to-end adversarial regression suite for review_02.md (8cc928f) Findings #1-#12 + H01-H19."""

from __future__ import annotations

import csv
import errno
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from plumb.cli import main as cli_main
from plumb.cli.conversation_runner import run_conversation_prompt
from plumb.cli.i18n import restore_lang_state, set_lang, snapshot_lang_state
from plumb.cli.terminal import Terminal
from plumb.cli.terminal_chat import ChatController
from plumb.contracts.budget import Budget
from plumb.contracts.environment import COLLECTION as ENV_COLLECTION
from plumb.contracts.executor import SessionResult, UsageRecord
from plumb.contracts.io_registry import PortType
from plumb.contracts.scheduling import SchedulingPolicy
from plumb.executor.base import ExecutorError
from plumb.kernel import statuses
from plumb.kernel.ledger import BudgetLedger
from plumb.kernel.attempt_execution import (
    reconcile_settlement_busy_sessions,
    session_cleanup_confirmed_with_store,
)
from plumb.kernel.port_bus import PACKET_ACCEPTED, list_packets
from plumb.kernel.port_publication import (
    defer_port_disk_exports,
    publish_delivery_ports_and_ledger,
    reconcile_deferred_port_publications,
)
from plumb.kernel.product_material_index import (
    _write_validated_vulnerability_registry_context,
    publish_product_material_index_document,
    read_product_material_index,
)
from plumb.kernel.records import Session, Task, WorkOrder
from plumb.kernel.runtime_failures import execution_failures, record_failure, retry_state
from plumb.kernel.session_input import SessionInput, reconcile_submitted_session_inputs
from plumb.kernel.validated_vulnerability_registry import (
    DYNAMIC_VERIFICATION_COLUMNS,
    REGISTRY_COLLECTION,
    read_validated_vulnerability_registry,
    registry_path,
)
from plumb.persistence.conversation_messages import pending_messages
from plumb.persistence.dialogue_runtime import stream_frames as dialogue_stream_frames
from plumb.persistence.environment_state import initialize as init_env_state
from plumb.persistence.provider_cooldown import (
    COLLECTION as COOLDOWN_COLLECTION,
    quota_circuit_status,
    record_cooldown,
    record_quota_exhaustion,
)
from plumb.persistence.session_runtime import SessionRuntime, _evict_legacy_dir_cache, stream_frames
from plumb.persistence.supervision import (
    REPORTS as SUPERVISION_REPORTS,
    REQUESTS as SUPERVISION_REQUESTS,
    request_phase_report,
)
from plumb.persistence.write_gate import RepositoryBusy
from plumb.service.facade import build_service
from plumb.workflow.report_cleanup import recorded_cleanup

_CJK_RE = re.compile(r'[\u4e00-\u9fff]')


def _minimal_mount(stub_dir: Path):
    stub_dir.mkdir(parents=True, exist_ok=True)
    (stub_dir / 'AGENTS.md').write_text('# Stub Expert\n', encoding='utf-8')
    (stub_dir / 'MANIFEST.json').write_text('{"must_read": []}', encoding='utf-8')
    path_str = str(stub_dir)
    experts = (
        ('conductor', 'lead'),
        ('vuln_code_exec', 'expert'),
        ('dynamic_prober', 'expert'),
        ('chain_analyst', 'expert'),
        ('surface_mapper', 'expert'),
    )

    def _loader(product_id: str = '') -> dict:
        _ = product_id
        return {
            'experts': [
                {
                    'expert_id': eid,
                    'role': role,
                    'path': path_str,
                    'tools': [],
                    'must_read': [],
                    'policy': {'budget': {'max_rounds': 10}},
                }
                for eid, role in experts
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
        if getattr(request, 'role', '') == 'dialogue':
            return SessionResult(
                task_id=request.task_id,
                output={'reply': 'Acknowledged.', 'inputs': []},
                final_text='Acknowledged.',
                usage=UsageRecord(input_tokens=4, output_tokens=4, complete=True),
            )
        return SessionResult(
            task_id=request.task_id,
            output={'progress_narrative': 'done', 'next_work_orders': [], 'stop_recommendation': True},
            usage=UsageRecord(input_tokens=5, output_tokens=5, complete=True),
        )


def _create_task_with_budget(store, task: Task) -> None:
    store.create_task(task)
    store.save_budget(task.task_id, BudgetLedger(Budget(unlimited=True)).as_dict(), 0)


def _bind_conversation_task(svc, conversation_id: str, task_id: str, **extra) -> None:
    svc.bind_conversation(conversation_id, task_id)
    if extra:
        c_doc, c_rev = svc._store._repo.load('conversations', conversation_id)
        svc._store._repo.save('conversations', conversation_id, {**c_doc, **extra}, c_rev)


def _terminal_args(ws: Path) -> SimpleNamespace:
    return SimpleNamespace(
        workspace=str(ws),
        product='prod-demo',
        contract=None,
        read_root=[str(ws)],
        scope='authorized',
        mode='simulation_only',
        workflow_profile=None,
        executor_transport='exec',
    )


def _seed_accepted_dynamic_delivery(store, evidence, *, task_id: str, wo_id: str, del_id: str, point_id: str):
    """Create one valid accepted dynamic_prober work order + delivery + evidence artifacts."""
    wo = WorkOrder(
        wo_id, task_id, f'probe {point_id}', ('verified',), 'dynamic_prober',
        operation='research', status=statuses.COMPLETED, attempts=1,
    )
    if store.load_work_order(wo_id) is None:
        store.create_work_order(wo)
    runlog_rel = f'verdicts/vuln_route_bypass/{point_id}/runlog.json'
    runlog_ref = f'ar-runlog-{del_id}'
    verdict_ref = f'ar-verdict-{del_id}'
    collector_ref = f'ar-collector-{del_id}'
    evidence.put(
        task_id,
        runlog_ref,
        json.dumps({
            'target_ref': 'http://127.0.0.1:18900',
            'environment_fingerprint': {'instance_id': 'lab-fixture-1'},
            'route_bypass_verification': {'schema': 'route-bypass/v1', 'scope_of_verdict': 'vulnerability_point'},
        }).encode('utf-8'),
        kind='artifact',
    )
    row = {
        'source_expert_id': 'vuln_route_bypass',
        'point_id': point_id,
        'verdict': 'exists',
        'marker': f'marker-{point_id}',
        'exit_code': '0',
        'exploit_path': f'verdicts/{point_id}/exploit.py',
        'verdict_path': f'verdicts/{point_id}/verdict.md',
        'runlog_path': runlog_rel,
        'evidence_refs': '["obs-1"]',
        'notes': 'verified',
    }
    buf = io.StringIO(newline='')
    writer = csv.DictWriter(buf, fieldnames=DYNAMIC_VERIFICATION_COLUMNS, lineterminator='\n')
    writer.writeheader()
    writer.writerow(row)
    csv_bytes = buf.getvalue().encode('utf-8')
    evidence.put(task_id, verdict_ref, csv_bytes, kind='artifact')
    evidence.put(task_id, collector_ref, csv_bytes, kind='artifact')
    artifacts = [
        {'relative_path': 'verdict_index.csv', 'artifact_ref': verdict_ref},
        {'relative_path': 'collector_input.csv', 'artifact_ref': collector_ref},
        {'relative_path': runlog_rel, 'artifact_ref': runlog_ref},
    ]
    store.append_delivery(del_id, {
        'delivery_id': del_id,
        'session_id': f'sess-{del_id}',
        'work_order_id': wo_id,
        'attempt': 1,
        'disposition': 'accepted',
        'reason': 'accepted',
        'output': {},
        'artifacts': artifacts,
    })
    return wo, artifacts


class Review02RemediationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._prev_lang = snapshot_lang_state()
        self._prev_provider_env = os.environ.get('PLUMB_CODEX_PROVIDER')
        os.environ.pop('PLUMB_CODEX_PROVIDER', None)
        set_lang('en')

    def tearDown(self):
        if self._prev_provider_env is None:
            os.environ.pop('PLUMB_CODEX_PROVIDER', None)
        else:
            os.environ['PLUMB_CODEX_PROVIDER'] = self._prev_provider_env
        restore_lang_state(self._prev_lang)
        for p in self.root.rglob('*'):
            try:
                if not p.is_symlink():
                    os.chmod(p, 0o700 if p.is_dir() else 0o600)
            except OSError:
                pass
        self._tmp.cleanup()

    def _new_stack(self, name: str, *, executor=None, provider_id: str = 'default', workspace: Path | None = None):
        ws = workspace or (self.root / name)
        ws.mkdir(parents=True, exist_ok=True)
        exec_impl = executor or _ScriptedExecutor()
        svc = build_service(
            db_path=ws / 'plumb.db',
            evidence_root=ws / 'evidence',
            product_id='prod-demo',
            executor=exec_impl,
            mount=_minimal_mount(self.root / f'{name}-kb'),
        )
        if provider_id != 'default':
            svc._kernel.scheduling = SchedulingPolicy(4, 4, 4, provider_id)
            svc._scheduler.scheduling = svc._kernel.scheduling
        self.addCleanup(svc.shutdown_worker)
        return svc, ws

    # ------------------------------------------------------------------
    # Stage 1: Findings #1 & #2 + H01..H06
    # ------------------------------------------------------------------
    def test_01_repeated_takeover_and_reap_preserve_unconfirmed_failure_across_all_ledgers(self):
        svc, _ws = self._new_stack('f01')
        store, evidence, ids = svc._store, svc._evidence, svc._ids
        tid, wo_id, sid = 'task-f01', 'wo-f01', 'sess-f01'

        _create_task_with_budget(
            store, Task(tid, 'prod-demo', 'audit cleanup', 'authorized', 'simulation_only', status=statuses.RUNNING),
        )
        init_env_state(store, ids, tid)
        store._repo.save(
            ENV_COLLECTION,
            tid,
            {
                **store._repo.load(ENV_COLLECTION, tid)[0],
                'stage': 'readiness',
                'status': 'ready',
                'service_ready': True,
                'needs_reverify': False,
            },
            store._repo.load(ENV_COLLECTION, tid)[1],
        )
        wo = WorkOrder(
            wo_id, tid, 'probe target', ('ok',), 'dynamic_prober',
            operation='research', status=statuses.RUNNING, attempts=1,
        )
        store.create_work_order(wo)
        sess = Session(
            session_id=sid,
            work_order_id=wo_id,
            task_id=tid,
            role='expert',
            status=statuses.SESSION_RUNNING,
            lease_owner='worker-old',
            lease_expires_at=1.0,
        )
        store.create_session(sess)

        # Exact Finding #1 trigger: local finished=True, snapshot-less runtime_failures.cleanup_confirmed=False,
        # no result, no settlement_busy, and no resource records.
        rt = SessionRuntime(evidence, tid, sid)
        rt.append({'phase': 'finished', 'cleanup_confirmed': True})
        err = ExecutorError('remote cleanup dropped', cleanup_confirmed=False)
        record_failure(store, sess, err, 10.0)
        # Strip Layer-1 snapshot key to match pre-8cc928f legacy failure row.
        fail_doc, fail_rev = store._repo.load('runtime_failures', sid)
        fail_doc.pop('unconfirmed_external_ops_at_receipt', None)
        store._repo.save('runtime_failures', sid, fail_doc, fail_rev)

        # LeaseManager.reap MUST NOT release the session or confirm retry cleanup.
        reaped = svc._kernel._lease.reap(task_id=tid, evidence=evidence)
        self.assertEqual(reaped, [])
        self.assertEqual(store.load_session(sid).record.status, statuses.SESSION_RUNNING)
        self.assertFalse(bool((retry_state(store, tid, wo) or {}).get('recovery_cleanup_confirmed')))

        # Two consecutive takeovers with zero new evidence MUST BOTH remain unconfirmed across ALL ledgers.
        for call_idx in (1, 2):
            rec = svc.takeover(tid, resume=True, enqueue_resume=False)
            self.assertFalse(rec['cleanup_confirmed'], f'takeover #{call_idx} falsely confirmed')
            self.assertFalse(rec['resumed'], f'takeover #{call_idx} falsely resumed')
            self.assertIn(store.load_task(tid).record.status, (statuses.CANCELLING, statuses.PAUSING))
            self.assertEqual(store.load_session(sid).record.status, statuses.SESSION_RUNNING)
            self.assertFalse(bool((retry_state(store, tid, wo) or {}).get('recovery_cleanup_confirmed')))
            rec_events = store.list_events(tid, kinds=('recovery',))
            self.assertEqual(len(rec_events), call_idx)
            latest_ev = rec_events[-1]
            self.assertFalse(latest_ev['cleanup_confirmed'])
            matching_attempts = [a for a in latest_ev.get('attempts', ()) if a.get('session_id') == sid]
            self.assertEqual(len(matching_attempts), 1)
            self.assertFalse(matching_attempts[0]['cleanup_confirmed'])
            rep_clean = recorded_cleanup(store, evidence, tid)
            self.assertEqual(rep_clean['status'], 'unconfirmed')
            self.assertFalse(rep_clean['layers']['local_sessions']['cleanup_confirmed'])

        # Redline-4 check (H06): environment_state WAS invalidated on unconfirmed takeover.
        env_doc = store._repo.load(ENV_COLLECTION, tid)[0]
        self.assertFalse(env_doc['service_ready'])
        self.assertTrue(env_doc['needs_reverify'])

        # Also verify 2VL missing-key parity on runtime_failures (missing 'cleanup_confirmed' key == unconfirmed).
        no_key_doc, no_key_rev = store._repo.load('runtime_failures', sid)
        no_key_copy = dict(no_key_doc)
        no_key_copy.pop('cleanup_confirmed', None)
        store._repo.save('runtime_failures', sid, no_key_copy, no_key_rev)
        self.assertFalse(session_cleanup_confirmed_with_store(store, evidence, tid, sid))
        store._repo.save('runtime_failures', sid, no_key_doc, no_key_rev + 1)

        # Reopen before observing and cleaning the pending resource.
        svc, _ = self._new_stack('f01-restart', workspace=_ws)
        store, evidence = svc._store, svc._evidence
        store._repo.save('lab_operations', 'lab-f01', {
            'operation_id': 'lab-f01',
            'task_id': tid,
            'session_id': sid,
            'status': 'running',
            'cleanup_confirmed': False,
        }, 0)

        def _confirm_lab(_task_id):
            cur_lab, cur_rev = store._repo.load('lab_operations', 'lab-f01')
            body = json.dumps({**cur_lab, 'cleanup_confirmed': True, 'status': 'recovered'}).encode()
            ev = evidence.put(tid, 'lab-f01-recovery-1', body, kind='lab_recovery')
            store._repo.save('lab_operations', 'lab-f01', {
                **cur_lab,
                'status': 'recovered',
                'cleanup_confirmed': True,
                'receipt_evidence_id': ev.id,
            }, cur_rev)
            return {'cleanup_confirmed': True}

        svc._cleanup_resources = lambda t_id, recover=True: _confirm_lab(t_id)
        rec3 = svc.takeover(tid, resume=True, enqueue_resume=False)
        self.assertTrue(rec3['cleanup_confirmed'])
        self.assertTrue(rec3['resumed'])
        self.assertEqual(store.load_task(tid).record.status, statuses.RUNNING)
        self.assertEqual(store.load_session(sid).record.status, statuses.SESSION_BLOCKED)
        self.assertTrue(store._repo.load('runtime_failures', sid)[0].get('recovery_cleanup_confirmed'))
        self.assertFalse(store._repo.load('runtime_failures', sid)[0].get('cleanup_confirmed'))

        # C1 multi-attempt hazard: a subsequent Attempt 2 failure overwriting runtime_retry_state[work:wo-f01]
        # must NOT regress sess-f01 back to cleanup_pending!
        sess2 = Session(session_id='sess-f01-2', work_order_id=wo_id, task_id=tid, role='expert', status=statuses.SESSION_BLOCKED)
        store.create_session(sess2)
        SessionRuntime(evidence, tid, 'sess-f01-2').append({'phase': 'finished', 'cleanup_confirmed': True})
        record_failure(store, sess2, ExecutorError('attempt 2 transient', cleanup_confirmed=True), 20.0)
        failures_view = {r['session_id']: r for r in execution_failures(store, tid, now=25.0)}
        self.assertNotEqual(failures_view[sid]['retry_state'], 'cleanup_pending')
        self.assertTrue(failures_view[sid]['recovery_cleanup_confirmed'])

        # A later attempt must not invalidate the first session's durable cleanup proof.
        svc, _ = self._new_stack('f01-confirmed', workspace=_ws)
        store, evidence = svc._store, svc._evidence
        self.assertTrue(session_cleanup_confirmed_with_store(store, evidence, tid, sid))
        self.assertEqual(recorded_cleanup(store, evidence, tid)['status'], 'confirmed')
        rec4 = svc.takeover(tid, resume=True, enqueue_resume=False)
        self.assertTrue(rec4['cleanup_confirmed'])

    def test_02_cross_process_legacy_recovered_fallback_requires_strict_temporal_and_readable_proof(self):
        svc, ws = self._new_stack('f02')
        store, evidence = svc._store, svc._evidence
        tid = 'task-f02'
        _create_task_with_budget(
            store, Task(tid, 'prod-demo', 'legacy restart', 'authorized', 'simulation_only', status=statuses.CANCELLING),
        )

        def _seed_case(idx, *, write_result_blob, old_recovery_first, rec_ev_mode, late_fault=False):
            wo_id, sid, lab_id = f'wo-{idx}', f'sess-{idx}', f'lab-{idx}'
            wo = WorkOrder(wo_id, tid, f'case {idx}', ('ok',), 'dynamic_prober', status=statuses.BLOCKED, attempts=1)
            store.create_work_order(wo)
            sess = Session(session_id=sid, work_order_id=wo_id, task_id=tid, role='expert', status=statuses.SESSION_BLOCKED)
            store.create_session(sess)
            rt = SessionRuntime(evidence, tid, sid)
            rt.append({'phase': 'finished', 'cleanup_confirmed': True})

            rec_ev_id = ''
            receipt = json.dumps({
                'task_id': tid, 'session_id': sid, 'operation_id': lab_id, 'cleanup_confirmed': True,
            }).encode()
            if old_recovery_first and rec_ev_mode == 'valid':
                rec_ev_id = f'{lab_id}-recovery-old'
                evidence.put(tid, rec_ev_id, receipt, kind='lab_recovery')

            if write_result_blob:
                # Supply legacy bytes directly so the fixture never rewrites evidence.
                res_doc = {
                    'phase': 'result',
                    'usage': UsageRecord().as_dict(),
                    'elapsed_s': 1.0,
                    'stop_reason': 'executor_error',
                    'cleanup_confirmed': False,
                }
                evidence.put(tid, f'{sid}-process-result', json.dumps(res_doc).encode('utf-8'), kind='session_runtime')

            if not old_recovery_first and rec_ev_mode == 'valid':
                rec_ev_id = f'{lab_id}-recovery-new'
                evidence.put(tid, rec_ev_id, receipt, kind='lab_recovery')
            elif rec_ev_mode == 'missing_blob':
                rec_ev_id = f'{lab_id}-recovery-missing'

            if write_result_blob and rec_ev_mode == 'valid':
                # Set only fixture timestamps so even coarse filesystems model the intended ordering.
                recovery_time = 100 if old_recovery_first else 300
                os.utime(evidence.root / tid / f'{sid}-process-result.blob', (200, 200))
                os.utime(evidence.root / tid / f'{rec_ev_id}.blob', (recovery_time, recovery_time))

            store._repo.save('lab_operations', lab_id, {
                'operation_id': lab_id,
                'task_id': tid,
                'session_id': sid,
                'status': 'recovered',
                'cleanup_confirmed': True,
                'receipt_evidence_id': rec_ev_id,
            }, 0)
            if late_fault:
                record_failure(store, sess, ExecutorError('legacy fault', cleanup_confirmed=False), 10.0 + idx)
                f_doc, f_rev = store._repo.load('runtime_failures', sid)
                f_doc.pop('unconfirmed_external_ops_at_receipt', None)
                store._repo.save('runtime_failures', sid, f_doc, f_rev)
            return sid

        # Case 1: Only snapshot-less runtime_failures (no result/settlement_busy blob).
        sid_only_fail = _seed_case(1, write_result_blob=False, old_recovery_first=False, rec_ev_mode='valid',
                                   late_fault=True)
        # Case 2: Recovery blob older than unconfirmed result blob.
        sid_older_rec = _seed_case(2, write_result_blob=True, old_recovery_first=True, rec_ev_mode='valid')
        # Case 3a: Empty recovery receipt_evidence_id.
        sid_empty_ev = _seed_case(3, write_result_blob=True, old_recovery_first=False, rec_ev_mode='empty')
        # Case 3b: Missing/unreadable recovery blob on disk.
        sid_missing_ev = _seed_case(4, write_result_blob=True, old_recovery_first=False, rec_ev_mode='missing_blob')
        # Case 4: Valid newer recovery evidence blob written after the unconfirmed result blob.
        sid_valid_new = _seed_case(5, write_result_blob=True, old_recovery_first=False, rec_ev_mode='valid')
        # A subsequent fault invalidates that same ordering, including across a restart.
        sid_late_fault = _seed_case(6, write_result_blob=True, old_recovery_first=False, rec_ev_mode='valid',
                                    late_fault=True)
        self.assertFalse(session_cleanup_confirmed_with_store(store, evidence, tid, sid_late_fault))
        self.assertTrue(session_cleanup_confirmed_with_store(store, evidence, tid, sid_valid_new))

        # Reopen the same evidence directory and database without adding any receipts.
        restarted_svc = build_service(
            db_path=ws / 'plumb.db',
            evidence_root=ws / 'evidence',
            product_id='prod-demo',
            executor=_ScriptedExecutor(),
            mount=_minimal_mount(self.root / 'f02-kb-restart'),
        )
        self.addCleanup(restarted_svc.shutdown_worker)
        r_store, r_ev = restarted_svc._store, restarted_svc._evidence

        self.assertFalse(session_cleanup_confirmed_with_store(r_store, r_ev, tid, sid_only_fail))
        self.assertFalse(session_cleanup_confirmed_with_store(r_store, r_ev, tid, sid_older_rec))
        self.assertFalse(session_cleanup_confirmed_with_store(r_store, r_ev, tid, sid_empty_ev))
        self.assertFalse(session_cleanup_confirmed_with_store(r_store, r_ev, tid, sid_missing_ev))
        self.assertFalse(session_cleanup_confirmed_with_store(r_store, r_ev, tid, sid_late_fault))
        self.assertTrue(session_cleanup_confirmed_with_store(r_store, r_ev, tid, sid_valid_new))

        # Full takeover on restarted service stays blocked while Cases 1-3 exist.
        rec = restarted_svc.takeover(tid, resume=True, enqueue_resume=False)
        self.assertFalse(rec['cleanup_confirmed'])
        self.assertFalse(rec['resumed'])

    # ------------------------------------------------------------------
    # Stage 2: Findings #3, #4, #5 + H07..H11
    # ------------------------------------------------------------------
    def test_03_pre_vs_post_input_submitted_cancel_and_timeout_under_deferred_busy(self):
        def _run_case(mode: str):
            def _exec_handler(request, _call_no):
                if mode == 'post_ack_cancel':
                    request.publish_runtime({'phase': 'thread', 'thread_id': 'thr-post'})
                    request.publish_runtime({'phase': 'turn', 'thread_id': 'thr-post', 'turn_id': 'turn-post'})
                    request.publish_runtime({'phase': 'input_submitted'})
                stop = 'timeout' if mode == 'pre_ack_timeout' else 'cancelled'
                return SessionResult(
                    task_id=request.task_id,
                    output=None,
                    usage=UsageRecord(input_tokens=0, output_tokens=0, complete=False),
                    stop_reason=stop,
                )

            svc, _ws = self._new_stack(f'f03-{mode}', executor=_ScriptedExecutor(_exec_handler))
            store, evidence, ids = svc._store, svc._evidence, svc._ids
            conv = svc.new_conversation(title=mode)
            tid = f'task-{mode}'
            _create_task_with_budget(
                store, Task(tid, 'prod-demo', 'goal', 'authorized', 'simulation_only', status=statuses.RUNNING),
            )
            _bind_conversation_task(svc, conv['conversation_id'], tid)
            wo = WorkOrder(f'wo-{mode}', tid, 'audit', ('ok',), 'vuln_code_exec', status=statuses.RUNNING, attempts=1)
            store.create_work_order(wo)
            agent_id = f'agent-{mode}'
            store._repo.save('agents', agent_id, {
                'agent_id': agent_id,
                'task_id': tid,
                'expert_id': 'vuln_code_exec',
                'role': 'expert',
                'lane': 'vuln_code_exec',
                'agent_dir': str(self.root / f'adir-{mode}'),
                'thread_id': None,
                'status': 'running',
                'active_session_id': f'sess-{mode}',
            }, 0)
            sess = Session(
                session_id=f'sess-{mode}',
                work_order_id=wo.work_order_id,
                task_id=tid,
                role='expert',
                agent_id=agent_id,
                status=statuses.SESSION_RUNNING,
            )
            store.create_session(sess)
            msg = svc.post_message(conv['conversation_id'], f'steer note for {mode}', agent_id=agent_id)

            s_input = SessionInput(store, evidence, tid, sess.session_id, ids=ids, clock=svc._kernel._clock)
            self.assertEqual(s_input.initial_ids, {msg['message_id']})
            req = SimpleNamespace(
                task_id=tid,
                role='expert',
                publish_runtime=s_input.publish,
            )

            # Force RepositoryBusy on live deliver_messages AND post-execution settlement writes
            # so execute_claimed writes a deferred settlement_busy receipt to disk.
            orig_tx = store.transaction

            def _busy_tx(*args, **kwargs):
                raise RepositoryBusy('simulated post-turn lock contention')

            with mock.patch.object(store, 'transaction', side_effect=_busy_tx):
                try:
                    from plumb.kernel.attempt_execution import commit_completed_session

                    res_run, elapsed_run = svc._kernel.execute_session(req, sess.session_id)
                    commit_completed_session(
                        svc._kernel,
                        store.load_work_order(wo.work_order_id),
                        store.load_session(sess.session_id),
                        res_run,
                        elapsed_run,
                        request=req,
                    )
                except RepositoryBusy as busy_err:
                    from plumb.kernel.attempt_execution import _record_busy

                    with self.assertRaises(RepositoryBusy):
                        _record_busy(svc._kernel, tid, sess.session_id, busy_err)

            _ = orig_tx
            rt = SessionRuntime(evidence, tid, sess.session_id)
            busy_blob = rt.read('settlement_busy')
            self.assertIsInstance(busy_blob, dict)
            self.assertTrue(busy_blob['completed'])

            # Reconcile deferred busy receipt now that the DB lock is released.
            reconciled = reconcile_settlement_busy_sessions(svc._kernel, task_id=tid)
            self.assertIn(sess.session_id, reconciled)
            return store, evidence, ids, tid, agent_id, sess.session_id, msg['message_id'], svc._kernel._clock

        # Pre-input_submitted cancel AND timeout MUST keep initial message 'queued' for the next attempt.
        for pre_mode in ('pre_ack_cancel', 'pre_ack_timeout'):
            store, evidence, ids, tid, agent_id, sid, mid, clock = _run_case(pre_mode)
            msg_doc = store._repo.load('conversation_messages', mid)[0]
            self.assertEqual(msg_doc['status'], 'queued', f'{pre_mode} wrongly marked message delivered')
            self.assertEqual([m['message_id'] for m in pending_messages(store, tid, agent_id)], [mid])
            # H07: Pre-start stopped session must NOT debit a budget round!
            acct = store._repo.load('session_accounting', sid)[0]
            self.assertFalse(acct['round_debited'])
            # Next session picks up the still-queued message!
            sess_next = Session(session_id=f'{sid}-next', work_order_id=f'wo-{pre_mode}', task_id=tid, role='expert', agent_id=agent_id)
            store.create_session(sess_next)
            next_input = SessionInput(store, evidence, tid, sess_next.session_id, ids=ids, clock=clock)
            self.assertEqual(next_input.initial_ids, {mid})

        # Post-input_submitted cancel MUST mark message 'delivered' exactly once.
        store_p, evidence_p, ids_p, tid_p, agent_p, sid_p, mid_p, clock_p = _run_case('post_ack_cancel')
        msg_post = store_p._repo.load('conversation_messages', mid_p)[0]
        self.assertEqual(msg_post['status'], 'delivered')
        self.assertEqual(pending_messages(store_p, tid_p, agent_p), [])
        sess_next_p = Session(session_id=f'{sid_p}-next', work_order_id='wo-post_ack_cancel', task_id=tid_p, role='expert', agent_id=agent_p)
        store_p.create_session(sess_next_p)
        next_input_p = SessionInput(store_p, evidence_p, tid_p, sess_next_p.session_id, ids=ids_p, clock=clock_p)
        self.assertEqual(next_input_p.initial_ids, set())

        # R&D B3: 1-shot busy on archive_completed_session where _record_busy -> _record_executor_error succeeds immediately
        # on retry MUST ALSO keep message 'queued' and round_debited == False!
        def _cancel_exec(req_1, _n):
            return SessionResult(
                task_id=req_1.task_id,
                output=None,
                usage=UsageRecord(input_tokens=0, output_tokens=0, complete=False),
                stop_reason='cancelled',
            )

        svc_1b, _ = self._new_stack('f03-oneshot-busy', executor=_ScriptedExecutor(_cancel_exec))
        st_1b, ev_1b, ids_1b = svc_1b._store, svc_1b._evidence, svc_1b._ids
        conv_1b = svc_1b.new_conversation(title='oneshot-busy')
        tid_1b = 'task-f03-1b'
        _create_task_with_budget(
            st_1b, Task(tid_1b, 'prod-demo', 'goal', 'authorized', 'simulation_only', status=statuses.RUNNING),
        )
        _bind_conversation_task(svc_1b, conv_1b['conversation_id'], tid_1b)
        st_1b.create_work_order(WorkOrder('wo-1b', tid_1b, 'audit', ('ok',), 'vuln_code_exec', status=statuses.RUNNING, attempts=1))
        st_1b._repo.save('agents', 'agent-1b', {
            'agent_id': 'agent-1b', 'task_id': tid_1b, 'expert_id': 'vuln_code_exec', 'role': 'expert',
            'lane': 'vuln_code_exec', 'agent_dir': str(self.root / 'adir-1b'),
            'thread_id': None, 'status': 'running', 'active_session_id': 'sess-1b',
        }, 0)
        st_1b.create_session(Session('sess-1b', 'wo-1b', tid_1b, 'expert', agent_id='agent-1b', status=statuses.SESSION_RUNNING))
        msg_1b = svc_1b.post_message(conv_1b['conversation_id'], 'keep queued on 1-shot busy', agent_id='agent-1b')
        sin_1b = SessionInput(st_1b, ev_1b, tid_1b, 'sess-1b', ids=ids_1b, clock=svc_1b._kernel._clock)
        req_1b = SimpleNamespace(task_id=tid_1b, role='expert', publish_runtime=sin_1b.publish)
        try:
            from plumb.kernel.attempt_execution import commit_completed_session

            res_1b, el_1b = svc_1b._kernel.execute_session(req_1b, 'sess-1b')
            with mock.patch.object(svc_1b._kernel, '_commit_delivery', side_effect=RepositoryBusy('commit busy once')):
                commit_completed_session(
                    svc_1b._kernel,
                    st_1b.load_work_order('wo-1b'),
                    st_1b.load_session('sess-1b'),
                    res_1b,
                    el_1b,
                    request=req_1b,
                )
        except RepositoryBusy as busy_1b:
            from plumb.kernel.attempt_execution import _record_busy

            _record_busy(svc_1b._kernel, tid_1b, 'sess-1b', busy_1b)
        self.assertEqual(st_1b._repo.load('conversation_messages', msg_1b['message_id'])[0]['status'], 'queued')
        self.assertFalse(st_1b._repo.load('session_accounting', 'sess-1b')[0]['round_debited'])

    def test_04_partial_supervision_steer_and_phase_report_write_busy_replay(self):
        for busy_mode in ('only_ack_busy', 'only_report_busy', 'both_ack_and_report_busy'):
            svc, _ws = self._new_stack(f'f04-{busy_mode}')
            store, evidence, ids = svc._store, svc._evidence, svc._ids
            tid, wo_id, sid, aid = 'task-f04', 'wo-f04', 'sess-f04', 'agent-f04'
            _create_task_with_budget(
                store, Task(tid, 'prod-demo', 'supervision', 'authorized', 'simulation_only', status=statuses.RUNNING),
            )
            store.create_work_order(WorkOrder(wo_id, tid, 'audit', ('ok',), 'vuln_code_exec', status=statuses.RUNNING, attempts=1))
            store._repo.save('agents', aid, {
                'agent_id': aid, 'task_id': tid, 'expert_id': 'vuln_code_exec', 'role': 'expert',
                'lane': 'vuln_code_exec', 'agent_dir': str(self.root / f'adir-{busy_mode}'),
                'thread_id': None, 'status': 'running', 'active_session_id': sid,
            }, 0)
            store.create_session(Session(session_id=sid, work_order_id=wo_id, task_id=tid, role='expert', agent_id=aid))
            req_id = request_phase_report(store, ids, tid, sid, wo_id, 10.0)
            self.assertIsNotNone(req_id)

            s_input = SessionInput(store, evidence, tid, sid, ids=ids, clock=svc._kernel._clock)
            # Emit thread (seq 1), turn (seq 2), input_submitted (seq 3) first so sending gets runtime_sequence == 4!
            s_input.publish({'phase': 'thread', 'thread_id': 'thr-1'})
            s_input.publish({'phase': 'turn', 'thread_id': 'thr-1', 'turn_id': 'turn-1'})
            s_input.publish({'phase': 'input_submitted'})

            # Sequence 4: sending succeeds and commits sequence=4 to SQLite.
            send_ref = s_input.publish({
                'phase': 'input_steer',
                'event': 'sending',
                'message_id': f'supervision:{req_id}',
                'thread_id': 'thr-1',
                'turn_id': 'turn-1',
            })
            saved_req = store._repo.load(SUPERVISION_REQUESTS, req_id)[0]
            self.assertEqual(saved_req['delivery_attempt']['sending_source']['sequence'], 4)

            import plumb.kernel.session_input as si_mod
            orig_record_steer = si_mod.record_steer
            orig_record_report = si_mod.record_report

            def _maybe_busy_steer(*args, **kwargs):
                if busy_mode in ('only_ack_busy', 'both_ack_and_report_busy'):
                    raise RepositoryBusy('ack write busy')
                return orig_record_steer(*args, **kwargs)

            def _maybe_busy_report(*args, **kwargs):
                if busy_mode in ('only_report_busy', 'both_ack_and_report_busy'):
                    raise RepositoryBusy('report write busy')
                return orig_record_report(*args, **kwargs)

            with (
                mock.patch.object(si_mod, 'record_steer', side_effect=_maybe_busy_steer),
                mock.patch.object(si_mod, 'record_report', side_effect=_maybe_busy_report),
            ):
                s_input.publish({
                    'phase': 'input_steer',
                    'event': 'acknowledged',
                    'attempt_id': send_ref.id,
                    'message_id': f'supervision:{req_id}',
                    'thread_id': 'thr-1',
                    'turn_id': 'turn-1',
                    'ack_turn_id': 'turn-1',
                })
                s_input.publish({
                    'phase': 'stream-msg',
                    'kind': 'message',
                    'event': 'completed',
                    'thread_id': 'thr-1',
                    'turn_id': 'turn-1',
                    'item_id': 'msg-item-1',
                    'message_phase': 'commentary',
                    'text': f'[plumb-phase-report:{req_id}]\nPhase 1 progress with concrete evidence.',
                })

            # Now replay via reconcile_submitted_session_inputs (and verify idempotency on 2nd replay).
            reconcile_submitted_session_inputs(
                store, s_input.runtime, sid, ids=ids, task_id=tid, now=25.0,
            )
            reconcile_submitted_session_inputs(
                store, s_input.runtime, sid, ids=ids, task_id=tid, now=26.0,
            )

            final_req = store._repo.load(SUPERVISION_REQUESTS, req_id)[0]
            self.assertEqual(final_req['status'], 'answered', busy_mode)
            self.assertEqual(final_req['delivery_attempt']['status'], 'acknowledged', busy_mode)
            reports_rows = store._repo.list_collection(SUPERVISION_REPORTS, task_id=tid)
            self.assertEqual(len(reports_rows), 1, busy_mode)
            self.assertIn('Phase 1 progress', reports_rows[0][1]['text'])

    def test_05_multiturn_session_preserves_final_turn_and_tool_contract(self):
        contract_doc = {'profile': 'expert_ro', 'version': 2}

        def _multiturn_exec(request, _call_no):
            request.publish_runtime({'phase': 'thread', 'thread_id': 'thr-multi', 'tool_contract': contract_doc})
            request.publish_runtime({'phase': 'turn', 'thread_id': 'thr-multi', 'turn_id': 'turn-1'})
            request.publish_runtime({'phase': 'input_submitted'})
            request.publish_runtime({'phase': 'turn', 'thread_id': 'thr-multi', 'turn_id': 'turn-2'})
            return SessionResult(
                task_id=request.task_id,
                output={'status': 'complete'},
                usage=UsageRecord(input_tokens=10, output_tokens=10, complete=True),
                thread_id='thr-multi',
                turn_id='turn-2',
            )

        # (a) Normal completion with ZERO write busy
        svc, _ws = self._new_stack('f05-normal', executor=_ScriptedExecutor(_multiturn_exec))
        store, evidence, ids = svc._store, svc._evidence, svc._ids
        tid, wo_id, sid, aid = 'task-f05', 'wo-f05', 'sess-f05', 'agent-f05'
        _create_task_with_budget(
            store, Task(tid, 'prod-demo', 'multiturn', 'authorized', 'simulation_only', status=statuses.RUNNING),
        )
        store.create_work_order(WorkOrder(wo_id, tid, 'audit', ('ok',), 'vuln_code_exec', status=statuses.RUNNING, attempts=1))
        store._repo.save('agents', aid, {
            'agent_id': aid, 'task_id': tid, 'expert_id': 'vuln_code_exec', 'role': 'expert',
            'lane': 'vuln_code_exec', 'agent_dir': str(self.root / 'adir-f05'),
            'thread_id': None, 'status': 'running', 'active_session_id': sid,
        }, 0)
        store.create_session(Session(session_id=sid, work_order_id=wo_id, task_id=tid, role='expert', agent_id=aid))
        s_input = SessionInput(store, evidence, tid, sid, ids=ids, clock=svc._kernel._clock)
        req = SimpleNamespace(
            task_id=tid, role='expert', session_dir=str(self.root / 'sdir-f05'),
            publish_runtime=s_input.publish,
        )
        Path(req.session_dir).mkdir(parents=True, exist_ok=True)
        svc._kernel.execute_session(req, sid)
        self.assertEqual(store.load_session(sid).record.turn_id, 'turn-2')
        self.assertEqual(store._repo.load('agents', aid)[0]['tool_contract'], contract_doc)

        # (b) Deferred settlement_busy replay (live bind_runtime + post-turn metadata both hit RepositoryBusy)
        sid2, aid2 = 'sess-f05-busy', 'agent-f05-busy'
        store._repo.save('agents', aid2, {
            'agent_id': aid2, 'task_id': tid, 'expert_id': 'surface_mapper', 'role': 'expert',
            'lane': 'surface_mapper', 'agent_dir': str(self.root / 'adir-f05-2'),
            'thread_id': None, 'status': 'running', 'active_session_id': sid2,
        }, 0)
        store.create_session(Session(session_id=sid2, work_order_id=wo_id, task_id=tid, role='expert', agent_id=aid2))
        s_input2 = SessionInput(store, evidence, tid, sid2, ids=ids, clock=svc._kernel._clock)
        req2 = SimpleNamespace(
            task_id=tid, role='expert', session_dir=str(self.root / 'sdir-f05-2'),
            publish_runtime=s_input2.publish,
        )
        Path(req2.session_dir).mkdir(parents=True, exist_ok=True)
        with mock.patch.object(store, 'transaction', side_effect=RepositoryBusy('busy')):
            try:
                svc._kernel.execute_session(req2, sid2)
            except RepositoryBusy as busy_err:
                from plumb.kernel.attempt_execution import _record_busy

                with self.assertRaises(RepositoryBusy):
                    _record_busy(svc._kernel, tid, sid2, busy_err)

        reconciled = reconcile_settlement_busy_sessions(svc._kernel, task_id=tid)
        self.assertIn(sid2, reconciled)
        self.assertEqual(store.load_session(sid2).record.turn_id, 'turn-2')
        self.assertEqual(store._repo.load('agents', aid2)[0]['tool_contract'], contract_doc)

    # ------------------------------------------------------------------
    # Stage 3: Findings #6, #7, #8, #9, #10, #11, #12 + H12..H19
    # ------------------------------------------------------------------
    def test_06_failed_execution_with_settlement_pending_auto_reconciles_without_reexecution(self):
        svc, ws = self._new_stack('f06')
        store = svc._store
        tid = 'task-f06'
        _create_task_with_budget(
            store, Task(tid, 'prod-demo', 'fail settle', 'authorized', 'simulation_only', status=statuses.RUNNING),
        )
        conv = svc.new_conversation(title='f06')
        _bind_conversation_task(svc, conv['conversation_id'], tid)

        dispatch_calls = {'count': 0}

        def _failing_dispatch(_tid, _mode, _opts):
            dispatch_calls['count'] += 1
            raise RuntimeError('boom-target-fault')

        svc._scheduler.dispatch = _failing_dispatch
        lock_busy = {'active': True}
        orig_tx = store.transaction

        def _selective_tx(*args, **kwargs):
            if lock_busy['active'] and kwargs.get('label') == 'scheduler.finish_invocation':
                raise RepositoryBusy('scheduler final write busy')
            return orig_tx(*args, **kwargs)

        term = SimpleNamespace(
            args=SimpleNamespace(workspace=str(ws), product='prod-demo'),
            task_id=tid,
            interactive=False,
            _service=lambda: svc,
        )
        ctrl = ChatController(term)
        ctrl._open(svc.open_conversation(conv['conversation_id']))

        with mock.patch.object(store, 'transaction', side_effect=_selective_tx):
            ctrl._launch(tid)
            ctrl.done.wait(timeout=5.0)
            ctrl.poll()

        inv_id = ctrl.run_invocation_id
        self.assertIsNotNone(inv_id)
        # While lock was held, SQLite row remained 'running' and controller armed settlement reconciliation
        # WITHOUT arming auto-relaunch owner!
        self.assertEqual(store._repo.load('dispatch_requests', inv_id)[0]['status'], 'running')
        self.assertTrue(ctrl._settlement_reconcile_needed)
        self.assertIsNone(ctrl._pending_settlement_owner)
        self.assertEqual(dispatch_calls['count'], 1)

        # Release lock while terminal stays idle (no background worker, no /continue).
        lock_busy['active'] = False
        ctrl._settlement_reconcile_next_at = 0.0
        ctrl.poll()

        settled_inv = store._repo.load('dispatch_requests', inv_id)[0]
        self.assertEqual(settled_inv['status'], 'failed')
        self.assertTrue(settled_inv['settled'])
        self.assertEqual(settled_inv['error'], 'boom-target-fault')
        self.assertEqual(dispatch_calls['count'], 1, 'Failed dispatch must NEVER be re-executed!')
        self.assertFalse(ctrl._settlement_reconcile_needed)
        self.assertEqual(ctrl.run_error, 'boom-target-fault')
        conv_after = svc.open_conversation(conv['conversation_id'])
        summaries = [m for m in conv_after['messages'] if m.get('kind') == 'summary']
        self.assertEqual(len(summaries), 1)
        self.assertIn('Execution failed: boom-target-fault', summaries[0]['text'])
        self.assertNotIn('Dispatch receipt pending', summaries[0]['text'])

    def test_07_succeeded_execution_with_settlement_pending_reconciles_to_exit_code_0(self):
        from plumb.kernel.store import Stored

        def run_case(mode):
            svc, ws = self._new_stack(f'f07-{mode}')
            tid = f'task-{mode}'
            status = statuses.PAUSED if mode == 'continue' else statuses.RUNNING
            _create_task_with_budget(
                svc._store, Task(tid, 'prod-demo', 'prompt', 'authorized', 'simulation_only', status=status),
            )
            cid = svc.new_conversation(title='prompt')['conversation_id']
            _bind_conversation_task(svc, cid, tid, pending_reply=False, response_status='completed')
            out = io.StringIO()

            def dispatch(task_id, _mode, _opts):
                if mode == 'fail':
                    raise RuntimeError('real-dispatch-failure')
                loaded = svc._store.load_task(task_id)
                svc._store.save_task(Stored(loaded.record.with_status(statuses.COMPLETED), loaded.revision))
                return {'status': 'completed'}

            def post(ctrl, prompt, criteria=()):
                ctrl._open(svc.open_conversation(cid))
                ctrl._launch(tid)

            def command():
                if mode == 'continue':
                    return cli_main.main(
                        ['--workspace', str(ws), 'continue', tid], service_factory=lambda _a: svc, out=out,
                    )
                term = Terminal(_terminal_args(ws), lambda *_a, **_kw: svc, out, io.StringIO('\n'))
                with mock.patch.object(ChatController, 'post', post):
                    return run_conversation_prompt(term, 'prompt')

            with mock.patch.object(svc._scheduler, 'dispatch', side_effect=dispatch) as dispatched:
                rc, receipt = run_with_busy_final(svc, command)
                dispatched.assert_called_once()
            self.assertEqual(rc, int(mode == 'fail'), out.getvalue())
            self.assertEqual(receipt['status'], 'failed' if mode == 'fail' else 'completed')
            self.assertEqual(receipt['error'], 'real-dispatch-failure' if mode == 'fail' else None)
            if mode == 'fail':
                self.assertIn('Execution failed: real-dispatch-failure', out.getvalue())
            self.assertNotIn('Repository write lock remained busy', out.getvalue())
            self.assertNotIn('Dispatch receipt pending', out.getvalue())

        def run_with_busy_final(svc, command):
            transaction = svc._store.transaction
            invoke = svc.run_invocation
            history = []

            def busy_final(*args, **kwargs):
                label = kwargs.get('label')
                if label == 'scheduler.finish_invocation':
                    history.append('busy')
                    raise RepositoryBusy('transient final lock busy')
                if label == 'scheduler.reconcile_pending_final':
                    history.append('reconcile')
                return transaction(*args, **kwargs)

            def capture_pending(identifier):
                result = invoke(identifier)
                history.append(result.get('settlement_pending'))
                return result

            with (
                mock.patch.object(svc._store, 'transaction', side_effect=busy_final),
                mock.patch.object(svc, 'run_invocation', side_effect=capture_pending),
            ):
                rc = command()
            self.assertEqual(history, ['busy', 'busy', 'busy', True, 'reconcile'])
            rows = svc._store._repo.list_collection('dispatch_requests')
            self.assertEqual(len(rows), 1)
            self.assertIs(rows[0][1]['settled'], True)
            return rc, rows[0][1]

        for mode in ('ok', 'fail', 'continue'):
            with self.subTest(mode=mode):
                run_case(mode)

    def test_08_summary_and_settlement_transient_busy_vs_permanent_readonly_bounded_exit(self):
        # (a) Transient busy on record_reply recovers and writes strictly 1 summary.
        svc_a, ws_a = self._new_stack('f08-transient')
        tid_a = 'task-f08-a'
        _create_task_with_budget(
            svc_a._store, Task(tid_a, 'prod-demo', 'goal a', 'authorized', 'simulation_only', status=statuses.COMPLETED),
        )
        orig_record_reply = svc_a.record_reply
        transient_calls = {'n': 0}

        def _transient_busy_reply(*args, **kwargs):
            transient_calls['n'] += 1
            if transient_calls['n'] <= 2:
                raise RepositoryBusy('transient summary write busy')
            return orig_record_reply(*args, **kwargs)

        svc_a.record_reply = _transient_busy_reply
        out_a = io.StringIO()
        term_a = Terminal(_terminal_args(ws_a), lambda *_a, **_kw: svc_a, out_a, io.StringIO(''))

        def _post_done_a(self_ctrl, prompt_text, criteria=()):
            _ = criteria
            conv = svc_a.new_conversation(title=prompt_text)
            _bind_conversation_task(
                svc_a, conv['conversation_id'], tid_a, pending_reply=False, response_status='completed',
            )
            self_ctrl._open(svc_a.open_conversation(conv['conversation_id']))
            self_ctrl.run_task_id = tid_a
            self_ctrl.run_conversation_id = conv['conversation_id']
            self_ctrl._finished(svc_a)

        with mock.patch.object(ChatController, 'post', _post_done_a):
            rc_a = run_conversation_prompt(term_a, 'check transient summary')
        self.assertEqual(rc_a, 0)
        self.assertGreaterEqual(transient_calls['n'], 3)
        convs_a = svc_a.list_conversations()
        msgs_a = svc_a.open_conversation(convs_a[0]['conversation_id'])['messages']
        self.assertEqual(len([m for m in msgs_a if m.get('kind') == 'summary']), 1)

        # (b) Permanent write error (SQLITE_READONLY) on record_reply AND settlement reconcile exits < 1.5s with code 1 & 0 CJK in English.
        set_lang('en')
        svc_b, ws_b = self._new_stack('f08-readonly')
        tid_b = 'task-f08-b'
        _create_task_with_budget(
            svc_b._store, Task(tid_b, 'prod-demo', 'goal b', 'authorized', 'simulation_only', status=statuses.COMPLETED),
        )
        conv_b = svc_b.new_conversation(title='readonly test')
        _bind_conversation_task(
            svc_b, conv_b['conversation_id'], tid_b, pending_reply=False, response_status='completed',
        )
        inv_b = {'invocation_id': 'dispatch-1'}
        svc_b._store._repo.save('dispatch_requests', inv_b['invocation_id'], {
            'invocation_id': inv_b['invocation_id'], 'task_id': tid_b, 'product_id': 'prod-demo',
            'mode': 'adaptive', 'options': {}, 'status': 'running', 'settled': False,
        }, 0)
        svc_b._scheduler._write_pending_final(inv_b['invocation_id'], {
            'invocation_id': inv_b['invocation_id'], 'task_id': tid_b, 'product_id': 'prod-demo',
            'dispatch_state': 'completed', 'dispatch_error': None,
            'exit_task_status': statuses.COMPLETED, 'waiting_at_exit': False, 'result': {},
        })

        def _readonly_err(*_a, **_kw):
            err = sqlite3.OperationalError('attempt to write a readonly database')
            err.sqlite_errorcode = getattr(sqlite3, 'SQLITE_READONLY', 8)
            raise err

        out_b = io.StringIO()
        term_b = Terminal(_terminal_args(ws_b), lambda *_a, **_kw: svc_b, out_b, io.StringIO(''))

        def _post_readonly_b(self_ctrl, _prompt_text, criteria=()):
            _ = criteria
            self_ctrl._open(svc_b.open_conversation(conv_b['conversation_id']))
            self_ctrl.run_task_id = tid_b
            self_ctrl.run_conversation_id = conv_b['conversation_id']
            self_ctrl.run_invocation_id = inv_b['invocation_id']
            self_ctrl._settlement_reconcile_needed = True
            self_ctrl._settlement_reconcile_next_at = 0.0
            self_ctrl._finished(svc_b)

        t0 = time.monotonic()
        with (
            mock.patch.object(svc_b, 'record_reply', side_effect=_readonly_err),
            mock.patch.object(svc_b._scheduler, 'reconcile_pending', side_effect=_readonly_err),
            mock.patch.object(ChatController, 'post', _post_readonly_b),
        ):
            rc_b = run_conversation_prompt(term_b, 'readonly prompt')
        elapsed_b = time.monotonic() - t0
        rendered_b = out_b.getvalue()
        self.assertLess(elapsed_b, 1.5, 'Permanent write error must fail fast without infinite retry')
        self.assertEqual(rc_b, 1)
        self.assertIn('Failed to persist pending settlement receipt:', rendered_b)
        self.assertIn('Failed to record run summary:', rendered_b)
        self.assertIsNone(_CJK_RE.search(rendered_b), f'CJK leaked in English output: {rendered_b!r}')

        # (c) Interactive exit() under SQLITE_READONLY transitions cleanly to honest local detach (ready_to_exit=True, exit_code=1).
        tid_c = 'task-f08-c'
        _create_task_with_budget(
            svc_b._store, Task(tid_c, 'prod-demo', 'running ro', 'authorized', 'simulation_only', status=statuses.RUNNING),
        )
        conv_c = svc_b.new_conversation(title='running ro')
        _bind_conversation_task(svc_b, conv_c['conversation_id'], tid_c)
        ctrl_c = ChatController(term_b)
        ctrl_c._open(svc_b.open_conversation(conv_c['conversation_id']))
        with mock.patch.object(svc_b, 'pause', side_effect=_readonly_err):
            ctrl_c.exit(source='command_exit')
        self.assertTrue(ctrl_c.ready_to_exit)
        self.assertEqual(ctrl_c.exit_code, 1)
        self.assertIn('storage write failed:', ctrl_c.exit_message)
        self.assertIsNone(_CJK_RE.search(ctrl_c.exit_message))

        # (d) Arch B2: exit() under SQLITE_READONLY while worker thread is actively running (working == True)
        # MUST promote force_detached_exit=True once worker exits and poll() runs!
        ctrl_d = ChatController(term_b)
        ctrl_d._open(svc_b.open_conversation(conv_c['conversation_id']))
        worker_release = threading.Event()
        ctrl_d.done.clear()
        ctrl_d.worker = threading.Thread(target=lambda: (worker_release.wait(2.0), ctrl_d.done.set()), daemon=True)
        ctrl_d.worker.start()
        self.assertTrue(ctrl_d.working)
        with mock.patch.object(svc_b, 'pause', side_effect=_readonly_err):
            ctrl_d.exit(source='command_exit')
        self.assertFalse(ctrl_d.ready_to_exit)
        worker_release.set()
        ctrl_d.worker.join(timeout=2.0)
        with (
            mock.patch.object(svc_b, 'record_reply', side_effect=_readonly_err),
            mock.patch.object(svc_b, 'pause', side_effect=_readonly_err),
        ):
            ctrl_d.poll()
        self.assertTrue(ctrl_d.ready_to_exit)
        self.assertEqual(ctrl_d.exit_code, 1)

    def test_09_provider_switch_full_continue_enqueue_admission_and_chat_preserve_other_circuits(self):
        # Long-lived service starts with default 'provider-a'.
        ws = self.root / 'f09-ws'
        ws.mkdir(parents=True, exist_ok=True)
        (ws / 'plumb.json').write_text(json.dumps({'models': {'default': 'provider-a'}}), encoding='utf-8')
        svc, _ = self._new_stack('f09', provider_id='provider-a', workspace=ws)
        store = svc._store
        now = svc._kernel._clock.now()

        # Seed active quota circuits & rate-limit cooldowns on provider-a (shared by task-other-a),
        # provider-b (unattributed), and provider-d (to be cleared when task-x switches to provider-d).
        _create_task_with_budget(
            store, Task('task-other-a', 'prod-demo', 'other a', 'authorized', 'simulation_only', status=statuses.PAUSED),
        )
        until_a = record_quota_exhaustion(
            store, 'provider-a', now=now, until=now + 7200.0,
            reason='provider-a daily quota exhausted', source_task_id='task-other-a', source_session_id='sess-oa',
        )
        cool_a = record_cooldown(store, 'provider-a', now, 600.0, 'sess-oa-rl')
        until_b = record_quota_exhaustion(
            store, 'provider-b', now=now, until=now + 7200.0,
            reason='provider-b quota exhausted', source_task_id='', source_session_id='',
        )
        record_quota_exhaustion(
            store, 'provider-d', now=now, until=now + 3600.0,
            reason='provider-d prior probe circuit', source_task_id='task-d-old', source_session_id='sess-d-old',
        )

        # Create task-x paused on provider-a quota exhaustion.
        conv = svc.new_conversation(title='provider switch')
        tid = 'task-x'
        _create_task_with_budget(
            store, Task(tid, 'prod-demo', 'switch provider', 'authorized', 'simulation_only', status=statuses.PAUSED),
        )
        _bind_conversation_task(svc, conv['conversation_id'], tid)
        store._repo.save('scheduling_demands', tid, {'task_id': tid, 'provider_id': 'provider-a', 'updated_at': now}, 0)
        with store.transaction() as tx:
            tx.append_event(svc._ids.mint('evt'), {
                'kind': 'provider_quota_paused',
                'task_id': tid,
                'provider_id': 'provider-a',
                'configured_provider_id': 'provider-a',
                'env_provider_id': '',
                'workspace_provider_id': 'provider-a',
                'quota_exhausted_until': until_a,
                'recorded_at': now,
                'simulation': True,
            })

        # Operator switches workspace plumb.json to 'provider-d' WITHOUT recreating PlumbService!
        (ws / 'plumb.json').write_text(json.dumps({'models': {'default': 'provider-d'}}), encoding='utf-8')

        # Non-resuming takeover(resume=False) MUST NOT clear provider-d, provider-a, or provider-b.
        svc.takeover(tid, resume=False, enqueue_resume=False)
        self.assertIsNotNone(quota_circuit_status(store, 'provider-d', now))
        self.assertIsNotNone(quota_circuit_status(store, 'provider-a', now))
        self.assertIsNotNone(quota_circuit_status(store, 'provider-b', now))

        # Restore PAUSED to walk the exact ChatController.continue_run() -> continue_conversation -> _launch -> enqueue -> run_invocation path!
        t_cur = store.load_task(tid)
        from plumb.kernel.store import Stored
        store.save_task(Stored(t_cur.record.with_status(statuses.PAUSED), t_cur.revision))

        term = SimpleNamespace(
            args=SimpleNamespace(workspace=str(ws), product='prod-demo'),
            task_id=tid,
            interactive=True,
            _service=lambda: svc,
        )
        ctrl = ChatController(term)
        ctrl._open(svc.open_conversation(conv['conversation_id']))
        ctrl.continue_run()
        self.assertIsNotNone(ctrl.worker)
        ctrl.done.wait(timeout=10.0)
        ctrl.poll()
        self.assertIsNone(ctrl.run_error)

        # Also exercise chat message posting, queued message editing, resume_pending_reply, plan, and approve!
        posted = svc.post_message(conv['conversation_id'], 'follow up on provider-d')
        svc.edit_queued_message(conv['conversation_id'], posted['message_id'], 'edited follow up', submission_id='sub-edit-1')
        ctrl.resume_pending_reply()
        svc.plan(tid)

        # Assert: task-x ran on provider-d, provider-d's circuit was cleared, AND provider-a & provider-b are 100% untouched!
        self.assertIsNone(quota_circuit_status(store, 'provider-d', now))
        a_row = store._repo.load(COOLDOWN_COLLECTION, 'provider-a')[0]
        b_row = store._repo.load(COOLDOWN_COLLECTION, 'provider-b')[0]
        self.assertEqual(a_row['quota_exhausted_until'], until_a)
        self.assertEqual(a_row['cooldown_until'], cool_a)
        self.assertEqual(b_row['quota_exhausted_until'], until_b)
        demand_x = store._repo.load('scheduling_demands', tid)[0]
        self.assertEqual(demand_x['provider_id'], 'provider-d')

        # WF BLOCKER-WF-1: A manually paused non-quota task (no provider_quota_paused anchor) resumed directly via
        # svc.continue_task(tid_manual) after plumb.json switched to 'provider-d' MUST clear 'provider-d' inside
        # _TransactionRepository while preserving 'provider-a' and 'provider-b'!
        record_quota_exhaustion(
            store, 'provider-d', now=now, until=now + 3600.0,
            reason='provider-d second circuit', source_task_id='task-d-2', source_session_id='sess-d-2',
        )
        tid_manual = 'task-manual-pause'
        _create_task_with_budget(
            store, Task(tid_manual, 'prod-demo', 'manual pause', 'authorized', 'simulation_only', status=statuses.PAUSED),
        )
        svc.continue_task(tid_manual)
        self.assertIsNone(quota_circuit_status(store, 'provider-d', now))
        self.assertEqual(store._repo.load(COOLDOWN_COLLECTION, 'provider-a')[0]['quota_exhausted_until'], until_a)
        self.assertEqual(store._repo.load(COOLDOWN_COLLECTION, 'provider-b')[0]['quota_exhausted_until'], until_b)
        self.assertEqual(svc.status(tid_manual)['scheduling']['provider_id'], 'provider-d')

    def test_10_legacy_stream_blobs_ordered_and_unordered_recover_middle_frame_without_duplicates(self):
        for order_mode, err_cls in (
            ('ordered', OSError(errno.EIO, 'transient I/O')),
            ('unordered', OSError(errno.EMFILE, 'too many open files')),
            ('unordered_fnf', FileNotFoundError(errno.ENOENT, 'simulated transient read miss')),
        ):
            svc, _ws = self._new_stack(f'f10-{order_mode}-{type(err_cls).__name__}')
            evidence = svc._evidence
            tid, sid = 'task-f10', 'sess-legacy'
            for seq in (1, 2, 3):
                evidence.put(
                    tid,
                    f'{sid}-process-stream-{seq}',
                    json.dumps({
                        'phase': f'stream-{seq}',
                        'seq': seq,
                        'task_id': tid,
                        'session_id': sid,
                        'kind': 'message',
                        'event': 'delta',
                        'text': f'chunk-{seq}',
                        'wall': float(seq),
                    }).encode('utf-8'),
                    kind='session_runtime',
                )
            task_dir = evidence.root / tid
            _evict_legacy_dir_cache(task_dir)

            real_scandir = os.scandir

            def _controlled_scandir(path='.'):
                entries = list(real_scandir(path))
                if Path(path).resolve() == task_dir.resolve() and order_mode.startswith('unordered'):
                    entries.sort(key=lambda e: e.name, reverse=True)  # [stream-3, stream-2, stream-1]
                elif Path(path).resolve() == task_dir.resolve():
                    entries.sort(key=lambda e: e.name)

                class _Ctx:
                    def __enter__(self_inner):
                        return iter(entries)

                    def __exit__(self_inner, *_exc):
                        return False

                return _Ctx()

            orig_read_bytes = evidence.read_bytes
            fail_frame2 = {'active': True}

            def _flaky_read_bytes(t_id: str, ev_id: str) -> bytes:
                if fail_frame2['active'] and ev_id == f'{sid}-process-stream-2':
                    raise err_cls
                return orig_read_bytes(t_id, ev_id)

            undrained_1: set[str] = set()
            with (
                mock.patch('os.scandir', side_effect=_controlled_scandir),
                mock.patch.object(evidence, 'read_bytes', side_effect=_flaky_read_bytes),
            ):
                frames_1, cursors_1 = stream_frames(evidence, tid, cursors=None, undrained_out=undrained_1)

            self.assertEqual([f['seq'] for f in frames_1], [1], order_mode)
            self.assertEqual(cursors_1.get(sid), 1, order_mode)
            self.assertIn(sid, undrained_1, order_mode)

            # Frame 2 recovers on Poll 2 -> delivers [2, 3] with zero loss and zero duplicates!
            fail_frame2['active'] = False
            undrained_2: set[str] = set()
            with mock.patch('os.scandir', side_effect=_controlled_scandir):
                frames_2, cursors_2 = stream_frames(evidence, tid, cursors=cursors_1, undrained_out=undrained_2)

            self.assertEqual([f['seq'] for f in frames_2], [2, 3], order_mode)
            self.assertEqual(cursors_2.get(sid), 3, order_mode)
            self.assertNotIn(sid, undrained_2, order_mode)
            all_seqs = [f['seq'] for f in (*frames_1, *frames_2)]
            self.assertEqual(all_seqs, [1, 2, 3], order_mode)

        # Also verify legacy dialogue stream_frames survives transient middle-frame OSError without crashing or skipping!
        svc_d, _ = self._new_stack('f10-dlg')
        ev_d = svc_d._evidence
        cid, turn_id = 'conv-f10', 'turn-f10'
        for seq in (1, 2, 3):
            ev_d.put_conversation(
                cid,
                f'{turn_id}-process-stream-{seq}',
                json.dumps({
                    'phase': f'stream-{seq}',
                    'seq': seq,
                    'conversation_id': cid,
                    'session_id': turn_id,
                    'kind': 'message',
                    'event': 'delta',
                    'public_text': f'dlg-{seq}',
                    'wall': float(seq),
                }).encode('utf-8'),
                kind='dialogue_runtime',
            )
        orig_read_conv = ev_d.read_conversation
        dlg_fail = {'active': True}

        def _flaky_read_conv(c_id: str, ev_id: str) -> bytes:
            if dlg_fail['active'] and ev_id == f'{turn_id}-process-stream-2':
                raise OSError(errno.EMFILE, 'emfile')
            return orig_read_conv(c_id, ev_id)

        with mock.patch.object(ev_d, 'read_conversation', side_effect=_flaky_read_conv):
            r1 = dialogue_stream_frames(ev_d, cid, cursors=None)
        self.assertEqual([e['seq'] for e in r1['events']], [1])
        self.assertEqual(r1['cursors'][turn_id], 1)
        dlg_fail['active'] = False
        r2 = dialogue_stream_frames(ev_d, cid, cursors=r1['cursors'])
        self.assertEqual([e['seq'] for e in r2['events']], [2, 3])
        self.assertEqual(r2['cursors'][turn_id], 3)

        # TUI BLOCKER-TUI-R2-1: svc.poll_updates on a legacy-only task directory (no streams/ subdir)
        # hitting initial EMFILE on Poll 1 MUST recover and emit all frames on Poll 2!
        svc_u, _ = self._new_stack('f10-poll-updates')
        tid_u, sid_u = 'task-f10-u', 'sess-f10-u'
        _create_task_with_budget(
            svc_u._store, Task(tid_u, 'prod-demo', 'legacy poll', 'authorized', 'simulation_only', status=statuses.COMPLETED),
        )
        conv_u = svc_u.new_conversation(title='legacy poll')
        _bind_conversation_task(svc_u, conv_u['conversation_id'], tid_u)
        for seq in (1, 2):
            svc_u._evidence.put(
                tid_u,
                f'{sid_u}-process-stream-{seq}',
                json.dumps({
                    'phase': f'stream-{seq}', 'seq': seq, 'task_id': tid_u, 'session_id': sid_u,
                    'kind': 'message', 'event': 'delta', 'text': f'u-{seq}', 'wall': float(seq),
                }).encode('utf-8'),
                kind='session_runtime',
            )
        u_dir = svc_u._evidence.root / tid_u
        _evict_legacy_dir_cache(u_dir)
        self.assertFalse((u_dir / 'streams').exists())
        emfile_poll1 = {'active': True}
        real_scan_u = os.scandir

        def _emfile_scandir(path='.'):
            if emfile_poll1['active'] and Path(path).resolve() == u_dir.resolve():
                raise OSError(errno.EMFILE, 'emfile on legacy task dir')
            return real_scan_u(path)

        from plumb.service.ui_stream import _StreamSubscriptionState

        sub_u = _StreamSubscriptionState()
        with mock.patch('os.scandir', side_effect=_emfile_scandir):
            d1 = svc_u.poll_updates(
                conv_u['conversation_id'], cursor=None, wake_reason='initial', _sub_state=sub_u,
            )
        self.assertTrue(sub_u.dir_scan_pending)
        self.assertEqual(len(d1.research_frames), 0)
        emfile_poll1['active'] = False
        d2 = svc_u.poll_updates(
            conv_u['conversation_id'], cursor=d1.cursor, wake_reason='fallback_check', _sub_state=sub_u,
        )
        self.assertFalse(sub_u.dir_scan_pending)
        self.assertEqual([f['seq'] for f in d2.research_frames], [1, 2])

    def test_11_first_deferred_export_busy_recovers_on_read_and_portbus_without_duplicate_publication(self):
        svc, _ws = self._new_stack('f11')
        store, evidence, ids = svc._store, svc._evidence, svc._ids
        tid = 'task-f11'
        _create_task_with_budget(
            store, Task(tid, 'prod-demo', 'first export busy', 'authorized', 'simulation_only', status=statuses.RUNNING),
        )
        with store.transaction() as tx:
            tx.append_event(ids.mint('evt'), {'kind': 'dag_port_bus_initialized', 'task_id': tid, 'simulation': True})
        chain_wo = WorkOrder('wo-chain-f11', tid, 'chain', ('ok',), 'chain_analyst', status=statuses.PENDING)
        store.create_work_order(chain_wo)

        csv_file = registry_path(store.sessions_root, 'prod-demo')
        self.assertFalse(csv_file.exists())

        orig_tx = store.transaction
        block_export = {'active': True}

        def _busy_export_tx(*args, **kwargs):
            if block_export['active'] and kwargs.get('label') == 'port_publication.vuln_registry':
                raise RepositoryBusy('first export tx exhausted retries')
            return orig_tx(*args, **kwargs)

        # Primary transaction commits accepted dynamic_prober delivery, while post-commit export tx exhausts RepositoryBusy!
        with mock.patch.object(store, 'transaction', side_effect=_busy_export_tx):
            with defer_port_disk_exports(store, evidence, ids):
                with store.transaction() as tx:
                    prober_wo, artifacts = _seed_accepted_dynamic_delivery(
                        tx, evidence, task_id=tid, wo_id='wo-prober-f11', del_id='del-11', point_id='pt-first',
                    )
                    publish_delivery_ports_and_ledger(
                        tx, evidence, ids, prober_wo, 'sess-del-11', 'del-11', artifacts, provisional=False,
                    )

        # Verify initial post-busy state: no CSV on disk, no 'rows' in REGISTRY_COLLECTION, no VALIDATED_VULN_REGISTRY packet!
        self.assertFalse(csv_file.exists())
        reg_before = store._repo.load(REGISTRY_COLLECTION, 'prod-demo')
        self.assertIsNotNone(reg_before)
        self.assertNotIn('rows', reg_before[0])
        self.assertEqual(list_packets(store, tid, port_type=PortType.VALIDATED_VULN_REGISTRY), [])

        # Release lock with ZERO new business writes: direct read path MUST self-heal disk CSV, DB cache, and PortBus packet!
        block_export['active'] = False
        ctx_dir_1 = self.root / 'f11-ctx-1'
        ctx_dir_1.mkdir(parents=True, exist_ok=True)
        prompt = _write_validated_vulnerability_registry_context(
            chain_wo, 'prod-demo', store.sessions_root, ctx_dir_1, store=store, evidence=evidence,
        )
        self.assertIn('validated_vulnerability_registry.csv', prompt)
        self.assertTrue(csv_file.is_file())
        rows_disk = read_validated_vulnerability_registry(csv_file)
        self.assertEqual(len(rows_disk), 1)
        self.assertEqual(rows_disk[0]['point_id'], 'pt-first')

        pkts_1 = [p for p in list_packets(store, tid, port_type=PortType.VALIDATED_VULN_REGISTRY) if p.status == PACKET_ACCEPTED]
        self.assertEqual(len(pkts_1), 1)

        # Repeated read AND round reconciliation MUST NOT produce duplicate packets or events!
        ctx_dir_2 = self.root / 'f11-ctx-2'
        ctx_dir_2.mkdir(parents=True, exist_ok=True)
        _write_validated_vulnerability_registry_context(
            chain_wo, 'prod-demo', store.sessions_root, ctx_dir_2, store=store, evidence=evidence,
        )
        reconcile_deferred_port_publications(store, evidence, ids, task_id=tid)
        pkts_2 = [p for p in list_packets(store, tid, port_type=PortType.VALIDATED_VULN_REGISTRY, include_inactive=True)]
        self.assertEqual(len(pkts_2), 1)
        self.assertEqual(pkts_2[0].packet_id, pkts_1[0].packet_id)

        # Also exercise pure ids=None direct _materialize_and_publish_vuln_registry sha-... suffix path!
        from plumb.kernel import port_publication as pp_mod_11
        pp_mod_11._materialize_and_publish_vuln_registry(
            store, evidence, None, prober_wo, product_id='prod-demo', epoch=1,
        )
        pkts_3 = [p for p in list_packets(store, tid, port_type=PortType.VALIDATED_VULN_REGISTRY, include_inactive=True)]
        self.assertEqual(len(pkts_3), 1)

    def test_12_concurrent_publishers_never_regress_registry_or_material_index_cache_packet_or_disk(self):
        svc, _ws = self._new_stack('f12')
        store, evidence, ids = svc._store, svc._evidence, svc._ids
        tid = 'task-f12'
        _create_task_with_budget(
            store, Task(tid, 'prod-demo', 'concurrent publish', 'authorized', 'simulation_only', status=statuses.RUNNING),
        )
        with store.transaction() as tx:
            tx.append_event(ids.mint('evt'), {'kind': 'dag_port_bus_initialized', 'task_id': tid, 'simulation': True})

        wo_a, _ = _seed_accepted_dynamic_delivery(
            store, evidence, task_id=tid, wo_id='wo-prober-a', del_id='del-101', point_id='pt-alpha',
        )

        from plumb.kernel import port_publication as pp_mod
        from plumb.kernel import validated_vulnerability_registry as vvr_mod

        orig_build = vvr_mod.build_validated_vulnerability_registry
        a_built_snapshot = threading.Event()
        b_committed = threading.Event()

        def _interleaved_build(st, ev, *, product_id):
            rows = orig_build(st, ev, product_id=product_id)
            if threading.current_thread().name == 'publisher-A' and not a_built_snapshot.is_set():
                a_built_snapshot.set()
                self.assertTrue(b_committed.wait(timeout=10.0))
            return rows

        errors: list[BaseException] = []

        def _run_publisher_a():
            try:
                pp_mod._materialize_and_publish_vuln_registry(
                    store, evidence, ids, wo_a, product_id='prod-demo', epoch=1,
                )
            except BaseException as exc:
                errors.append(exc)

        with mock.patch.object(vvr_mod, 'build_validated_vulnerability_registry', side_effect=_interleaved_build):
            t_a = threading.Thread(target=_run_publisher_a, name='publisher-A')
            t_a.start()
            self.assertTrue(a_built_snapshot.wait(timeout=10.0))

            # While Publisher A is paused holding its stale 1-row snapshot, Publisher B accepts del-102 and commits!
            wo_b, _ = _seed_accepted_dynamic_delivery(
                store, evidence, task_id=tid, wo_id='wo-prober-b', del_id='del-102', point_id='pt-beta',
            )
            pp_mod._materialize_and_publish_vuln_registry(
                store, evidence, ids, wo_b, product_id='prod-demo', epoch=1,
            )
            b_committed.set()
            t_a.join(timeout=10.0)

        self.assertEqual(errors, [])

        # Disable evidence rebuild to prove cache & disk ALREADY hold Publisher B's 2-row snapshot (never regressed to A)!
        csv_file = registry_path(store.sessions_root, 'prod-demo')
        disk_rows = read_validated_vulnerability_registry(csv_file)
        self.assertEqual({r['point_id'] for r in disk_rows}, {'pt-alpha', 'pt-beta'})
        cached_doc = store._repo.load(REGISTRY_COLLECTION, 'prod-demo')[0]
        self.assertEqual({r['point_id'] for r in cached_doc['rows']}, {'pt-alpha', 'pt-beta'})
        active_pkts = [p for p in list_packets(store, tid, port_type=PortType.VALIDATED_VULN_REGISTRY) if p.status == PACKET_ACCEPTED]
        self.assertEqual(len(active_pkts), 1)
        self.assertEqual(active_pkts[0].summary_meta['row_count'], 2)

        chain_wo = WorkOrder('wo-chain-f12', tid, 'chain', ('ok',), 'chain_analyst', status=statuses.PENDING)
        ctx_dir = self.root / 'f12-ctx-no-rebuild'
        ctx_dir.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(vvr_mod, 'build_validated_vulnerability_registry', side_effect=RuntimeError('rebuild disabled')):
            _write_validated_vulnerability_registry_context(
                chain_wo, 'prod-demo', store.sessions_root, ctx_dir, store=store, evidence=evidence,
            )
        mounted_rows = read_validated_vulnerability_registry(ctx_dir / 'validated_vulnerability_registry.csv')
        self.assertEqual({r['point_id'] for r in mounted_rows}, {'pt-alpha', 'pt-beta'})

        # Also verify inverted post-commit callback race on product_material_index (B flushes rev 2 before A flushes rev 1):
        captured_callbacks: list = []
        real_run_post_commit = store._repo.__class__.__mro__[0]
        _ = real_run_post_commit
        import plumb.persistence.repository as repo_mod
        orig_run_cbs = repo_mod._run_post_commit_callbacks

        def _capture_cbs(cbs):
            captured_callbacks.extend(cbs)

        doc_v1 = {'version': 1, 'product_id': 'prod-demo', 'entries': []}
        doc_v2 = {
            'version': 1,
            'product_id': 'prod-demo',
            'entries': [{
                'key': 'mat-latest',
                'name': 'Latest V2 Material',
                'type': 'validation_results',
                'status': 'available',
                'absolute_path': str((self.root / 'ext-mat.tar').resolve()),
                'note': 'v2 summary',
                'source': {'task_id': tid, 'work_order_id': 'wo-prober-b', 'session_id': 'sess-del-102', 'delivery_id': 'del-102'},
                'evidence_refs': ['ar-verdict-del-102'],
            }],
        }
        (self.root / 'ext-mat.tar').write_bytes(b'tar')
        with mock.patch.object(repo_mod, '_run_post_commit_callbacks', side_effect=_capture_cbs):
            with store.transaction() as tx1:
                publish_product_material_index_document(doc_v1, sessions_root=tx1.sessions_root, product_id='prod-demo', store=tx1)
            with store.transaction() as tx2:
                publish_product_material_index_document(doc_v2, sessions_root=tx2.sessions_root, product_id='prod-demo', store=tx2)

        # Execute post-commit callbacks in REVERSE order (v2 flushes first, stale v1 callback runs second)!
        self.assertGreaterEqual(len(captured_callbacks), 2)
        orig_run_cbs(list(reversed(captured_callbacks)))

        mat_root = Path(store.sessions_root) / 'prod-demo' / 'materials'
        on_disk_json = json.loads((mat_root / 'index.json').read_text(encoding='utf-8'))
        on_disk_md = (mat_root / 'INDEX.md').read_text(encoding='utf-8')
        self.assertEqual(len(on_disk_json['entries']), 1)
        self.assertEqual(on_disk_json['entries'][0]['key'], 'mat-latest')
        self.assertIn('mat-latest', on_disk_md)
        self.assertEqual(len(read_product_material_index(store, 'prod-demo')['entries']), 1)


if __name__ == '__main__':
    unittest.main()

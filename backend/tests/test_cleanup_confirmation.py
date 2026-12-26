"""Cleanup receipts must survive upgrades without inheriting a retry's success flag."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from plumb.executor.base import ExecutorError
from plumb.kernel import statuses
from plumb.kernel.cleanup_confirmation import session_cleanup_confirmed_with_store
from plumb.kernel.records import Session, Task, WorkOrder
from plumb.kernel.runtime_failures import record_failure, retry_state, settle_failed_session
from plumb.persistence.agent_runtime_gc import _collect_safety_indices
from plumb.persistence.session_runtime import SessionRuntime
from plumb.service.facade import build_service


class CleanupConfirmationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.service = build_service(
            db_path=root / 'test.db', evidence_root=root / 'evidence', executor=object(),
            product_id='product', mount=lambda _: {'experts': []},
        )
        self.store, self.evidence = self.service._store, self.service._evidence
        self.repo = self.store._repo
        self.addCleanup(self.repo.close)
        self.addCleanup(self.service.shutdown_worker)
        self.store.create_task(Task('task', 'product', 'cleanup', 'authorized', 'simulation_only', statuses.RUNNING))
        self.work = WorkOrder('work', 'task', 'cleanup', ('done',), 'worker', status=statuses.RUNNING)
        self.store.create_work_order(self.work)
        SessionRuntime(self.evidence, 'task', 'session').append({'phase': 'finished', 'cleanup_confirmed': True})

    def _confirmed(self):
        return session_cleanup_confirmed_with_store(self.store, self.evidence, 'task', 'session')

    def _receipt(self, ref, **changes):
        body = {'operation_id': 'resource', 'session_id': 'session', 'task_id': 'task',
                'cleanup_confirmed': True, 'status': 'recovered', **changes}
        self.evidence.put('task', ref, json.dumps(body).encode(), kind='lab_recovery')
        return {**body, 'receipt_evidence_id': ref}

    def test_previous_failed_takeover_does_not_confirm_released_session_or_permit_gc(self):
        session = Session('session', 'work', 'task', 'expert', statuses.SESSION_BLOCKED)
        self.store.create_session(session)
        fault = record_failure(self.store, session, ExecutorError('lost', cleanup_confirmed=False), 1.0)
        fault.pop('unconfirmed_external_ops_at_receipt')
        self.repo.save('runtime_failures', 'session', fault, 1)
        state, rev = self.repo.load('runtime_retry_state', 'work:work')
        self.repo.save('runtime_retry_state', 'work:work', {**state, 'recovery_cleanup_confirmed': True}, rev)
        self.store.append_event('old-takeover', {
            'kind': 'recovery', 'task_id': 'task', 'cleanup_confirmed': False,
            'attempts': [{'session_id': 'session', 'cleanup_confirmed': True}],
        })
        self.assertFalse(self._confirmed())
        self.assertFalse(retry_state(self.store, 'task', self.work)['recovery_cleanup_confirmed'])
        indices = _collect_safety_indices(self.store, self.evidence, task_id='task')
        self.assertNotIn('session', indices['recovery_confirmed_session_ids'])
        self.assertFalse(self.service.takeover('task')['cleanup_confirmed'])
        self.assertEqual(self.repo.load('runtime_failures', 'session')[0], fault)
        stopped = self.service.stop('task')
        self.assertEqual(stopped['status'], statuses.CANCELLING)
        self.assertFalse(stopped['converged'])
        self.assertFalse(stopped['cleanup']['cleanup_confirmed'])

    def _assert_requires_readable(self, ref):
        read = self.evidence.read_bytes

        def unreadable(task_id, identifier):
            if identifier == ref:
                raise PermissionError('read denied')
            return read(task_id, identifier)

        with patch.object(self.evidence, 'read_bytes', side_effect=unreadable):
            self.assertFalse(self._confirmed())
        self.assertTrue(self._confirmed())

    def _legacy_result(self):
        self.evidence.put('task', 'session-process-result', b'{"cleanup_confirmed":false}', kind='session_runtime')
        os.utime(self.evidence.root / 'task' / 'session-process-result.blob', (100, 100))

    def test_equal_file_times_do_not_establish_cleanup_order(self):
        self._legacy_result()
        ref = 'resource-recovery-1'
        self.repo.save('lab_operations', 'resource', self._receipt(ref), 0)
        os.utime(self.evidence.root / 'task' / f'{ref}.blob', (100, 100))
        self.assertFalse(self._confirmed())

    def test_legacy_receipt_must_be_readable_and_match_its_session(self):
        self._legacy_result()
        ref = 'resource-recovery-1'
        row = self._receipt(ref)
        self.repo.save('lab_operations', 'resource', row, 0)
        self._assert_requires_readable(ref)
        self._receipt('resource-recovery-2', session_id='other')
        self.repo.save('lab_operations', 'resource', {**row, 'receipt_evidence_id': 'resource-recovery-2'}, 1)
        self.assertFalse(self._confirmed())

    def test_recovery_event_requires_its_readable_receipt(self):
        self._legacy_result()
        event = {
            'kind': 'recovery', 'task_id': 'task', 'evidence_id': 'recovery-1', 'cleanup_confirmed': True,
            'attempts': [{'session_id': 'session', 'cleanup_confirmed': True}],
        }
        self.store.append_event('recovery-event', event)
        self.evidence.put('task', 'recovery-1', json.dumps(event).encode(), kind='recovery')
        self._assert_requires_readable('recovery-1')

    def test_repeated_stop_reconciles_a_released_session_once(self):
        session = Session('session', 'work', 'task', 'expert', statuses.SESSION_RUNNING)
        self.store.create_session(session)
        self.repo.save('lab_operations', 'resource', {
            'task_id': 'task', 'session_id': 'session', 'operation_id': 'resource', 'cleanup_confirmed': False,
        }, 0)
        error = ExecutorError('lost', cleanup_confirmed=False, diagnostics={'local_process_cleanup_confirmed': True})
        with self.store.transaction() as tx:
            failure = record_failure(tx, session, error, 1.0)
            settle_failed_session(tx, tx.load_session('session'), error, failure)
        self.assertEqual(self.store.load_session('session').record.status, statuses.SESSION_BLOCKED)

        def cleanup(task_id, *, recover):
            row, rev = self.repo.load('lab_operations', 'resource')
            if not row['cleanup_confirmed']:
                self.repo.save('lab_operations', 'resource', self._receipt('resource-recovery-1'), rev)
            return {'cleanup_confirmed': True}

        with patch.object(self.service, '_cleanup_resources', side_effect=cleanup):
            for _ in range(2):
                stopped = self.service.stop('task')
                self.assertEqual(stopped['status'], statuses.CANCELLED)
                self.assertTrue(stopped['cleanup']['cleanup_confirmed'])
                self.assertTrue(stopped['converged'])
                fault, rev = self.repo.load('runtime_failures', 'session')
                self.assertEqual(rev, 2)
                self.assertFalse(fault['cleanup_confirmed'])
                self.assertTrue(fault['recovery_cleanup_confirmed'])
                self.assertTrue(retry_state(self.store, 'task', self.work)['recovery_cleanup_confirmed'])

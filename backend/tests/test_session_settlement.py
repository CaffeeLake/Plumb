"""Lease and takeover accounting must agree with the receipts used to release a session."""

import errno
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from plumb.contracts.executor import UsageRecord
from plumb.kernel import statuses
from plumb.kernel.clock import ManualClock
from plumb.kernel.ids import IdSequencer
from plumb.kernel.lease import LeaseManager
from plumb.kernel.records import Session, Task, WorkOrder
from plumb.kernel.store import KernelStore
from plumb.persistence.conversation_messages import MESSAGES
from plumb.persistence.evidence_store import EvidenceStore
from plumb.persistence.repository import Repository
from plumb.persistence.session_runtime import SessionRuntime
from plumb.persistence.write_gate import RepositoryBusy
from plumb.service.recovery import recover_task


class SessionSettlementTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.repo = Repository(root / 'state.db')
        self.addCleanup(self.repo.close)
        self.store = KernelStore(self.repo)
        self.evidence = EvidenceStore(root / 'evidence')
        self.clock = ManualClock(20)
        self.ids = IdSequencer()
        self.lease = LeaseManager(self.store, self.clock, evidence=self.evidence, ids=self.ids, metering=False)
        self.store.create_task(Task('t', 'product', 'goal', 'fixture', 'simulation_only', status=statuses.RUNNING))
        self.store.create_work_order(WorkOrder('w', 't', 'goal', (), 'fixture', status=statuses.RUNNING))
        self.store.create_session(Session('s', 'w', 't', 'expert', lease_owner='old', lease_expires_at=10))
        self.runtime = SessionRuntime(self.evidence, 't', 's')

    def assert_no_round_charged(self):
        accounting = self.repo.load('session_accounting', 's')[0]
        self.assertFalse(accounting['round_debited'])
        self.assertEqual(accounting['elapsed_s'], 0.0)
        self.assertEqual(self.store.load_budget('t')[0]['spent']['rounds'], 0)

    def test_expired_unregistered_session_reaped_without_charge(self):
        self.assertEqual(self.lease.reap('t'), ['s'])
        self.assert_no_round_charged()

    def test_expired_unregistered_session_taken_over_without_charge(self):
        receipt = recover_task(store=self.store, evidence=self.evidence, ids=self.ids,
                               task_id='t', clock=self.clock, metering=False)
        attempt = receipt['attempts'][0]
        self.assertEqual(attempt['basis'], 'legacy_expired_unregistered')
        self.assertTrue(attempt['accounting']['unstarted'])
        self.assert_no_round_charged()

    def test_expiry_does_not_erase_observed_execution(self):
        self.runtime.append({'phase': 'finished', 'cleanup_confirmed': True})
        self.assertEqual(self.lease.reap('t'), ['s'])
        self.assertTrue(self.repo.load('session_accounting', 's')[0]['round_debited'])

    def _check_replay_retry(self, failed_phase, error_number=errno.EMFILE):
        self.repo.save(MESSAGES, 'msg-1', {'task_id': 't', 'status': 'queued'}, 0)
        self.runtime.append({'phase': 'finished', 'cleanup_confirmed': True})
        read = self.evidence.read_bytes

        def busy_read(task_id, evidence_id):
            if evidence_id == f's-process-{failed_phase}':
                raise OSError(error_number, 'temporary receipt read failure')
            return read(task_id, evidence_id)

        with patch.object(self.evidence, 'read_bytes', side_effect=busy_read):
            with self.assertRaises(RepositoryBusy):
                self.lease.reap('t')
        self.assertEqual(self.store.load_session('s').record.status, statuses.SESSION_RUNNING)
        self.assertIsNone(self.repo.load('session_accounting', 's'))
        self.assertEqual(self.repo.load(MESSAGES, 'msg-1')[0]['status'], 'queued')
        self.assertEqual(self.lease.reap('t'), ['s'])
        self.assertEqual(self.repo.load(MESSAGES, 'msg-1')[0]['status'], 'delivered')
        self.assertEqual(self.lease.reap('t'), [])
        self.assertEqual(self.repo.load(MESSAGES, 'msg-1')[1], 2)

    def test_unreadable_submission_defers_release(self):
        self.runtime.append({'phase': 'input_submitted', 'initial_ids': ['msg-1']})
        self._check_replay_retry('input_submitted')

    def test_invalid_receipt_is_not_an_end_of_replay_marker(self):
        self.runtime.append({'phase': 'finished', 'cleanup_confirmed': True})
        self.evidence.put('t', 's-process-input_submitted', b'null', kind='session_runtime')
        with self.assertRaisesRegex(ValueError, 'Invalid input_submitted receipt'):
            self.lease.reap('t')
        self.assertEqual(self.store.load_session('s').record.status, statuses.SESSION_RUNNING)
        self.assertIsNone(self.repo.load('session_accounting', 's'))

    def test_read_error_preserves_observed_usage_across_retry(self):
        usage = UsageRecord(input_tokens=23, cached_input_tokens=0, output_tokens=5, cost_usd=0.01, complete=True)
        self.runtime.append({'phase': 'result', 'usage': usage.as_dict(), 'elapsed_s': 3.5, 'cleanup_confirmed': True})
        self.runtime.append({'phase': 'input_submitted', 'initial_ids': ['msg-1']})
        self._check_replay_retry('input_submitted', errno.EIO)
        accounting = self.repo.load('session_accounting', 's')[0]
        self.assertEqual(accounting['usage'], usage.as_dict())
        self.assertEqual(accounting['elapsed_s'], 3.5)
        self.assertEqual(self.store.load_budget('t')[0]['spent']['rounds'], 1)

    def test_unreadable_middle_receipt_does_not_hide_later_acknowledgement(self):
        for phase, event in (('input_steer', 'sending'), ('input_steer-2', 'failed'),
                             ('input_steer-3', 'acknowledged')):
            self.runtime.append({'phase': phase, 'event': event, 'message_id': 'msg-1'})
        self._check_replay_retry('input_steer-2')

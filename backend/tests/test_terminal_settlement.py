"""Terminal receipts, summaries and archived stream diagnostics."""

import io
import json
import tempfile
import unittest
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from plumb.cli.i18n import restore_lang_state, set_lang, snapshot_lang_state
from plumb.cli.main import main
from plumb.cli.terminal_chat import ChatController
from plumb.cli.terminal_render import Transcript
from plumb.cli.ui_core import ChatUICore
from plumb.cli.view_model import build_research_view_model
from plumb.contracts.budget import Budget
from plumb.kernel.ledger import BudgetLedger
from plumb.kernel.records import Task
from plumb.kernel.store import Stored
from plumb.persistence.dialogue_runtime import stream_frames as dialogue_frames
from plumb.persistence.evidence_store import EvidenceStore
from plumb.persistence.session_runtime import stream_frames
from plumb.persistence.write_gate import RepositoryBusy, run_settlement_write
from plumb.service.facade import build_service


@contextmanager
def deferred_final(store, *, busy_first_reconcile=False):
    transaction = store.transaction
    attempts = []

    def busy(*args, **kwargs):
        label = kwargs.get('label')
        if label == 'scheduler.finish_invocation':
            raise RepositoryBusy('final write busy')
        if label == 'scheduler.reconcile_pending_final':
            attempts.append(label)
            if busy_first_reconcile and len(attempts) == 1:
                raise RepositoryBusy('retry busy')
        return transaction(*args, **kwargs)

    with (
        mock.patch.object(store, 'transaction', side_effect=busy),
        mock.patch('plumb.service.scheduler.run_settlement_write', partial(run_settlement_write, backoffs=(0,))),
    ):
        yield attempts


class TerminalSettlementTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(restore_lang_state, snapshot_lang_state())
        set_lang('en')
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def service(self, task_id):
        ws = self.root / task_id
        ws.mkdir()
        svc = build_service(
            db_path=ws / 'plumb.db', evidence_root=ws / 'evidence', product_id='demo',
            executor=SimpleNamespace(), mount=lambda **_: {'experts': []},
        )
        self.addCleanup(svc.shutdown_worker)
        svc._store.create_task(Task(task_id, 'demo', 'prompt', 'authorized', 'simulation_only', status='running'))
        svc._store.save_budget(task_id, BudgetLedger(Budget(unlimited=True)).as_dict(), 0)
        return svc

    def test_json_continue_keeps_dispatch_failure_during_pause_and_cancel(self):
        for action, status in (('pause', 'pausing'), ('cancel', 'cancelling')):
            with self.subTest(action=action):
                tid = f'task-{action}'
                svc = self.service(tid)
                observed = []

                def dispatch(task_id, _mode, _opts):
                    requests = getattr(svc._scheduler, action)(task_id)['requests']
                    observed.append((requests[0]['status'], requests[0]['settled']))
                    raise RuntimeError('dispatch failed')

                svc._scheduler.dispatch = dispatch
                out = io.StringIO()
                with deferred_final(svc._store, busy_first_reconcile=True) as attempts:
                    rc = main(['--workspace', str(self.root / tid), 'continue', tid],
                              service_factory=lambda _args: svc, out=out)
                self.assertEqual(observed, [(status, False)])
                self.assertEqual(len(attempts), 2)
                self.assertEqual(rc, 1)
                self.assertEqual(json.loads(out.getvalue()), {'ok': False, 'error': 'dispatch failed'})
                receipt, = svc._scheduler.status(tid)['requests']
                self.assertIs(receipt['settled'], True)
                self.assertEqual(receipt['error'], 'dispatch failed')

    def test_continue_during_backoff_saves_one_final_summary(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                tid = f'task-{int(fail)}'
                svc = self.service(tid)
                cid = svc.new_conversation(title='prompt')['conversation_id']
                svc.bind_conversation(cid, tid)
                term = SimpleNamespace(_service=lambda: svc, args=SimpleNamespace(workspace=str(self.root)))
                chat = ChatController(term)
                chat._open(svc.open_conversation(cid))

                def dispatch(task_id, _mode, _opts):
                    task = svc._store.load_task(task_id)
                    svc._store.save_task(Stored(task.record.with_status('completed'), task.revision))
                    if fail:
                        raise RuntimeError('dispatch failed')
                    return {'status': 'completed'}

                svc._scheduler.dispatch = mock.Mock(side_effect=dispatch)
                with deferred_final(svc._store) as attempts:
                    chat._launch(tid)
                    self.assertTrue(chat.done.wait(timeout=5))
                    chat.poll()
                    self.assertTrue(chat._pending_run_finish['run_settlement_pending'])
                    chat._settlement_reconcile_next_at = float('inf')
                    chat.continue_run()
                    chat.poll()
                self.assertEqual(len(attempts), 1)
                svc._scheduler.dispatch.assert_called_once()
                self.assertIsNone(chat._pending_run_finish)
                self.assertFalse(chat.run_settlement_pending)
                self.assertEqual(chat.run_error, 'dispatch failed' if fail else None)
                messages = svc.open_conversation(cid)['messages']
                summary, = [row['text'] for row in messages if row['kind'] == 'summary']
                self.assertNotIn('Dispatch receipt pending', summary)
                self.assertNotIn('final write busy', summary)
                self.assertEqual('Execution failed: dispatch failed' in summary, fail)

    def pending_run(self, tid, dispatch):
        svc = self.service(tid)
        cid = svc.new_conversation(title='prompt')['conversation_id']
        svc.bind_conversation(cid, tid)
        term = SimpleNamespace(_service=lambda: svc, args=SimpleNamespace(workspace=str(self.root)))
        chat = ChatController(term)
        chat._open(svc.open_conversation(cid))
        svc._scheduler.dispatch = dispatch
        with deferred_final(svc._store):
            chat._launch(tid)
            self.assertTrue(chat.done.wait(timeout=5))
            chat.poll()
        return svc, chat

    def test_continue_keeps_waiting_if_the_same_receipt_is_still_pending(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                dispatch = mock.Mock(side_effect=RuntimeError('dispatch failed') if fail else None, return_value={})
                svc, chat = self.pending_run(f'task-pending-{int(fail)}', dispatch)
                owner = chat._pending_settlement_owner
                self.assertEqual(owner is None, fail)
                with (
                    mock.patch.object(svc._scheduler, 'reconcile_pending', return_value=[]),
                    mock.patch.object(chat, '_launch') as launch,
                    mock.patch.object(svc, 'takeover') as takeover,
                ):
                    with self.assertRaisesRegex(ValueError, 'Dispatch receipt still pending') as raised:
                        chat.continue_run()
                    if fail:
                        self.assertIn('dispatch failed', str(raised.exception))
                    launch.assert_not_called()
                    takeover.assert_not_called()
                self.assertEqual(chat._pending_settlement_owner, owner)
                self.assertTrue(chat.run_settlement_pending)
                self.assertIsNotNone(chat._pending_run_finish)
                chat._settlement_reconcile_next_at = 0
                chat.poll()
                self.assertFalse(chat.run_settlement_pending)
                self.assertEqual(chat.run_error, 'dispatch failed' if fail else None)
                dispatch.assert_called_once()

    def test_summary_busy_on_continue_preserves_the_original_failure(self):
        dispatch = mock.Mock(side_effect=RuntimeError('dispatch failed'))
        svc, chat = self.pending_run('task-summary', dispatch)
        submission = chat._pending_run_finish['submission_id']
        with (
            mock.patch.object(svc, 'record_reply', side_effect=RepositoryBusy('summary busy')),
            mock.patch.object(chat, '_launch') as launch,
        ):
            chat.continue_run()
            chat.continue_run()
            launch.assert_not_called()
        self.assertEqual(chat._pending_run_finish['submission_id'], submission)
        chat._pending_run_finish_next_at = 0
        chat.poll()
        messages = svc.open_conversation(chat.conversation['conversation_id'])['messages']
        summary, = [row['text'] for row in messages if row['kind'] == 'summary']
        self.assertIn('Execution failed: dispatch failed', summary)
        self.assertNotIn('Dispatch receipt pending', summary)
        dispatch.assert_called_once()

    def test_completed_continue_distinguishes_summary_retry_and_failure(self):
        for busy in (True, False):
            with self.subTest(busy=busy):
                tid = f'task-finish-{int(busy)}'
                dispatch = mock.Mock(side_effect=RuntimeError('original fault'))
                svc, chat = self.pending_run(tid, dispatch)
                task = svc._store.load_task(tid)
                svc._store.save_task(Stored(task.record.with_status('completed'), task.revision))
                error = RepositoryBusy('summary busy') if busy else OSError('history unavailable')
                with (
                    mock.patch.object(svc, 'record_reply', side_effect=error),
                    mock.patch.object(chat, 'notice') as notice,
                    mock.patch.object(chat, '_launch') as launch,
                ):
                    chat.continue_run()
                launch.assert_not_called()
                dispatch.assert_called_once()
                text = notice.call_args.args[0]
                self.assertIn('original fault', text)
                self.assertNotIn('finalization receipts reconciled', text)
                self.assertNotIn('final write busy', text)
                vm = build_research_view_model(chat)
                if busy:
                    self.assertIn('still being saved', text)
                    self.assertIn('Saving run summary', vm.mode_label)
                    self.assertIsNotNone(chat._pending_run_finish)
                else:
                    alerts = '\n'.join(call.args[0] for call in notice.call_args_list)
                    self.assertEqual(alerts.count('history unavailable'), 1)
                    self.assertIn('Failed to record run summary:', alerts)
                    self.assertNotIn('history unavailable', text)
                    self.assertIn('summary was not saved', vm.mode_label)
                    self.assertIsNone(chat._pending_run_finish)

    def test_delayed_failure_stays_with_the_original_task_and_conversation(self):
        for same_chat in (False, True):
            with self.subTest(same_chat=same_chat):
                svc = self.service(f'task-a-{int(same_chat)}')
                cid = svc.new_conversation(title='A')['conversation_id']
                svc.bind_conversation(cid, f'task-a-{int(same_chat)}')
                term = SimpleNamespace(_service=lambda: svc, args=SimpleNamespace(workspace=str(self.root)))
                chat = ChatController(term)
                chat.resume(cid)
                chat._pending_run_finish = {
                    'conversation_id': cid, 'task_id': chat.task_id,
                    'cached_summary': 'A summary only', 'submission_id': 'summary-A',
                }
                with mock.patch.object(svc, 'record_reply', side_effect=RepositoryBusy('first write busy')):
                    self.assertFalse(chat._flush_pending_run_finish(svc))
                chat._pending_run_finish_next_at = float('inf')
                svc._store.create_task(Task('task-b', 'demo', 'prompt', 'authorized', 'simulation_only', status='completed'))
                svc._store.save_budget('task-b', BudgetLedger(Budget(unlimited=True)).as_dict(), 0)
                next_cid = cid if same_chat else svc.new_conversation(title='B')['conversation_id']
                svc.bind_conversation(next_cid, 'task-b', replace_current=same_chat)
                chat.resume(next_cid)
                self.assertEqual(build_research_view_model(chat).mode_kind, 'done')
                with (
                    mock.patch.object(svc, 'continue_conversation', return_value=svc.status('task-b')),
                    mock.patch.object(svc, 'record_reply', side_effect=OSError('A write failed')) as save,
                    mock.patch.object(chat, 'notice') as notice,
                    mock.patch.object(chat, '_launch') as launch,
                ):
                    chat.continue_run()
                launch.assert_not_called()
                self.assertEqual(save.call_args.args[:2], (cid, 'A summary only'))
                self.assertEqual(save.call_args.kwargs['task_id'], f'task-a-{int(same_chat)}')
                self.assertEqual(chat.summary_persist_error, 'A write failed')
                self.assertNotIn('A write failed', '\n'.join(call.args[0] for call in notice.call_args_list))
                self.assertNotIn('local-summary-A', chat.transcript.entries)
                self.assertNotIn('not saved', build_research_view_model(chat).mode_label)

    def test_reopened_chat_shows_only_reconciled_errors_and_outstanding_receipts(self):
        svc = self.service('task-reopen')
        cid = svc.new_conversation(title='history')['conversation_id']
        svc.bind_conversation(cid, 'task-reopen')
        chat = ChatController(SimpleNamespace(_service=lambda: svc, args=SimpleNamespace(workspace=str(self.root))))
        chat._open(svc.open_conversation(cid), historical_resume=True)
        state = {
            'task_id': 'task-reopen', 'status': 'completed', 'settlement_reconciled': True,
            'reconciled_invocations': ['dispatch-2'],
            'scheduler': {'requests': [
                {'invocation_id': 'dispatch-1', 'settled': True, 'error': 'old fault'},
                {'invocation_id': 'dispatch-2', 'settled': True, 'error': 'current fault'},
                {'invocation_id': 'dispatch-3', 'settled': False, 'status': 'running'},
            ]},
            'settlement': {'cleanup': {'status': 'unknown', 'cleanup_confirmed': None}},
        }
        with (
            mock.patch.object(svc, 'continue_conversation', return_value=state),
            mock.patch.object(chat, 'notice') as notice,
            mock.patch.object(chat, '_launch') as launch,
        ):
            chat.continue_run()
        launch.assert_not_called()
        text = notice.call_args.args[0]
        self.assertIn('current fault', text)
        self.assertIn('dispatch-2', text)
        self.assertNotIn('old fault', text)
        self.assertIn('receipts are still pending', text)
        self.assertIn('Cleanup status is unknown', text)
        vm = build_research_view_model(chat)
        self.assertEqual(vm.mode_kind, 'settlement_waiting')
        self.assertIn('Cleanup status unknown', [pill.label for pill in vm.settlement_pills])

    @mock.patch('plumb.cli.ui_core.time.monotonic', return_value=90.0)
    def test_cached_title_tracks_summary_owner_and_late_failure_without_task_poll(self, _clock):
        chat = ChatController(SimpleNamespace())
        chat.conversation = {'conversation_id': 'current', 'task_id': 'task-1', 'messages': []}
        chat.state = {'task_id': 'task-1', 'status': 'completed'}
        core = ChatUICore(chat)
        self.assertEqual(core.view_model(now=90).mode_kind, 'done')
        chat.summary_persist_error = 'history unavailable'
        chat._summary_error_owner = ('task-1', 'current')
        self.assertIn('summary was not saved', core.active_view_model().mode_label)
        chat._summary_error_owner = ('task-1', 'other')
        self.assertNotIn('not saved', core.view_model(now=90.2).mode_label)
        chat._pending_run_finish = {'task_id': 'task-1', 'conversation_id': 'other'}
        self.assertEqual(core.view_model(now=90.3).mode_kind, 'done')
        chat._pending_run_finish['conversation_id'] = 'current'
        self.assertIn('Saving run summary', core.active_view_model().mode_label)

    def test_terminal_response_hides_previous_slots_and_cached_animation_until_refresh(self):
        svc = self.service('task-slots')
        cid = svc.new_conversation(title='history')['conversation_id']
        svc.bind_conversation(cid, 'task-slots')
        chat = ChatController(SimpleNamespace(_service=lambda: svc, args=SimpleNamespace(workspace=str(self.root))))
        chat._open(svc.open_conversation(cid))
        prior_members = [
            {'agent_id': 'agent-1', 'role': 'expert', 'expert_id': 'surface_mapper', 'status': 'running',
             'current_session_id': 'session-1'},
            {'agent_id': 'agent-2', 'role': 'expert', 'expert_id': 'report_writer', 'status': 'running',
             'settlement_busy_pending': True},
        ]
        chat.agents = prior_members
        core = ChatUICore(chat)
        before = core.view_model(now=90)
        self.assertEqual(before.active_count, 1)
        self.assertEqual(len(before.slots), 2)
        previous_rows = core._cached_expert_rows
        state = {'task_id': chat.task_id, 'status': 'completed', 'settlement_reconciled': True}
        with (
            mock.patch.object(svc, 'continue_conversation', return_value=state),
            mock.patch.object(chat, 'notice') as notice,
        ):
            chat.continue_run()
        self.assertNotIn('receipts are still pending', notice.call_args.args[0])
        direct = build_research_view_model(chat)
        precomputed = build_research_view_model(chat, rows=previous_rows)
        refreshed = core.view_model(now=91)
        with mock.patch('plumb.cli.expert_projection.expert_rows') as project:
            cached = core.view_model(now=91.25)
            project.assert_not_called()
        for vm in (direct, precomputed, refreshed, cached):
            self.assertEqual(vm.mode_kind, 'done')
            self.assertEqual((vm.slots, vm.active_count, vm.overflow_active, vm.total_experts), ((), 0, 0, 0))
            self.assertEqual((vm.spinner, vm.elapsed), ('●', ''))
        self.assertIs(chat.agents, prior_members)
        self.assertEqual(chat.agents[0]['current_session_id'], 'session-1')
        self.assertTrue(chat.agents[1]['settlement_busy_pending'])

    def test_completed_chat_keeps_cleanup_and_historical_failure_separate(self):
        set_lang('zh')
        svc = self.service('task-completed')
        cid = svc.new_conversation(title='history')['conversation_id']
        svc.bind_conversation(cid, 'task-completed')
        chat = ChatController(SimpleNamespace(_service=lambda: svc, args=SimpleNamespace(workspace=str(self.root))))
        chat._open(svc.open_conversation(cid))
        state = {
            'task_id': 'task-completed', 'status': 'completed',
            'settlement_reconciled': True,
            'settlement': {'cleanup': {'status': 'confirmed', 'cleanup_confirmed': True}},
            'scheduler': {'requests': [{'invocation_id': 'dispatch-old', 'settled': True, 'error': 'stale'}]},
        }
        with (
            mock.patch.object(svc, 'continue_conversation', return_value=state),
            mock.patch.object(chat, 'notice') as notice,
            mock.patch.object(chat, '_launch') as launch,
        ):
            chat.continue_run()
            self.assertEqual(build_research_view_model(chat).mode_kind, 'done')
            self.assertNotIn('stale', notice.call_args.args[0])
            self.assertNotIn('清理', notice.call_args.args[0])
            self.assertNotIn('待确认', notice.call_args.args[0])
            state['cleanup_pending'] = {'blocked': True, 'dependency_only': True}
            state['settlement']['cleanup'] = {'status': 'unconfirmed', 'cleanup_confirmed': False}
            chat.continue_run()
            self.assertIn('清理尚未确认', notice.call_args.args[0])
            self.assertNotIn('其他任务', notice.call_args.args[0])
            vm = build_research_view_model(chat)
            self.assertIn('远端清理未确认', [pill.label for pill in vm.settlement_pills])
            state['settlement']['cleanup'] = {'status': 'confirmed', 'cleanup_confirmed': True}
            state['cleanup_pending'] = {'blocked': True}
            chat.continue_run()
        launch.assert_not_called()
        self.assertIn('清理尚未确认', notice.call_args.args[0])
        self.assertNotIn('全部完结', notice.call_args.args[0])
        vm = build_research_view_model(chat)
        self.assertEqual(vm.mode_kind, 'cleanup')
        self.assertIn('远端清理未确认', [pill.label for pill in vm.settlement_pills])

    def test_legacy_read_retries_io_and_reports_corrupt_frame_once(self):
        for dialogue in (False, True):
            with self.subTest(dialogue=dialogue):
                evidence = EvidenceStore(self.root)
                owner, sid = ('conversation', 'turn') if dialogue else ('task', 'session')
                put = evidence.put_conversation if dialogue else evidence.put
                for seq in range(1, 5):
                    body = {
                        'kind': 'message', 'event': 'completed', 'wall': seq, 'session_id': sid,
                        'text': f'part-{seq}', 'public_text': f'part-{seq}',
                    }
                    raw = b'{' if seq == 3 else json.dumps(body).encode()
                    kind = 'dialogue_runtime' if dialogue else 'session_runtime'
                    put(owner, f'{sid}-process-stream-{seq}', raw, kind=kind)

                def poll(cursors):
                    if not dialogue:
                        return stream_frames(evidence, owner, cursors)
                    result = dialogue_frames(evidence, owner, cursors)
                    return result['events'], result['cursors']

                name = 'read_conversation' if dialogue else 'read_bytes'
                read = getattr(evidence, name)

                def flaky(identifier, frame):
                    if frame.endswith('-2'):
                        raise OSError('temporary read failure')
                    return read(identifier, frame)

                with mock.patch.object(evidence, name, side_effect=flaky):
                    first, cursors = poll(None)
                self.assertEqual(cursors, {sid: 1})
                rest, cursors = poll(cursors)
                self.assertEqual([row['seq'] for row in first + rest], [1, 2, 3, 4])
                self.assertEqual(rest[1]['event'], 'stream_gap')
                self.assertEqual(rest[2]['text'], 'part-4')
                self.assertEqual(cursors, {sid: 4})
                self.assertEqual(poll(cursors), ([], cursors))
                transcript = Transcript()
                transcript.ingest_frames(first + rest)
                visible = [entry.text for entry in transcript.visible()]
                self.assertIn(f'Skipped corrupt frame 3 in stream {sid}.', visible)
                self.assertIn('part-4', visible)

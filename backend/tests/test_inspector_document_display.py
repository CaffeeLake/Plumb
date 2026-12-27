"""Exercise document selection with local fixtures and a simulated clipboard."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from plumb.cli.chat_ui import ChatUI
from plumb.cli.i18n import restore_lang_state, set_lang, snapshot_lang_state
from plumb.cli.inspector_documents import document_blocks
from plumb.cli.inspector_drawer import InspectorDrawerState
from plumb.cli.inspector_viewport import navigation_lines
from plumb.cli.ui_keymap import _bind_inspector_drawer


def _member(owner, session, artifacts=()):
    return {
        'agent_id': owner, 'expert_id': owner, 'task_id': 'task-1', 'role': 'expert',
        'label': owner, 'status': 'completed',
        'work_orders': [{
            'work_order_id': 'work-' + owner, 'session_ids': [session],
            'status': 'accepted', 'artifacts': list(artifacts),
        }],
    }


class InspectorDocumentsTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(restore_lang_state, snapshot_lang_state())
        set_lang('en')
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.exports = Path(tmp.name) / 'terminal-exports'
        self.body = '{"quarter": 4, "notes": "汇总"}\n'
        self.read = Mock(return_value={'text': self.body})
        service = SimpleNamespace(agent_artifact=self.read)
        terminal = SimpleNamespace(_service=lambda: service, args=SimpleNamespace(workspace=tmp.name))
        self.file = {'artifact_ref': 'document-1', 'relative_path': 'quarterly.json', 'media_type': 'application/json'}
        self.stage = {'delivery_id': 'issue-7', 'session_id': 'session-9', 'artifacts': [self.file.copy()]}
        self.agents = [_member('reader', 'session-3'), _member('writer', 'session-9', [self.file])]
        self.state = {'task_id': 'task-1', 'stage_deliveries': [self.stage]}
        self.controller = SimpleNamespace(
            task_id='task-1', agents=self.agents, state=self.state, terminal=terminal,
            transcript=None, state_version=0,
        )
        self.drawer = InspectorDrawerState(self.controller)
        self.drawer.open_drawer(section='artifacts', agent_id='reader')
        self.drawer.viewport.following = False

    def select(self, prefix):
        self.drawer.refresh(detail_width=80, force=True)
        viewport = self.drawer.viewport
        viewport.cursor = next(start for key, start, _ in viewport.block_spans if key.startswith(prefix))
        return viewport.current_block

    def transfer(self):
        before = set(self.exports.glob('*'))
        with patch('plumb.cli.inspector_drawer.copy_record') as copy:
            self.drawer.copy_selected()
        copy.assert_called_once()
        message = self.drawer.export_selected()
        files = set(self.exports.glob('*')) - before
        self.assertEqual(len(files), 1, message)
        path = files.pop()
        self.assertEqual(copy.call_args.args[0].encode(), path.read_bytes())
        return path, message

    def test_pinned_and_member_rows_use_the_same_task_owner_and_file(self):
        for prefix in ('stage:', 'art:'):
            block = self.select(prefix)
            self.assertEqual(self.drawer.selected_agent_id, 'reader')
            self.assertEqual(block['artifacts'][0]['agent_id'], 'writer')
            self.drawer.activate_current()
            self.read.assert_called_once_with('task-1', 'writer', 'document-1')
            self.read.reset_mock()
            self.assertEqual(self.drawer.artifact_preview[2], self.body)
            path, _ = self.transfer()
            self.assertEqual(path.suffix, '.json')
            self.assertEqual(path.read_text(), self.body)
            self.drawer.handle_escape()

    def test_unopened_list_exports_only_a_markdown_description(self):
        for prefix in ('stage:', 'art:'):
            block = self.select(prefix)
            self.drawer.status_message = ''
            self.assertIn('export description', self.drawer.render_footer_hint(96)[0][1])
            path, message = self.transfer()
            self.assertIn('description', message)
            self.assertEqual(path.suffix, '.md')
            self.assertTrue(path.name.startswith('description-'))
            self.assertEqual(path.read_text(), block['markdown'])
        self.read.assert_not_called()

    def test_timeline_link_keeps_its_rendered_owner_across_navigation(self):
        self.drawer.open_drawer(section='experts', agent_id='writer')
        block = self.select('accepted:')
        self.assertEqual(block['artifacts'][0]['task_id'], 'task-1')
        self.drawer.select_agent_by_id('reader')
        self.drawer.activate_current()
        self.read.assert_called_once_with('task-1', 'writer', 'document-1')
        self.drawer.open_artifact({'reference': 'document-1'})
        self.assertIsNone(self.drawer.artifact_preview)
        self.read.assert_called_once()

    def test_foreign_work_with_the_same_session_cannot_supply_a_file_or_owner(self):
        self.agents[1]['work_orders'][0]['task_id'] = 'task-2'
        row = self.select('stage:')
        self.assertIsNone(row['artifacts'][0]['agent_id'])
        self.assertFalse(any(k.startswith('art:') for k in self.drawer.viewport.blocks_by_key))
        self.drawer.activate_current()
        self.read.assert_not_called()

    def test_unknown_ambiguous_and_missing_identifiers_never_fall_back_to_selection(self):
        self.agents.append(_member('other', 'session-9'))
        self.agents.append(_member('unnamed', None))
        for session in ('unknown', None, 'session-9'):
            self.stage['session_id'] = session
            row = self.select('stage:')
            self.assertIn('Description only', row['markdown'])
            self.drawer.activate_current()
            self.assertIsNone(self.drawer.artifact_preview)
        self.stage.update(session_id='session-3', artifacts=[{'path': '/display/only.json'}])
        self.select('stage:')
        self.drawer.activate_current()
        self.assertIsNone(self.drawer.artifact_preview)
        self.read.assert_not_called()

    def test_different_task_rows_and_delayed_results_are_ignored(self):
        row = self.select('stage:')['artifacts'][0]
        self.drawer.open_artifact({**row, 'task_id': 'task-2'})
        self.stage['task_id'] = 'task-2'
        blocks = document_blocks(self.agents, (), self.state, 'task-1')
        self.assertFalse(any(b['key'].startswith('stage:') for b in blocks))
        self.assertEqual(document_blocks(self.agents, (), self.state, 'task-2')[0]['key'], 'stale')
        self.read.assert_not_called()

        def switch(*_):
            self.controller.task_id = 'task-2'
            return {'text': 'late content'}

        self.read.side_effect = switch
        self.drawer.open_artifact(row)
        self.assertIsNone(self.drawer.artifact_preview)
        self.drawer.export_selected()
        self.assertFalse(self.exports.exists())

    def test_a_queued_read_cannot_replace_a_new_selection_or_reopen_a_closed_drawer(self):
        row = self.select('stage:')['artifacts'][0]
        pending = self.drawer.prepare_artifact_read(row)
        self.drawer.open_artifact({**row, 'reference': 'new'})
        pending()
        self.read.assert_called_once_with('task-1', 'writer', 'new')
        pending = self.drawer.prepare_artifact_read(row)
        self.drawer.close_drawer()
        pending()
        self.assertIsNone(self.drawer.artifact_preview)
        self.read.assert_called_once()

    def test_copy_and_export_keys_capture_the_selected_row_before_background_work(self):
        actions, handlers = [], {}
        keyboard = SimpleNamespace(add=lambda key, **_: lambda fn: handlers.setdefault(key, fn))
        ui = SimpleNamespace(
            core=SimpleNamespace(inspector=self.drawer), app=Mock(),
            _spawn_bg_action=lambda label, fn, **kw: actions.append((fn, kw)),
        )
        _bind_inspector_drawer(keyboard, ui, SimpleNamespace(in_drawer=True))
        block = self.select('stage:')
        handlers['c'](None)
        handlers['x'](None)
        self.select('art:')
        self.drawer.activate_current()
        with patch('plumb.cli.inspector_drawer.copy_record') as copy:
            for action, _ in actions:
                action()
            copy.assert_called_once_with(block['markdown'])
        path, = self.exports.iterdir()
        self.assertEqual(path.suffix, '.md')
        self.assertEqual(path.read_text(), block['markdown'])
        self.drawer.handle_escape()
        self.select('art:')
        handlers['enter'](None)
        read, callbacks = actions[-1]
        self.drawer.close_drawer()
        read()
        self.assertIsNone(callbacks.get('on_finally'))
        self.assertIsNone(self.drawer.artifact_preview)

    def test_queued_transfer_cancels_when_the_task_changes(self):
        self.select('art:')
        self.drawer.activate_current()
        copy = self.drawer.prepare_transfer()
        export = self.drawer.prepare_transfer(export=True)
        self.controller.task_id = 'other'
        with patch('plumb.cli.inspector_drawer.copy_record') as clipboard:
            copy()
            export()
            clipboard.assert_not_called()
        self.assertFalse(self.exports.exists())
        self.drawer.refresh(detail_width=80)
        self.assertIsNone(self.drawer.artifact_preview)

    def test_background_updates_respect_search_and_closed_drawer_focus(self):
        ui = SimpleNamespace(core=SimpleNamespace(inspector=self.drawer), app=Mock(), search_input=object())
        self.drawer.searching = True
        ChatUI._focus_drawer_pane(ui)
        ui.app.layout.focus.assert_called_once_with(ui.search_input)
        self.drawer.close_drawer()
        ChatUI._focus_drawer_pane(ui)
        ui.app.layout.focus.assert_called_once()

    def test_empty_text_binary_and_a_real_markdown_filename(self):
        row = self.select('art:')['artifacts'][0]
        self.read.return_value = {'text': ''}
        self.drawer.open_artifact({**row, 'name': 'empty.txt'})
        self.assertIn('Empty file', self.drawer.artifact_preview[1])
        empty, _ = self.transfer()
        self.assertEqual(empty.read_bytes(), b'')
        self.read.return_value = {'binary': True, 'bytes': 187}
        self.drawer.open_artifact({**row, 'name': 'long' * 20 + '.bin'})
        description, message = self.transfer()
        self.assertIn('description', message)
        self.assertEqual(description.suffix, '.md')
        self.assertTrue(description.name.startswith('description-'))
        self.assertIn('187 bytes', description.read_text())
        self.read.return_value = {'text': 'actual notes'}
        self.drawer.open_artifact({**row, 'name': 'notes-description.md'})
        actual, message = self.transfer()
        self.assertTrue(message.startswith('Exported safely'))
        self.assertEqual(actual.read_text(), 'actual notes')

    def test_failed_read_does_not_export_previous_preview(self):
        row = self.select('art:')['artifacts'][0]
        self.drawer.open_artifact(row)
        self.drawer.refresh(detail_width=80)
        self.read.return_value = {'error': 'unavailable'}
        self.drawer.open_artifact(row)
        self.assertIsNone(self.drawer.artifact_preview)
        self.assertIn('unavailable', self.drawer.status_message)
        self.drawer.export_selected()
        self.assertFalse(self.exports.exists())

    def test_log_selection_with_attachments_transfers_the_record(self):
        block = {
            'key': 'log-1', 'markdown': 'short log', 'artifacts': [{'name': 'quarterly.json'}],
            'raw_record': {'text': 'only received text', 'item': {'result': {'has_more': True}}},
        }
        self.drawer.viewport.set_blocks([block], width=72)
        self.assertNotIn('export description', self.drawer.render_footer_hint(120)[0][1])
        path, _ = self.transfer()
        saved = json.loads(path.read_text())
        self.assertEqual(saved['task_id'], 'task-1')
        self.assertEqual(saved['text'], 'only received text')
        self.assertIn('More pages', saved['source_note'])

    def test_small_viewport_keeps_all_navigation_targets(self):
        sections = [('experts', 'Members'), ('artifacts', 'Files'), ('report', 'Report'), ('trace', 'Trace')]
        lines, targets = navigation_lines(sections, 'experts', 'nav', [{'name': 'Writer'}], 0, width=20, rows=4)
        self.assertEqual(len(lines), 4)
        self.assertEqual(targets, [('section', key) for key, _ in sections])

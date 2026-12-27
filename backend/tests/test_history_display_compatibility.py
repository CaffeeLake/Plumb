"""Read-only navigation in historical conversations, independent of the active UI language."""

from types import SimpleNamespace
import unittest
from unittest.mock import patch

from plumb.cli.composer import mention_candidates
from plumb.cli.i18n import restore_lang_state, set_lang, snapshot_lang_state
from plumb.cli.research_members import member_name
from plumb.cli.terminal_chat import ChatController
from plumb.cli.ui_core import ChatUICore


def _member(number, expert_id='surface_mapper', **extra):
    return {'agent_id': f'agent-{number}', 'expert_id': expert_id, 'role': 'expert', **extra}


class HistoryDisplayCompatibilityTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(restore_lang_state, snapshot_lang_state())
        self.controller = ChatController(SimpleNamespace())
        self.controller.agents = [_member(1, label='Previous title')]

    def mentions(self, text):
        document = SimpleNamespace(text_before_cursor=text)
        start, matches = mention_candidates(document, lambda: self.controller.agents)
        return start, [token for token, _ in matches]

    def test_inspect_resolves_saved_and_bilingual_names_across_language_switches(self):
        for lang, name in (
            ('en', '攻击面'), ('zh', 'surface mapper'), ('en', 'Previous title'),
            ('zh', 'surface_mapper'), ('en', '@agent-1'),
        ):
            with self.subTest(lang=lang, name=name):
                set_lang(lang)
                self.controller.submit('/inspect ' + name)
                self.assertEqual(self.controller.agent_id, 'agent-1')
                self.assertEqual(self.controller.details_request, 'timeline')
                self.controller.select_agent('main')

    def test_mentions_replace_only_the_typed_name_and_keep_the_member_id(self):
        for lang, name in (('en', '攻击面'), ('zh', 'Surface Map'), ('zh', 'previous title'), ('en', 'agent-1')):
            set_lang(lang)
            self.assertEqual(self.mentions('Notes @' + name), (-len(name) - 1, ['@agent-1']))
        self.assertEqual(self.mentions('@agent-1 '), (None, []))
        self.assertEqual(self.mentions('user@example.org'), (None, []))
        self.assertEqual(self.mentions('@Surface\nMapper'), (None, []))

    def test_only_existing_members_are_searchable_and_duplicates_require_a_choice(self):
        set_lang('zh')
        self.controller.agents += [_member(2), _member(3, 'conductor', role='lead')]
        self.controller.submit('/inspect @agent-2')
        for name in ('Surface Mapper', '攻击面', 'surface_mapper', 'Report Writer'):
            with self.assertRaises(ValueError):
                self.controller.submit('/inspect ' + name)
            self.assertEqual(self.controller.agent_id, 'agent-2')
        self.assertEqual(self.mentions('@Surface Mapper')[1], ['@agent-1', '@agent-2'])
        self.assertEqual(self.mentions('@Report Writer')[1], [])
        self.assertEqual(self.mentions('@Leader')[1], [])
        self.controller.submit('/inspect 攻击面·1')
        self.assertEqual(self.controller.agent_id, 'agent-1')
        self.controller.submit('/inspect Surface Mapper·2')
        self.assertEqual(self.controller.agent_id, 'agent-2')
        set_lang('en')
        self.assertEqual(self.mentions('@攻击面·1')[1], ['@agent-1'])

    def test_a_saved_label_cannot_shadow_a_member_id(self):
        self.controller.agents = [_member(1, label='agent-2'), _member(2)]
        self.assertTrue(self.controller.try_fast_ui_command('/inspect @agent-2'))
        self.assertEqual(self.controller.agent_id, 'agent-2')
        self.assertEqual(self.mentions('@agent-2')[1][0], '@agent-2')

    def test_fast_inspection_rejects_ambiguous_saved_labels(self):
        self.controller.agents = [_member(1, label='Editor'), _member(2, label='Editor')]
        with self.assertRaises(ValueError):
            self.controller.try_fast_ui_command('/inspect Editor')
        self.assertIsNone(self.controller.agent_id)

    def test_fallback_names_survive_language_changes_without_adding_other_roster_members(self):
        roster = {'archive_editor': '历史编辑', 'absent_editor': '其他编辑'}
        agents = [_member(1, 'archive_editor'), _member(2, 'archive_editor', label='Editor')]
        self.controller.agents = agents
        with patch('plumb.cli.research_members._roster_names', return_value=roster):
            set_lang('zh')
            saved_names = [member_name(agent, agents) for agent in agents]
            self.assertEqual(saved_names, ['历史编辑·1', '历史编辑·2'])
            set_lang('en')
            self.assertEqual(self.mentions('@历史编辑')[1], ['@agent-1', '@agent-2'])
            self.assertEqual(self.mentions('@历史编辑·1')[1], ['@agent-1'])
            self.controller.submit('/inspect ' + saved_names[1])
            self.assertEqual(self.controller.agent_id, 'agent-2')
            self.assertEqual(self.mentions('@其他编辑')[1], [])
            with self.assertRaises(ValueError):
                self.controller.submit('/inspect 其他编辑')

    def test_history_fold_counts_lines_without_promising_a_full_transcript(self):
        core = ChatUICore(self.controller)
        lines = [[('', str(index))] for index in range(607)]
        for lang, marker in (('zh', '已折叠更早的 7 行'), ('en', 'Folded 7 earlier lines')):
            set_lang(lang)
            core.reset_for_context()
            visible = core._fold_historical_burst(lines)
            notice = visible[0][0][1]
            self.assertIn(marker, notice)
            self.assertIn('600', notice)
            self.assertNotIn('Ctrl+O', notice)
            self.assertEqual(visible[2:], lines[-600:])
            self.assertEqual(core._fold_historical_burst(lines), lines)

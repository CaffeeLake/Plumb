"""An expert timeline can expand the local log without recovering omitted source text."""

import json
import unittest

from plumb.cli.expert_content import timeline_blocks
from plumb.cli.expert_transfer import record_text
from plumb.cli.i18n import restore_lang_state, set_lang, snapshot_lang_state
from plumb.cli.scrollback import ScrollbackTranscript
from plumb.cli.terminal_render import ChatEntry, tool_text


def _entry(*, text='', **values):
    return ChatEntry(
        key='session-2:item-4', role='assistant', text=text, created_at=1, kind='tool',
        agent_id='agent-1', session_id='session-2', turn_id='turn-3', **values,
    )


def _block(entry, *, expanded=False):
    agent = {'agent_id': entry.agent_id, 'expert_id': 'editor', 'work_orders': []}
    blocks = timeline_blocks(agent, [entry], expanded=[entry.key] if expanded else [])
    return next(block for block in blocks if block['key'] == entry.key)


class LogDisplayScopeTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(restore_lang_state, snapshot_lang_state())
        set_lang('en')

    def test_folding_does_not_change_source_flags_or_exported_payload(self):
        result = {'stdout': 'line\n' * 60 + 'end of received text',
                  'document': {'truncated': True, 'next_offset': 450, 'content_omitted': True}}
        entry = _entry(item={'type': 'dynamicToolCall', 'result': result})
        for lang, labels in (
            ('en', ('Truncation indicated', 'More pages available', 'Content omitted')),
            ('zh', ('含截断标记', '还有后续页', '回执省略了内容')),
        ):
            set_lang(lang)
            folded = _block(entry)
            expanded = _block(entry, expanded=True)
            self.assertTrue(folded['expandable'])
            self.assertNotIn('end of received text', folded['markdown'])
            self.assertIn('end of received text', expanded['markdown'])
            self.assertIn('end of received text', folded['search_text'])
            payload = record_text(folded['raw_record'], 'task-7')
            self.assertEqual(payload, record_text(expanded['raw_record'], 'task-7'))
            snapshot = json.loads(payload)
            self.assertEqual(snapshot['item'], entry.item)
            self.assertEqual(snapshot['content_role'], 'recorded_tool_snapshot')
            self.assertEqual((snapshot['task_id'], snapshot['agent_id'], snapshot['session_id'],
                              snapshot['turn_id']), ('task-7', 'agent-1', 'session-2', 'turn-3'))
            for text in (folded['markdown'], expanded['markdown'], tool_text(entry),
                         tool_text(entry, expanded=True), snapshot['source_note']):
                for label in labels:
                    self.assertIn(label, text)

    def test_negative_flags_and_request_offsets_do_not_establish_completeness(self):
        entry = _entry(item={'type': 'dynamicToolCall', 'arguments': {'offset': 10, 'truncated': True},
                             'result': {'truncated': False, 'has_more': False, 'next_offset': None}})
        block = _block(entry)
        self.assertFalse(block['expandable'])
        self.assertIn('Source completeness unknown', block['markdown'])
        self.assertNotIn('More pages available', tool_text(entry))
        self.assertNotIn('Truncation indicated', tool_text(entry))

    def test_paged_json_content_keeps_its_original_encoding(self):
        text = '{ "offset": 5, "next_offset": null, "text": "last page" }'
        entry = _entry(item={'type': 'dynamicToolCall', 'contentItems': [{'text': text}]})
        block = _block(entry)
        self.assertIn('Page starts after the beginning', block['markdown'])
        self.assertNotIn('More pages available', block['markdown'])
        payload = json.loads(record_text(block['raw_record'], 'task-7'))
        self.assertEqual(payload['item']['contentItems'][0]['text'], text)

    def test_json_in_document_body_or_echo_is_not_source_metadata(self):
        document = '{"has_more":true,"offset":9}'
        stale = [{'text': '{"truncated":true,"next_offset":5}'}]
        for item in (
            None,
            {'type': 'dynamicToolCall', 'result': {'text': document}, 'contentItems': stale},
            {'type': 'dynamicToolCall', 'result': json.dumps({'content': document})},
            {'type': 'dynamicToolCall', 'contentItems': [{'text': json.dumps({'text': document})}]},
        ):
            entry = _entry(text=document, item=item)
            block = _block(entry)
            snapshot = json.loads(record_text(block['raw_record'], 'task-7'))
            self.assertEqual(snapshot['text'], document)
            self.assertEqual(snapshot['item'], item)
            for shown in (block['markdown'], tool_text(entry), snapshot['source_note']):
                self.assertIn('Source completeness unknown', shown)
                self.assertNotIn('More pages available', shown)
                self.assertNotIn('Truncation indicated', shown)

    def test_request_parameters_do_not_appear_in_source_range(self):
        request = {'offset': 77, 'has_more': True, 'truncated': True}
        result = {'stdout': 'line\n' * 60, 'arguments': request, 'input': request,
                  'metadata': {'request': request}, 'document': {'next_offset': 50}}
        entry = _entry(item={'type': 'dynamicToolCall', 'result': result})
        folded = _block(entry)['markdown']
        self.assertIn('Source Read Range', folded)
        self.assertIn('More pages available', folded)
        self.assertIn('Next Offset: 50', folded)
        self.assertNotIn('Truncation indicated', folded)
        self.assertNotIn('77', folded)
        self.assertIn('77', _block(entry, expanded=True)['markdown'])

    def test_receiving_marker_in_plain_text_survives_copy(self):
        for unit in ('bytes', 'chars'):
            text = f'head\n[... plumb: truncated 25 middle {unit} of stdout (sample) ...]\ntail'
            entry = _entry(streaming=True, text=text)
            block = _block(entry)
            snapshot = json.loads(record_text(block['raw_record'], 'task-7'))
            self.assertEqual(snapshot['text'], text)
            self.assertTrue(snapshot['streaming'])
            for shown in (block['markdown'], tool_text(entry), snapshot['source_note']):
                self.assertIn('Receiving output', shown)
                self.assertIn('Truncation indicated', shown)

    def test_orphaned_stream_keeps_turn_outcome(self):
        entry = _entry(text='part', status='completed', stream_outcome='turn_completed')
        block = _block(entry)
        self.assertIn('Turn ended', block['markdown'])
        self.assertNotIn('Returned', block['markdown'])
        self.assertIn('still arriving at turn end', block['markdown'])
        self.assertEqual(block['raw_record']['stream_outcome'], 'turn_completed')

    def test_ended_turn_takes_precedence_over_stale_running_or_pending_status(self):
        for outcome, label in (('interrupted', 'Turn interrupted'), ('failed', 'Turn failed'),
                               ('turn_completed', 'Turn ended')):
            for state in ('running', 'in_progress', 'pending'):
                for item in (None, {'type': 'dynamicToolCall', 'result': {'status': state}}):
                    entry = _entry(text='sample', status=state, stream_outcome=outcome, item=item)
                    block = _block(entry)
                    self.assertIn(label, block['markdown'])
                    self.assertNotIn('Running', block['markdown'])
                    self.assertNotIn('Pending', block['markdown'])
                    self.assertEqual(block['raw_record']['status'], state)
                    self.assertEqual(block['raw_record']['item'], item)

    def test_turn_end_does_not_hide_exit_code_or_explicit_failure(self):
        for entry in (
            _entry(status='running', stream_outcome='turn_completed', exit_code=1),
            _entry(status='failed', stream_outcome='interrupted',
                   item={'type': 'dynamicToolCall', 'result': {'status': 'pending'}}),
            _entry(status='pending', stream_outcome='turn_completed',
                   item={'type': 'dynamicToolCall', 'result': {'status': 'running', 'exit_code': 3}}),
        ):
            shown = _block(entry)['markdown']
            self.assertIn('Failed', shown)
            self.assertNotIn('Running', shown)
            self.assertNotIn('Pending', shown)

    def test_text_only_staged_files_keep_links_without_inheriting_paging(self):
        body = json.dumps({'staging_status': 'staged', 'artifact_ref': 'ref-1',
                           'relative_path': 'notes.txt', 'has_more': True, 'offset': 9})
        agent = {'agent_id': 'agent-1', 'expert_id': 'editor', 'work_orders': []}
        blocks = timeline_blocks(agent, [_entry(text=body)])
        self.assertIn('Source completeness unknown', blocks[0]['markdown'])
        self.assertEqual(blocks[0]['raw_record']['text'], body)
        self.assertEqual(blocks[1]['artifacts'], [
            {'reference': 'ref-1', 'name': 'notes.txt', 'media_type': None, 'status': 'staged'},
        ])
        for result in (None, {'status': 'completed'}):
            entry = _entry(text=body, item={'type': 'dynamicToolCall', 'result': result})
            self.assertFalse(any(block['artifacts'] for block in timeline_blocks(agent, [entry])))

    def test_failure_summary_and_details_respect_source_paging(self):
        entry = _entry(status='failed', item={'type': 'dynamicToolCall',
                                             'result': {'error': 'document unavailable', 'has_more': True}})
        for lang, notice in (('en', 'More pages available'), ('zh', '还有后续页')):
            set_lang(lang)
            history = ScrollbackTranscript()
            folded = history.render([entry])
            self.assertIn('document unavailable', folded)
            self.assertIn(notice, folded)
            self.assertEqual(history.render([entry]), '')
            expanded = history.render([entry], expanded=True)
            self.assertIn(notice, expanded)
            self.assertIn('document unavailable', expanded)

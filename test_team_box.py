"""ai team box: a ticked box is James's approval only on an unchanged doc that no tool touched since arming."""

import json
import os
from pathlib import Path
import tempfile
import unittest

import team_box

PIN = 'a' * 40 + '..' + 'b' * 40
DOC = f'- [ ] James approves: push to PR 7, pin aaaaaaaaaa..bbbbbbbbbb\n\n# Push review\n\nPin: `{PIN}`\n'


class TestTeamBox(unittest.TestCase):

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.record = self.root / 'boxes.json'
        self.sessions = self.root / 'sessions'
        self.log = self.sessions / 'aaaaaaaa-lead' / 'events.jsonl'
        self.log.parent.mkdir(parents=True)
        self.log.write_text('{"type":"tool.execution_start","data":{"toolName":"powershell","arguments":'
                            '{"command":"dev pr push-review --id 7 --out 7-push.md"}}}\n', encoding='utf-8')
        self.source = self.root / '7-push.md'
        self.source.write_text(DOC, encoding='utf-8', newline='\n')
        number, self.copy = team_box.arm(self.source, self.root / 'files', self.record, self.sessions)
        self.assertEqual(number, '1')

    def call(self, tool, arguments, log=None):
        event = {'type': 'tool.execution_start', 'timestamp': '2026-12-17T20:00:00Z',
                 'data': {'toolName': tool, 'arguments': arguments}}
        with open(log or self.log, 'a', encoding='utf-8') as stream:
            stream.write(json.dumps(event) + '\n')

    def tick(self, extra=''):
        self.copy.write_text(DOC.replace('- [ ]', '- [x]', 1) + extra, encoding='utf-8', newline='\n')

    def check(self):
        return team_box.check(self.record, self.sessions)

    def test_a_clean_tick_approves_once_and_spends_once_on_its_pin(self):
        self.call('open_canvas', {'canvasId': 'editor', 'instanceId': 'r7', 'input': {'path': 'pr-reviews/7-push.md'}})
        self.call('send_session_message', {'message': 'Open pr-reviews/7-push.md'})
        self.assertEqual(self.check(), [])
        self.tick()
        lines = self.check()
        self.assertEqual(len(lines), 1)
        self.assertIn('box 1 APPROVED by James: push to PR 7', lines[0])
        self.assertIn('1 session logs read', lines[0])
        self.assertEqual(self.check(), [])
        with self.assertRaisesRegex(ValueError, 'not ' + 'c' * 40):
            team_box.verify(1, 'c' * 40, self.record, self.sessions)
        team_box.verify(1, PIN, self.record, self.sessions)
        with self.assertRaisesRegex(ValueError, 'is used'):
            team_box.verify(1, PIN, self.record, self.sessions)

    def test_a_tool_naming_the_doc_or_acting_on_its_canvas_voids_the_box(self):
        self.call('powershell', {'command': 'Get-Content .\\files\\7-push.md'})
        self.tick()
        self.assertIn('box 1 touched, not an approval', self.check()[0])
        number, _ = team_box.arm(self.source, self.root / 'files', self.record, self.sessions)
        self.call('open_canvas', {'instanceId': 'r7', 'input': {'path': 'pr-reviews/7-push.md'}})
        self.call('invoke_canvas_action', {'instanceId': 'r7', 'actionName': 'replace'})
        self.tick()
        self.assertIn(f'box {number} touched, not an approval: push to PR 7, pin aaaaaaaaaa..bbbbbbbbbb (touched by '
                      'invoke_canvas_action in session aaaaaaaa', self.check()[0])

    def test_any_other_change_to_the_doc_is_not_an_approval(self):
        self.tick('\nAlso push this.\n')
        self.assertIn('box 1 changed, not an approval', self.check()[0])
        with self.assertRaisesRegex(ValueError, 'is changed'):
            team_box.verify(1, PIN, self.record, self.sessions)

    def test_a_log_that_is_gone_shrank_or_unreadable_is_unknown_never_approved(self):
        self.tick()
        self.log.write_text('', encoding='utf-8')
        self.assertIn('box 1 unknown: push to PR 7, pin aaaaaaaaaa..bbbbbbbbbb (session log aaaaaaaa-lead shrank)',
                      self.check()[0])
        os.remove(self.log)
        self.assertIn('gone', self.check()[0])

    def test_a_new_session_log_is_read_from_its_start(self):
        late = self.sessions / 'bbbbbbbb-late' / 'events.jsonl'
        late.parent.mkdir()
        self.call('edit', {'path': str(self.copy)}, late)
        self.tick()
        self.assertIn('touched by edit in session bbbbbbbb', self.check()[0])

    def test_a_rewrite_box_binds_its_rewrite_pin(self):
        rewrite = 'a' * 40 + '..' + 'c' * 40 + ':' + 'b' * 40
        self.source.write_text(DOC.replace(PIN, rewrite), encoding='utf-8', newline='\n')
        number, self.copy = team_box.arm(self.source, self.root / 'files', self.record, self.sessions)
        self.copy.write_text(DOC.replace(PIN, rewrite).replace('- [ ]', '- [x]', 1), encoding='utf-8', newline='\n')
        self.check()
        with self.assertRaisesRegex(ValueError, 'approves pin'):
            team_box.verify(number, PIN, self.record, self.sessions)
        team_box.verify(number, rewrite, self.record, self.sessions)

    def test_arm_needs_an_unticked_box_and_supersedes_the_last_copy(self):
        self.source.write_text('# Push review\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'does not start with an unticked'):
            team_box.arm(self.source, self.root / 'files', self.record, self.sessions)
        self.source.write_text(DOC, encoding='utf-8', newline='\n')
        team_box.arm(self.source, self.root / 'files', self.record, self.sessions)
        states = {number: box['state'] for number, box in json.loads(self.record.read_text()).items()}
        self.assertEqual(states, {'1': 'superseded', '2': 'open'})


if __name__ == '__main__':
    unittest.main(verbosity=2, buffer=True)

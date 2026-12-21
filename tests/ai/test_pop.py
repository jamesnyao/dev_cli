"""ai pop: a ticked box is User's approval only on an unchanged doc that no tool wrote since arming."""

from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from dev_cli.ai import pop as team_box

PIN = 'a' * 40 + '..' + 'b' * 40
DOC = f'- [ ] User approves: push to PR 7, pin aaaaaaaaaa..bbbbbbbbbb\n\n# Push review\n\nPin: `{PIN}`\n'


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
        self.calls = 0

    def call(self, tool, arguments, log=None, at='2026-12-17T20:00:00Z', done=None):
        """Log a tool call starting `at`, and its completion at `done` if given."""
        self.calls += 1
        events = [{'type': 'tool.execution_start', 'timestamp': at,
                   'data': {'toolCallId': f'c{self.calls}', 'toolName': tool, 'arguments': arguments}}]
        if done:
            events.append({'type': 'tool.execution_complete', 'timestamp': done,
                           'data': {'toolCallId': f'c{self.calls}'}})
        with open(log or self.log, 'a', encoding='utf-8') as stream:
            stream.write(''.join(json.dumps(event) + '\n' for event in events))

    def tick(self, extra='', at=None, mark='x'):
        self.copy.write_text(DOC.replace('- [ ]', f'- [{mark}]', 1) + extra, encoding='utf-8', newline='\n')
        if at:
            stamp = datetime.fromisoformat(at.replace('Z', '+00:00')).timestamp()
            os.utime(self.copy, (stamp, stamp))

    def check(self):
        return team_box.check(self.record, self.sessions)

    def test_a_clean_tick_approves_once_and_spends_once_on_its_pin(self):
        self.call('open_canvas', {'canvasId': 'editor', 'instanceId': 'r7', 'input': {'path': 'pr-reviews/7-push.md'}})
        self.call('send_session_message', {'message': 'Open pr-reviews/7-push.md'})
        self.assertEqual(self.check(), [])
        self.tick()
        lines = self.check()
        self.assertEqual(len(lines), 1)
        self.assertIn('box 1 APPROVED by User: push to PR 7', lines[0])
        self.assertIn('1 session logs read', lines[0])
        self.assertEqual(self.check(), [])
        with self.assertRaisesRegex(ValueError, 'not ' + 'c' * 40):
            team_box.verify(1, 'c' * 40, self.record, self.sessions)
        team_box.verify(1, PIN, self.record, self.sessions)
        with self.assertRaisesRegex(ValueError, 'is used'):
            team_box.verify(1, PIN, self.record, self.sessions)

    def test_only_a_write_of_the_copy_touches_it_not_a_mention(self):
        self.call('powershell', {'command': 'Add-Content log.md "see docs\\7-push.md"'},
                  at='2026-12-17T20:00:00Z', done='2026-12-17T20:00:01Z')
        self.call('edit', {'path': str(self.root / 'log.md'), 'new_str': 'see 7-push.md'}, at='2026-12-17T20:00:02Z')
        self.tick(at='2026-12-17T20:05:00Z')
        self.call('powershell', {'command': 'Get-Content 7-push.md'}, at='2026-12-17T20:06:00Z',
                  done='2026-12-17T20:06:01Z')
        self.assertIn('box 1 APPROVED by User', self.check()[0])
        number, _ = team_box.arm(self.source, self.root / 'files', self.record, self.sessions)
        self.call('powershell', {'command': "(gc 7-push.md) -replace '- \\[ \\]', '- [x]' | sc 7-push.md"},
                  at='2026-12-17T20:10:00Z', done='2026-12-17T20:10:01Z')
        self.tick(at='2026-12-17T20:10:01Z')
        self.assertIn(f'box {number} touched, not an approval', self.check()[0])
        number, _ = team_box.arm(self.source, self.root / 'files', self.record, self.sessions)
        self.call('open_canvas', {'instanceId': 'r7', 'input': {'path': 'pr-reviews/7-push.md'}})
        self.call('invoke_canvas_action', {'instanceId': 'r7', 'actionName': 'replace'})
        self.tick()
        self.assertIn(f'box {number} touched, not an approval: push to PR 7, pin aaaaaaaaaa..bbbbbbbbbb (touched by '
                      'invoke_canvas_action in session aaaaaaaa', self.check()[0])

    def test_the_watcher_sends_a_save_s_verdict_once_and_remembers_every_write(self):
        sent = []
        steps = iter([lambda: None, lambda: self.tick(at='2026-12-17T20:05:00Z')])
        line = team_box.watch('1', sent.append, self.record, self.sessions, sleep=lambda _: next(steps)())
        self.assertIn('box 1 APPROVED by User: push to PR 7', line)
        self.assertEqual(sent, [f'{team_box.NOTE}{line}'])
        self.assertIsNone(team_box.watch('1', sent.append, self.record, self.sessions, sleep=lambda _: None))
        # A tool's rewrite the watcher saw voids a later tick, though the last write time alone would pass.
        number, _ = team_box.arm(self.source, self.root / 'files', self.record, self.sessions)
        steps = iter([lambda: (self.call('powershell', {'command': 'Set-Content 7-push.md $text'},
                                         at='2026-12-17T20:02:59Z', done='2026-12-17T20:03:01Z'),
                               self.tick(at='2026-12-17T20:03:00Z', mark=' ')),
                      lambda: self.tick(at='2026-12-17T20:05:00Z')])
        line = team_box.watch(number, sent.append, self.record, self.sessions, sleep=lambda _: next(steps)())
        self.assertIn(f'box {number} touched, not an approval', line)
        self.assertEqual(len(json.loads(self.record.read_text())[number]['writes']), 2)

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

    def test_a_doc_with_windows_line_endings_keeps_its_pin(self):
        self.source.write_bytes(DOC.replace('\n', '\r\n').encode('utf-8'))
        number, _ = team_box.arm(self.source, self.root / 'files', self.record, self.sessions)
        self.assertEqual(team_box._read(self.record)[number]['pin'], PIN)  # pylint: disable=protected-access

    def test_arm_needs_an_unticked_box_and_supersedes_the_last_copy(self):
        self.source.write_text('# Push review\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'does not start with an unticked'):
            team_box.arm(self.source, self.root / 'files', self.record, self.sessions)
        self.source.write_text(DOC, encoding='utf-8', newline='\n')
        team_box.arm(self.source, self.root / 'files', self.record, self.sessions)
        states = {number: box['state'] for number, box in json.loads(self.record.read_text()).items()}
        self.assertEqual(states, {'1': 'superseded', '2': 'open'})

    def test_the_watcher_runs_as_a_module_from_the_checkout(self):
        # A module in the package can't run by its path, so arm's watcher is `python -m dev_cli.ai.pop`, from the
        # checkout, and that entry still parses `watch`.
        with patch.object(team_box, 'RECORD', self.record), patch.object(team_box.subprocess, 'Popen') as popen:
            popen.return_value.pid = 42
            self.assertEqual(team_box._spawn('7', 's1'), 42)  # pylint: disable=protected-access
        self.assertEqual(popen.call_args.args[0],
                         [sys.executable, '-m', 'dev_cli.ai.pop', 'watch', '7', '--notify', 's1'])
        self.assertEqual(popen.call_args.kwargs['cwd'], team_box.CHECKOUT)
        started = subprocess.run([sys.executable, '-m', 'dev_cli.ai.pop', 'watch', '-h'], cwd=team_box.CHECKOUT,
                                 capture_output=True, text=True, check=False)
        self.assertEqual(started.returncode, 0, started.stderr)


if __name__ == '__main__':
    unittest.main(verbosity=2, buffer=True)

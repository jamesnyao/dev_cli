"""Tests for `ai team tick`: read-only action lines from the team check, work lists, asks, and presence."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import team
import team_tick

NOW = datetime(2026, 12, 14, 23, 47, tzinfo=timezone.utc)
MEMBERS = {'lenora': {'name': 'Lenora'}, 'alex': {'name': 'Alex'}, 'zoe': {'name': 'Zoe'},
           'vivian': {'name': 'Vivian', 'scheduled': True}}
SURVEY = {'note': None, 'members': {
    'lenora': {'row': {'id': 'lenora', 'mode': 'autopilot'}, 'activity': 'idle', 'drift': []},
    'alex': {'row': {'id': '407e8143'}, 'activity': 'busy', 'drift': ['model claude (want gpt)']},
    'zoe': {'row': {'id': '6dbd86b4'}, 'activity': 'idle', 'drift': []},
    'vivian': {'row': {'id': '63ea895a'}, 'activity': 'idle', 'drift': []}},
    'extras': [{'id': '640555d7-old', 'stale': 'emily'}, {'id': 'f00d'}]}


def _event(kind, at, **data):
    return json.dumps({'type': kind, 'timestamp': at.isoformat().replace('+00:00', 'Z'), 'data': data})


class TestTick(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        self.state = self.root / 'state.md'
        self.state.write_text("# Team state\n\n## James's asks\n\n- [open] Zoe: move the live lists (James, 15:25)\n"
                              '- [open] Alex: ship tick (James, 15:25)\n- [done] Zoe: old ask\n\n'
                              '## Waiting on James\n\n- [open] Zoe: not an ask\n', encoding='utf-8')
        self.write('lenora', [])
        self.enterContext(patch.object(team, 'session_root', return_value=self.root))
        self.sessions = self.enterContext(patch.object(team_tick.app_bridge, 'list_sessions', return_value=[]))
        self.survey = self.enterContext(patch.object(team, 'survey', return_value=SURVEY))
        self.enterContext(patch.object(team_tick.work_check, 'check', return_value=[]))
        self.owners = self.enterContext(patch.object(team_tick.work_check, 'active_owners',
                                                     return_value=({'alex': ['tick']}, [])))
        self.rows = {'lenora': {'id': 'lenora', 'mode': 'autopilot'}}

    def write(self, session, events):
        folder = self.root / session
        folder.mkdir(exist_ok=True)
        (folder / 'events.jsonl').write_text('\n'.join(events) + '\n', encoding='utf-8')

    def tick(self, now=NOW):
        options = {'state': str(self.state), 'presence': 'lenora', 'via': ['cloud']}
        return team_tick.tick(MEMBERS, options, [], [], 'github', now)

    def test_each_actionable_item_is_one_line_and_the_rest_is_silent(self):
        self.assertEqual(self.tick(), [
            'check: alex: model claude (want gpt)', 'check: stale 640555d7-old (emily)',
            'idle with no job: lenora', 'idle with no job: zoe',
            'ask: open, Zoe idle: move the live lists (James, 15:25)'])
        self.owners.return_value = ({'lenora': ['x'], 'zoe': ['y']}, [])
        self.state.write_text("## James's asks\n\n- [open] Alex: ship tick\n", encoding='utf-8')
        self.survey.return_value = {**SURVEY, 'members': {**SURVEY['members'], 'alex': {
            'row': {'id': '407e8143'}, 'activity': 'busy', 'drift': []}}, 'extras': [{'id': 'f00d'}]}
        self.assertEqual(self.tick(), [])

    def test_a_member_without_a_session_and_a_settings_note_are_lines(self):
        self.survey.return_value = {**SURVEY, 'note': 'app settings unavailable',
                                    'members': {**SURVEY['members'], 'zoe': {'row': None, 'activity': None,
                                                                             'drift': []}}}
        lines = self.tick()
        self.assertIn('check: app settings unavailable', lines)
        self.assertIn('check: zoe has no app session', lines)
        self.assertNotIn('idle with no job: zoe', lines)

    def test_an_unreachable_app_is_one_failure_line(self):
        self.sessions.side_effect = subprocess.CalledProcessError(1, 'github')
        self.assertEqual(len(self.tick()), 1)
        self.assertTrue(self.tick()[0].startswith('check: failed: '))

    def test_a_message_that_sent_her_to_autopilot_is_not_a_return(self):
        stepping_away = datetime(2026, 12, 14, 23, 23, 5, tzinfo=timezone.utc)
        switched = stepping_away + timedelta(seconds=11)
        events = [_event('user.message', stepping_away, content='now im really stepping away'),
                  _event('session.mode_changed', switched, previousMode='interactive', newMode='autopilot')]
        self.write('lenora', events)
        self.assertIsNone(team_tick.presence('lenora', self.rows['lenora'], [], self.root, NOW, timedelta(minutes=30)))
        back = switched + timedelta(minutes=20)
        self.write('lenora', [*events, _event('user.message', back, content='hi')])
        line = team_tick.presence('lenora', self.rows['lenora'], [], self.root, NOW, timedelta(minutes=30))
        self.assertEqual(line, f'presence: James back (wrote {back.astimezone():%H:%M}): '
                               'set lenora interactive and greet him')

    def test_interactive_with_james_quiet_for_the_idle_window_says_switch(self):
        self.write('cloud', [_event('user.message', NOW - timedelta(minutes=31), content='relay this')])
        row = {'id': 'lenora', 'mode': 'interactive'}
        idle = timedelta(minutes=30)
        self.assertEqual(team_tick.presence('lenora', row, ['cloud'], self.root, NOW, idle),
                         'presence: James idle 31m: set lenora to autopilot')
        self.assertIsNone(team_tick.presence('lenora', row, ['cloud'], self.root, NOW - timedelta(minutes=2), idle))

    def test_the_team_stats_line_comes_only_on_the_first_tick_of_an_hour(self):
        top = NOW.astimezone().replace(minute=2)
        with patch.object(team, 'stats', side_effect=lambda *args, **kwargs: print('Team stats\nteam     busy 1h')):
            self.assertIn('stats: team     busy 1h', self.tick(top))
            self.assertFalse([line for line in self.tick(top.replace(minute=7)) if line.startswith('stats')])


class TestFresh(unittest.TestCase):
    def test_an_unchanged_line_waits_an_hour_and_a_cleared_one_comes_back_at_once(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'tick.json'
        self.assertEqual(team_tick.fresh(['a', 'b'], NOW, path), ['a', 'b'])
        self.assertEqual(team_tick.fresh(['a', 'b', 'c'], NOW + timedelta(minutes=5), path), ['c'])
        self.assertEqual(team_tick.fresh(['b'], NOW + timedelta(minutes=10), path), [])
        self.assertEqual(team_tick.fresh(['a', 'b'], NOW + timedelta(minutes=15), path), ['a'])
        self.assertEqual(team_tick.fresh(['a', 'b'], NOW + timedelta(minutes=60), path), ['b'])

    def test_an_unreadable_record_prints_everything(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'tick.json'
        path.write_text('not json', encoding='utf-8')
        self.assertEqual(team_tick.fresh(['a'], NOW, path), ['a'])


if __name__ == '__main__':
    unittest.main()

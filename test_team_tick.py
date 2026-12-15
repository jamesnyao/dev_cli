"""Tests for `ai team tick`: read-only action lines from the team check, work lists, asks, and presence."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from contextlib import redirect_stdout
import io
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
        for session in ('lenora', '6dbd86b4'):
            self.write(session, [_event('assistant.turn_end', NOW - timedelta(minutes=10))])
        self.assertEqual(self.tick(), [])

    def test_an_idle_owner_with_no_turn_for_an_hour_has_stalled(self):
        self.owners.return_value = ({'lenora': ['x'], 'zoe': ['y', 'z']}, [])
        self.write('lenora', [_event('assistant.turn_end', NOW - timedelta(minutes=59))])
        self.write('6dbd86b4', [_event('assistant.turn_end', NOW - timedelta(minutes=75))])
        lines = self.tick()
        self.assertIn('stalled: zoe idle 75m with y, z', lines)
        self.assertFalse([line for line in lines if line.startswith('stalled: lenora')])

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


class TestHourlyLine(unittest.TestCase):
    LISTS = {Path('work.txt'): 'work'}

    def line(self, rows=None, error=None):
        with patch.object(team_tick.team_downtime, 'tasks', return_value=rows, side_effect=error):
            return team_tick.hourly_line(self.LISTS, None, NOW)

    def test_it_names_the_three_longest_idle_tasks_and_counts_the_unknown(self):
        rows = [(timedelta(minutes=30), 'James', 'a', 'Zoe', '!1 published'),
                (None, '?', 'b', 'Rin', 'unknown: could not read PR 2'),
                (timedelta(hours=26), 'policy', 'c', 'Emily', '!3 running: Build'),
                (timedelta(minutes=45), 'review', 'd', 'Penny', '!4 draft'),
                (timedelta(minutes=5), 'review', 'e', 'Alex', '!5 draft')]
        self.assertEqual(self.line(rows), 'hourly: downtime worst: 1d02h policy c (Emily): !3 running: Build; '
                                          '0h45m review d (Penny): !4 draft; 0h30m James a (Zoe): !1 published; '
                                          '1 unknown')

    def test_it_still_prints_when_nothing_is_idle_or_nothing_can_be_read(self):
        self.assertEqual(self.line([]), 'hourly: downtime worst: no idle task')
        self.assertEqual(self.line(error=OSError('no wip folder')), 'hourly: downtime unknown: no wip folder')
        self.assertEqual(team_tick.hourly_line({}, None, NOW), 'hourly: downtime unknown: no work list')


class TestFresh(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'state' / 'tick.json'

    def fresh(self, lines, minutes):
        shown, record = team_tick.fresh(lines, NOW + timedelta(minutes=minutes), self.path)
        self.assertIsNone(team_tick.remember(record, self.path))
        return shown

    def test_an_unchanged_line_waits_an_hour_and_a_cleared_one_comes_back_at_once(self):
        self.assertEqual(self.fresh(['a', 'b'], 0), ['a', 'b'])
        self.assertEqual(self.fresh(['a', 'b', 'c'], 5), ['c'])
        self.assertEqual(self.fresh(['b'], 10), [])
        self.assertEqual(self.fresh(['a', 'b'], 15), ['a'])
        self.assertEqual(self.fresh(['a', 'b'], 60), ['b'])

    def test_a_line_whose_minutes_grow_is_the_same_item(self):
        self.assertEqual(self.fresh(['presence: James idle 31m: set lenora to autopilot'], 0), [
            'presence: James idle 31m: set lenora to autopilot'])
        self.assertEqual(self.fresh(['presence: James idle 36m: set lenora to autopilot'], 5), [])

    def test_an_unreadable_record_prints_everything(self):
        self.path.parent.mkdir()
        self.path.write_text('not json', encoding='utf-8')
        self.assertEqual(self.fresh(['a'], 0), ['a'])

    def test_an_unwritable_record_is_a_line_not_a_crash(self):
        self.path.parent.write_text('a file, not a folder', encoding='utf-8')
        self.assertIn('could not record', team_tick.remember({'a': NOW.isoformat()}, self.path))


class TestJamesLines(unittest.TestCase):
    LISTS = {Path('work.txt'): 'work'}

    def test_each_open_james_thread_names_its_owner_and_a_failed_read_is_unknown(self):
        pr = {'createdBy': {'id': 'james'}}

        def thread(thread_id, content, status='active'):
            return {'id': thread_id, 'status': status, 'comments': [
                {'commentType': 'text', 'author': {'id': 'james'}, 'content': content}]}
        reads = {1: (pr, [thread(7, 'Should this be\ninside network.bicep?'), thread(8, 'Code-review-bot: done'),
                          thread(9, 'Old', status='fixed')]),
                 2: OSError('timed out'), 3: None}
        wips = [('a', {'Owner': 'Ann'}, '1 2'), ('b', {'Owner': 'Bea'}, '1 3'), ('c', None, 'unreadable: x')]

        def read(dev, org, project, repo, pr_id):
            if isinstance(reads[pr_id], Exception):
                raise reads[pr_id]
            return reads[pr_id]
        with patch.object(team_tick.team_downtime, 'active_wips', return_value=wips), \
                patch.object(team_tick.work_check, '_linked_prs',
                             side_effect=lambda text: [('o', 'p', 'r', int(pr_id)) for pr_id in text.split()]), \
                patch.object(team_tick.team_downtime, 'read_threads', side_effect=read) as reader:
            found, failed, unknown = team_tick.james_lines(self.LISTS, None)
        self.assertEqual(found, {'1:7': 'james: new thread 7 on !1 for Bea (b): Should this be inside network.bicep?'})
        self.assertEqual((failed, unknown), ({2}, ['james: unknown: !2: timed out']))
        self.assertEqual(reader.call_count, 3)


class _Clock(datetime):
    moment = NOW

    @classmethod
    def now(cls, tz=None):
        return cls.moment


class TestMain(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(team_tick.team_watchdog, 'state_dir', return_value=self.folder))
        self.enterContext(patch.object(team_tick.app_bridge, 'github_command', return_value='github'))
        self.enterContext(patch.object(team_tick, 'tick', return_value=['check: lenora: drift']))
        self.enterContext(patch.object(team, 'roster', return_value=['lenora']))
        self.enterContext(patch.object(team_tick.work_check, 'configured', return_value={}))
        self.enterContext(patch.object(team, 'members', return_value={'lenora': {'name': 'Lenora'}}))
        self.enterContext(patch.object(team_tick, 'hourly_line', return_value='hourly: downtime worst: a'))
        self.james = self.enterContext(patch.object(team_tick, 'james_lines', return_value=({}, set(), [])))
        self.enterContext(patch.object(team_tick, 'datetime', _Clock))
        _Clock.moment = NOW.astimezone().replace(minute=50)

    def run_tick(self, *arguments):
        with redirect_stdout(io.StringIO()) as out:
            status = team_tick.main({'lenora': {}}, {'state': 's.md', 'presence': 'lenora'}, [], {}, str,
                                    arguments)
        return status, out.getvalue()

    def test_a_manual_run_records_nothing_so_the_scheduled_one_still_wakes(self):
        self.assertEqual(self.run_tick(), (1, 'check: lenora: drift\n'))
        self.assertFalse((self.folder / 'tick.json').exists())
        self.assertEqual(self.run_tick('--new'), (1, 'check: lenora: drift\nhourly: downtime worst: a\n'))
        self.assertEqual(self.run_tick('--new'), (0, ''))

    def test_the_hourly_line_prints_once_in_each_clock_hour_even_when_unchanged(self):
        self.assertEqual(self.run_tick('--new')[1], 'check: lenora: drift\nhourly: downtime worst: a\n')
        _Clock.moment += timedelta(minutes=5)
        self.assertEqual(self.run_tick('--new'), (0, ''))
        _Clock.moment += timedelta(minutes=10)
        self.assertEqual(self.run_tick('--new'), (1, 'hourly: downtime worst: a\n'))
        _Clock.moment += timedelta(minutes=50)
        self.assertEqual(self.run_tick('--new'), (1, 'check: lenora: drift\n'))
        _Clock.moment += timedelta(minutes=5)
        self.assertEqual(self.run_tick('--new'), (1, 'hourly: downtime worst: a\n'))

    def test_a_james_thread_flags_once_while_open_and_again_after_it_reopens(self):
        thread = {'1:7': 'james: new thread 7 on !1 for Ann (x): Why here?'}
        _Clock.moment = NOW.astimezone().replace(minute=10)
        self.james.return_value = (thread, set(), [])
        self.assertIn('james: new thread 7', self.run_tick()[1])
        self.assertIn('james: new thread 7', self.run_tick('--new')[1])
        _Clock.moment += timedelta(minutes=5)
        self.assertEqual(self.run_tick('--new'), (0, ''))
        self.james.return_value = ({}, {1}, ['james: unknown: !1: could not read PR 1'])
        _Clock.moment += timedelta(minutes=5)
        self.assertEqual(self.run_tick('--new')[1], 'james: unknown: !1: could not read PR 1\n')
        self.james.return_value = (thread, set(), [])
        _Clock.moment += timedelta(minutes=5)
        self.assertEqual(self.run_tick('--new'), (0, ''))
        self.james.return_value = ({}, set(), [])
        _Clock.moment += timedelta(minutes=1)
        self.run_tick('--new')
        self.james.return_value = (thread, set(), [])
        _Clock.moment += timedelta(minutes=1)
        self.assertEqual(self.run_tick('--new'), (1, 'james: new thread 7 on !1 for Ann (x): Why here?\n'))


if __name__ == '__main__':
    unittest.main()

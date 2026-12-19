"""Tests for off hours: the on/off-hours clock, the in-flight list, and the keepalive's tick run."""

import ast
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import team
import team_hours
import team_watchdog


def local(*parts):
    """An aware time in this machine's zone, as James's clock reads it."""
    return datetime(*parts).astimezone()


FRIDAY, SATURDAY, MONDAY = (2026, 12, 18), (2026, 12, 19), (2026, 12, 21)


class TestHours(unittest.TestCase):
    def test_a_working_day_ends_at_five_unless_james_was_active_within_the_hour(self):
        early = local(*FRIDAY, 14, 0)
        self.assertEqual(team_hours.hours(local(*FRIDAY, 16, 59), early), (True, 'working hours'))
        self.assertEqual(team_hours.hours(local(*FRIDAY, 17, 0), early)[0], False)
        james = local(*FRIDAY, 17, 30)
        self.assertEqual(team_hours.hours(local(*FRIDAY, 18, 29), james), (True, 'James active at 5:30 PM'))
        self.assertEqual(team_hours.hours(local(*FRIDAY, 18, 30), james),
                         (False, 'after 5:00 PM, James last active 5:30 PM'))

    def test_a_weekend_is_off_until_james_writes(self):
        self.assertEqual(team_hours.hours(local(*SATURDAY, 12, 0), None), (False, 'weekend'))
        self.assertEqual(team_hours.hours(local(*SATURDAY, 12, 0), local(*SATURDAY, 11, 55)),
                         (True, 'James active at 11:55 AM'))

    def test_monday_starts_at_eight(self):
        self.assertEqual(team_hours.hours(local(*MONDAY, 7, 59), None), (False, 'before 8:00 AM'))
        self.assertEqual(team_hours.hours(local(*MONDAY, 8, 0), None), (True, 'working hours'))

    def test_eod_is_off_hours_until_james_writes(self):
        self.assertEqual(team_hours.hours(local(*FRIDAY, 10, 0), None, eod=True), (False, 'EOD'))
        self.assertTrue(team_hours.hours(local(*FRIDAY, 10, 0), local(*FRIDAY, 9, 50), eod=True)[0])

    def test_code_never_counts_as_james(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'events.jsonl'
            at = datetime(2026, 12, 18, 23, 0, tzinfo=timezone.utc)
            events = [('Watchdog: off hours: run 5 failed', 0), ("Here's where the team stands at 6:45 PM.", 1),
                      ('teammate note', 2)]
            path.write_text('\n'.join(json.dumps({'type': 'user.message', 'timestamp': (at + timedelta(minutes=m))
                                                  .isoformat().replace('+00:00', 'Z'),
                                                  'data': {'content': text, **({'source': 'agent-x'} if m == 2 else {})}})
                                      for text, m in events), encoding='utf-8')
            self.assertIsNone(team_watchdog.last_user_message(path))
            with path.open('a', encoding='utf-8') as stream:
                stream.write('\n' + json.dumps({'type': 'user.message', 'timestamp': '2026-12-18T23:05:00Z',
                                                'data': {'content': 'are we good?'}}))
            self.assertEqual(team_watchdog.last_user_message(path), at + timedelta(minutes=5))


class TestSend(unittest.TestCase):
    def test_every_keepalive_message_goes_through_the_watchdog_send_helper(self):
        for name in ('team_watchdog.py', 'team_hours.py'):
            tree = ast.parse((Path(__file__).parent / name).read_text(encoding='utf-8'))
            for function in ast.walk(tree):
                if not isinstance(function, ast.FunctionDef):
                    continue
                for node in ast.walk(function):
                    if isinstance(node, ast.Attribute) and node.attr == 'send_message':
                        self.assertEqual((name, function.name), ('team_watchdog.py', 'send'))

    def test_the_helper_opens_every_message_with_watchdog(self):
        with patch.object(team_watchdog.app_bridge, 'send_message') as send:
            team_watchdog.send('github', 's1', 'run 5 failed')
            team_watchdog.send('github', 's1', 'Watchdog: already marked')
        self.assertEqual([call.args[2] for call in send.call_args_list],
                         ['Watchdog: run 5 failed', 'Watchdog: already marked'])


def _wip(entry, owner, wait, flight=None):
    return entry, {'Owner': owner, 'State': 'waiting', 'Waiting on': wait,
                   **({'In flight': flight} if flight else {})}, ''


class TestInFlight(unittest.TestCase):
    def test_each_rollout_or_policy_wait_names_its_runs_or_is_missing(self):
        wips = [_wip('a', 'Alfa', 'rollout (Prod deploy) since 2026-12-18 17:40', 'run 101'),
                _wip('b', 'Gamma', 'policy (checks) since 2026-12-18 17:40',
                     'run 202; any run of 300 after 2026-12-18 18:00'),
                _wip('c', 'Delta', 'rollout (wheel and its vbump) since 2026-12-18 17:40'),
                _wip('d', 'Delta', 'James since 2026-12-18 17:40', 'run 7; build 9'),
                _wip('e', 'Echo', 'James since 2026-12-18 17:40'), ('f', None, 'unreadable: bad')]
        with patch.object(team_hours.team_downtime, 'active_wips', return_value=wips):
            runs, missing = team_hours.in_flight({'work.txt': 'work'})
        self.assertEqual([(item['entry'], item.get('run'), item.get('definition'), item['prod']) for item in runs],
                         [('a', 101, None, True), ('b', 202, None, False), ('b', None, 300, False),
                          ('d', 7, None, False)])
        self.assertEqual(runs[2]['after'], local(*FRIDAY, 18, 0))
        self.assertEqual(missing, ["c (Delta) waits on rollout with no In flight field: add its run, or the keepalive "
                                   "can't watch it overnight", "d (Delta): can't read In flight item 'build 9'",
                                   "f: can't read its WIP (unreadable: bad)"])

    def test_a_failed_run_is_a_wake_line_and_an_unreadable_one_fails_closed(self):
        dev = SimpleNamespace(_ado_request=Mock())
        item = {'entry': 'a', 'owner': 'Alfa', 'prod': True, 'project': ('org', 'proj'), 'run': 101}
        dev._ado_request.return_value = {'id': 101, 'status': 'inProgress'}
        self.assertIsNone(team_hours.poll(item, dev))
        dev._ado_request.return_value = {'id': 101, 'status': 'completed', 'result': 'failed'}
        self.assertEqual(team_hours.poll(item, dev), 'a (Alfa): run 101 failed (Prod): '
                                                     'https://dev.azure.com/org/proj/_build/results?buildId=101')
        dev._ado_request.side_effect = OSError('401 Unauthorized')
        self.assertEqual(team_hours.poll(item, dev), "a (Alfa): can't see run 101: 401 Unauthorized")
        dev._ado_request.side_effect = None
        dev._ado_request.return_value = {'value': [{'id': 7, 'status': 'completed', 'result': 'succeeded'},
                                                   {'id': 8, 'status': 'completed', 'result': 'canceled'}]}
        ruled = {**item, 'prod': False, 'definition': 300, 'after': local(*FRIDAY, 18, 0)}
        del ruled['run']
        self.assertEqual(team_hours.poll(ruled, dev), 'a (Alfa): run 8 canceled: '
                                                      'https://dev.azure.com/org/proj/_build/results?buildId=8')
        self.assertIn('definitions=300&minTime=', dev._ado_request.call_args.args[1])


ROWS = {'lead': {'id': 'L1'}, 'runner': {'id': 'V1'}, 'cloud': {'id': 'P1'}}


class TestKeepalive(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(team_watchdog, 'state_dir', return_value=self.folder))
        members = {'lead': {'name': 'Lead'}, 'runner': {'name': 'Runner', 'scheduled': True},
                   'cloud': {'name': 'proxy', 'session': 'P1', 'location': 'cloud'}}
        self.enterContext(patch.object(team, 'members', return_value=members))
        self.enterContext(patch.object(team, 'roster', return_value=list(members)))
        self.enterContext(patch.object(team_hours.work_check, 'configured', return_value={'work.txt': 'work'}))
        self.enterContext(patch.object(team_hours.app_bridge, 'github_command', return_value='github'))
        self.enterContext(patch.object(team, 'live_survey', return_value={'members': {
            member: {'row': row} for member, row in ROWS.items()}}))
        self.enterContext(patch.object(team_watchdog, 'ledger_state', return_value='running'))
        self.enterContext(patch.object(team_watchdog, 'power_lines', return_value=[]))
        self.james = self.enterContext(patch.object(team_hours, 'james_activity', return_value=None))
        self.tick = self.enterContext(patch.object(team_hours.team_tick, 'run', return_value=([], None)))
        self.flight = self.enterContext(patch.object(team_hours, 'in_flight', return_value=([], [])))
        self.poll = self.enterContext(patch.object(team_hours, 'poll', return_value=None))
        self.taken = self.enterContext(patch.object(team_hours, '_taken', return_value=False))
        self.sent = []
        config = {'ai': {'teamTick': {'state': 's.md', 'presence': 'lead', 'via': ['cloud'], 'keepalive': True}}}
        self.keepalive = team_hours.Keepalive(config, SimpleNamespace(expand_config_path=str), [],
                                              send=lambda github, session, text: self.sent.append((session, text))
                                              or subprocess.CompletedProcess([], 0))

    def run_at(self, *parts):
        self.sent.clear()
        return self.keepalive.run(local(*parts))

    def test_off_hours_wakes_the_lead_only_for_wake_lines_and_holds_the_rest_for_the_morning(self):
        self.tick.return_value = (['idle with no job: delta', 'hourly: downtime worst: a'], None)
        self.run_at(*FRIDAY, 16, 55)
        self.assertEqual(self.sent, [('V1', 'tick at 4:55 PM:\nidle with no job: delta\nhourly: downtime worst: a')])
        self.flight.return_value = ([{'entry': 'a'}], ['d (Delta) waits on rollout with no run or definition ID'])
        self.run_at(*FRIDAY, 17, 0)
        self.assertEqual(self.sent, [('L1', 'off hours:\n- d (Delta) waits on rollout with no run or definition ID')])
        self.assertIsNone(self.tick.call_args.kwargs['hourly'])
        self.poll.return_value = 'a (Alfa): run 101 failed (Prod): https://x'
        self.run_at(*FRIDAY, 17, 5)
        self.assertEqual(self.sent, [('L1', 'off hours:\n- a (Alfa): run 101 failed (Prod): https://x'),
                                     ('P1', 'for James, off hours:\n- a (Alfa): run 101 failed (Prod): https://x')])
        self.run_at(*FRIDAY, 17, 10)
        self.assertEqual(self.sent, [])
        self.run_at(*FRIDAY, 17, 16)
        self.assertEqual(self.sent, [('P1', "for James, off hours:\n- the lead hasn't taken this in 10 minutes: off "
                                            'hours:\n- a (Alfa): run 101 failed (Prod): https://x')])
        self.run_at(*FRIDAY, 18, 0)
        self.assertEqual(self.sent, [])
        self.tick.return_value = ([], None)
        self.run_at(*MONDAY, 8, 0)
        self.assertEqual(self.sent, [('V1', 'held off hours:\n- idle with no job: delta\n- keepalive gap: no run from '
                                            '5:16 PM to 6:00 PM\n- keepalive gap: no run from 6:00 PM to 8:00 AM')])
        self.assertEqual(self.keepalive.saved()['on'], True)

    def test_a_lead_who_took_the_wake_is_not_escalated_and_james_back_wakes_her(self):
        self.run_at(*FRIDAY, 17, 0)
        self.poll.return_value = 'a (Alfa): can\'t see run 101: 401'
        self.flight.return_value = ([{'entry': 'a'}], [])
        self.run_at(*FRIDAY, 17, 5)
        self.assertEqual([session for session, _ in self.sent], ['L1'])
        self.taken.return_value = True
        self.run_at(*FRIDAY, 17, 20)
        self.assertEqual(self.sent, [])
        self.james.return_value = local(*FRIDAY, 17, 30)
        self.run_at(*FRIDAY, 17, 32)
        self.assertEqual(self.sent, [('L1', 'James active at 5:30 PM: on hours again.')])

    def test_a_gap_starting_just_after_a_check_is_nudged_once_within_six_minutes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / 'L1').mkdir()
        state = root / 'state.md'
        state.write_text('# Team state\n\nProxy: on\n', encoding='utf-8')
        self.keepalive.options['state'] = str(state)
        self.enterContext(patch.object(team, 'session_root', return_value=root))
        self.enterContext(patch.object(team, 'newest_sessions', return_value={'lead': {'id': 'L1'},
                                                                              'cloud': {'id': 'P1'}}))

        def talk(*parts):
            events = [{'type': 'user.message', 'timestamp': local(*parts).isoformat(),
                       'data': {'source': 'agent-P1', 'content': 'how is it going'}},
                      {'type': 'tool.execution_start', 'timestamp': (local(*parts) + timedelta(seconds=30)).isoformat(),
                       'data': {'toolName': 'send_session_message', 'arguments': {'session_id': 'P1'}}}]
            with (root / 'L1' / 'events.jsonl').open('a', encoding='utf-8') as stream:
                stream.writelines(json.dumps(event) + '\n' for event in events)

        talk(*FRIDAY, 18, 0)
        nudged = []
        for minute in range(1, 8):
            self.sent.clear()
            self.assertEqual(self.keepalive.nudge(local(*FRIDAY, 18, minute)), 0)
            nudged += [(minute, text) for _, text in self.sent]
        self.assertEqual(nudged, [(6, 'proxy mode: on, and Lead last wrote to James through proxy 5m ago; send him '
                                      'an update (at least every 5m)')])
        talk(*FRIDAY, 18, 7)
        self.keepalive.nudge(local(*FRIDAY, 18, 8))
        self.sent.clear()
        self.keepalive.nudge(local(*FRIDAY, 18, 13))
        self.assertEqual(len(self.sent), 1)
        team_watchdog.mark_checked(local(*FRIDAY, 18, 10))
        self.assertFalse(self.keepalive.full_due(local(*FRIDAY, 18, 14)))
        self.assertTrue(self.keepalive.full_due(local(*FRIDAY, 18, 14, 30)))

    def test_off_hours_scope_keeps_only_p0_p1_and_in_flight_work_and_leaves_the_rest_asleep(self):
        jobs = {'lead': ['p1'], 'runner': ['p3'], 'cloud': ['ship']}
        self.assertEqual(self.keepalive.scoped(jobs), (jobs, ()))
        self.keepalive._save({'on': False})  # pylint: disable=protected-access
        wips = [('p1', {'Priority': 'P1'}, ''), ('p3', {'Priority': 'P3'}, ''), ('ship', {'Priority': 'P3'}, '')]
        self.flight.return_value = ([{'entry': 'ship'}], [])
        with patch.object(team_hours.team_downtime, 'active_wips', return_value=wips):
            self.assertEqual(self.keepalive.scoped(jobs),
                             ({'lead': ['p1'], 'runner': [], 'cloud': ['ship']}, {'runner'}))
        self.keepalive.scope = 'queue'
        self.assertEqual(self.keepalive.scoped(jobs), (jobs, ()))

    def test_a_dry_run_prints_what_the_start_of_off_hours_would_send_and_changes_nothing(self):
        self.tick.return_value = (['stalled: delta idle 61m with a'], None)
        self.flight.return_value = ([{'entry': 'a'}], ['d (Delta) waits on rollout with no run or definition ID'])
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(self.keepalive.run(local(*FRIDAY, 12, 0), dry=True), 0)
        self.assertEqual(self.sent, [])
        self.assertFalse((self.folder / 'hours.json').exists())
        self.assertFalse(self.tick.call_args.kwargs['new'])
        self.assertEqual(out.getvalue(), 'would send lead: Watchdog: off hours:\n- d (Delta) waits on rollout with no run or '
                                         'definition ID\nwould hold for the morning: 1 line(s)\n  stalled: delta idle '
                                         '61m with a\n')


if __name__ == '__main__':
    unittest.main()

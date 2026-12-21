"""Tests for off hours: the on/off-hours clock, the in-flight list, and the heartbeat's work-monitor run."""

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

from dev_cli.ai import teammate as team
from dev_cli.ai import off_hours as team_hours
from dev_cli.core import user as team_user
from dev_cli.ai import _session_runtime as team_watchdog
from tests import ROOT


def local(*parts):
    """An aware time in this machine's zone, as User's clock reads it."""
    return datetime(*parts).astimezone()


FRIDAY, SATURDAY, MONDAY = (2026, 12, 18), (2026, 12, 19), (2026, 12, 21)
TAKEN = team_hours._taken  # pylint: disable=protected-access  # the heartbeat tests patch it


class TestHours(unittest.TestCase):
    def test_a_working_day_ends_at_five_unless_user_was_active_within_the_hour(self):
        early = local(*FRIDAY, 14, 0)
        self.assertEqual(team_hours.hours(local(*FRIDAY, 16, 59), early), (True, 'working hours'))
        self.assertEqual(team_hours.hours(local(*FRIDAY, 17, 0), early)[0], False)
        user = local(*FRIDAY, 17, 30)
        self.assertEqual(team_hours.hours(local(*FRIDAY, 18, 29), user), (True, 'User active at 5:30 PM'))
        self.assertEqual(team_hours.hours(local(*FRIDAY, 18, 30), user),
                         (False, 'after 5:00 PM, User last active 5:30 PM'))

    def test_a_weekend_is_off_until_user_writes(self):
        self.assertEqual(team_hours.hours(local(*SATURDAY, 12, 0), None), (False, 'weekend'))
        self.assertEqual(team_hours.hours(local(*SATURDAY, 12, 0), local(*SATURDAY, 11, 55)),
                         (True, 'User active at 11:55 AM'))

    def test_monday_starts_at_eight(self):
        self.assertEqual(team_hours.hours(local(*MONDAY, 7, 59), None), (False, 'before 8:00 AM'))
        self.assertEqual(team_hours.hours(local(*MONDAY, 8, 0), None), (True, 'working hours'))

    def test_eod_is_off_hours_until_user_writes(self):
        self.assertEqual(team_hours.hours(local(*FRIDAY, 10, 0), None, eod=True), (False, 'EOD'))
        self.assertTrue(team_hours.hours(local(*FRIDAY, 10, 0), local(*FRIDAY, 9, 50), eod=True)[0])

    def test_code_never_counts_as_user(self):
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


def _senders(root):
    """(path, function) for each function in the checkout's code, at the root or in the dev_cli package, that calls
    send_message itself."""
    found = set()
    for path in [*root.glob('*.py'), *root.glob('dev_cli/**/*.py')]:
        if path.name.startswith('test_'):
            continue
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for function in ast.walk(tree):
            if isinstance(function, ast.FunctionDef):
                for node in ast.iter_child_nodes(function):
                    for call in ast.walk(node):
                        if (isinstance(call, ast.Call) and isinstance(call.func, (ast.Attribute, ast.Name))
                                and getattr(call.func, 'attr', getattr(call.func, 'id', None)) == 'send_message'
                                and not any(isinstance(inner, ast.FunctionDef) and call in ast.walk(inner)
                                            for inner in ast.walk(node) if inner is not node)):
                            found.add((path.relative_to(root).as_posix(), function.name))
    return found


class TestSend(unittest.TestCase):
    def test_every_code_sender_opens_with_a_code_opening(self):
        # Each call site that sends a session message, and the opening that keeps it from counting as User: the
        # services' helper (each service's name), a reload ("This is for"), a roster probe ("Roster probe:"), and the
        # approval box's watcher ("pop:"). The hourly sends through its `send` parameter and refuses text
        # without its opening; the status update's PC-first transport is one such parameter. `ai app send` is run
        # by a person, so its message is that person's.
        allowed = {('dev_cli/ai/_session_runtime.py', 'send'), ('dev_cli/ai/teammate.py', 'kickoff'),
                   ('dev_cli/ai/teammate.py', 'probe'), ('dev_cli/ai/pop.py', 'notify'), ('dev_cli/ai/app.py', 'main'),
                   ('dev_cli/ai/off_hours.py', '_at_pc_first')}
        self.assertEqual(_senders(ROOT), allowed)
        not_user = team_user.pattern(team_watchdog.NOT_USER)
        self.assertTrue(not_user.match(team.RELOAD_LEAD.format(name='proxy', user=team_user.name())))
        self.assertIsNone(not_user.match('This is for Alfa: ship it'))

    def test_the_audit_reads_the_package_as_well_as_the_root(self):
        with tempfile.TemporaryDirectory() as folder:
            planted = Path(folder) / 'dev_cli' / 'ai' / 'planted.py'
            planted.parent.mkdir(parents=True)
            planted.write_text('def tell(github):\n    app_bridge.send_message(github, "s1", "hi")\n', encoding='utf-8')
            self.assertEqual(_senders(Path(folder)), {('dev_cli/ai/planted.py', 'tell')})

    def test_the_helper_opens_every_message_with_its_services_name(self):
        with patch.object(team_watchdog.app_bridge, 'send_message') as send:
            team_watchdog.send('github', 's1', 'run 5 failed')
            team_watchdog.send('github', 's1', 'run 5 failed', team_watchdog.WORK)
            team_watchdog.send('github', 's1', 'Watchdog: already marked')
        self.assertEqual([call.args[2] for call in send.call_args_list],
                         ['session-heartbeat: run 5 failed', 'work-monitor: run 5 failed', 'Watchdog: already marked'])


def _wip(entry, owner, wait, flight=None):
    return entry, {'Owner': owner, 'State': 'waiting', 'Waiting on': wait,
                   **({'In flight': flight} if flight else {})}, ''


class TestInFlight(unittest.TestCase):
    def test_each_rollout_or_policy_wait_names_its_runs_or_is_missing(self):
        wips = [_wip('a', 'Alfa', 'rollout (Prod deploy) since 2026-12-18 17:40', 'run 101'),
                _wip('b', 'Gamma', 'policy (checks) since 2026-12-18 17:40',
                     'run 202; any run of 300 after 2026-12-18 18:00'),
                _wip('c', 'Delta', 'rollout (wheel and its vbump) since 2026-12-18 17:40'),
                _wip('d', 'Delta', 'User since 2026-12-18 17:40', 'run 7; build 9; any run of 4 after 2026-12-18 24:00'),
                _wip('e', 'Echo', 'User since 2026-12-18 17:40'), ('f', None, 'unreadable: bad')]
        with patch.object(team_hours.team_downtime, 'active_wips', return_value=wips):
            runs, missing = team_hours.in_flight({'work.txt': 'work'})
        self.assertEqual([(item['entry'], item.get('run'), item.get('definition'), item['prod']) for item in runs],
                         [('a', 101, None, True), ('b', 202, None, False), ('b', None, 300, False),
                          ('d', 7, None, False)])
        self.assertEqual(runs[2]['after'], local(*FRIDAY, 18, 0))
        self.assertEqual(missing, ["c (Delta) waits on rollout with no In flight field: add its run, or the heartbeat "
                                   "can't watch it overnight", "d (Delta): can't read In flight item 'build 9'",
                                   "d (Delta): can't read In flight item 'any run of 4 after 2026-12-18 24:00'",
                                   "f: can't read its WIP (unreadable: bad)"])

    def test_a_nested_rollout_wait_takes_its_headed_ancestors_in_flight_field(self):
        wips = [_wip('parent', 'Alfa', 'User since 2026-12-18 17:40', 'run 5'),
                ('child', {'Owner': 'Alfa', 'State': 'waiting', 'Waiting on': 'rollout (x) since 2026-12-18 17:40'},
                 'Nested under parent\n')]
        with patch.object(team_hours.team_downtime, 'active_wips', return_value=wips):
            self.assertEqual(team_hours.in_flight({'work.txt': 'work'})[1], [])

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


class TestHeartbeat(unittest.TestCase):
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
        self.user = self.enterContext(patch.object(team_hours, 'user_activity', return_value=None))
        self.typed = self.enterContext(patch.object(team_hours, 'typed_at_pc', return_value=None))
        self.tick = self.enterContext(patch.object(team_hours.team_tick, 'run', return_value=([], None)))
        self.flight = self.enterContext(patch.object(team_hours, 'in_flight', return_value=([], [])))
        self.poll = self.enterContext(patch.object(team_hours, 'poll', return_value=None))
        self.taken = self.enterContext(patch.object(team_hours, '_taken', return_value=False))
        self.calls = self.enterContext(patch.object(team_hours.team_calls, 'mismatches', return_value=[]))
        self.sent = []
        config = {'ai': {'teamTick': {'state': 's.md', 'presence': 'lead', 'via': ['cloud'], 'keepalive': True}}}
        self.heartbeat = team_hours.Heartbeat(config, SimpleNamespace(expand_config_path=str), [],
                                              send=lambda github, session, text, opening=None: self.sent.append((session, text))
                                              or subprocess.CompletedProcess([], 0))

    def run_at(self, *parts):
        self.sent.clear()
        return self.heartbeat.run(local(*parts))

    def test_off_hours_wakes_the_lead_only_for_wake_lines_and_holds_the_rest_for_the_morning(self):
        self.tick.return_value = (['idle with no job: delta', 'hourly: downtime worst: a'], None)
        self.run_at(*FRIDAY, 16, 55)
        self.assertEqual(self.sent, [('L1', 'at 4:55 PM:\nidle with no job: delta\nhourly: downtime worst: a')])
        self.flight.return_value = ([{'entry': 'a'}], ['d (Delta) waits on rollout with no run or definition ID'])
        self.run_at(*FRIDAY, 17, 0)
        self.assertEqual(self.sent, [('L1', 'off hours:\n- d (Delta) waits on rollout with no run or definition ID')])
        self.assertIsNone(self.tick.call_args.kwargs['hourly'])
        self.poll.return_value = 'a (Alfa): run 101 failed (Prod): https://x'
        self.run_at(*FRIDAY, 17, 5)
        self.assertEqual(self.sent, [('L1', 'off hours:\n- a (Alfa): run 101 failed (Prod): https://x'),
                                     ('P1', 'for User, off hours:\n- a (Alfa): run 101 failed (Prod): https://x')])
        self.run_at(*FRIDAY, 17, 10)
        self.assertEqual(self.sent, [])
        self.run_at(*FRIDAY, 17, 16)
        self.assertEqual(self.sent, [('P1', "for User, off hours:\n- the lead hasn't taken this in 10 minutes: off "
                                            'hours:\n- a (Alfa): run 101 failed (Prod): https://x')])
        self.run_at(*FRIDAY, 18, 0)
        self.assertEqual(self.sent, [])
        self.tick.return_value = ([], None)
        self.run_at(*MONDAY, 8, 0)
        self.assertEqual(self.sent, [('L1', 'held off hours:\n- idle with no job: delta (5 times)\n- heartbeat gap: no '
                                            'run from 5:16 PM to 6:00 PM\n- heartbeat gap: no run from 6:00 PM to 8:00 AM')])
        self.assertEqual(self.heartbeat.saved()['on'], True)

    def test_a_held_line_repeated_but_for_its_durations_keeps_only_the_newest_counted(self):
        # The 12-21 morning message carried 53 "stalled:" lines that differed only in the idle minutes.
        for minute in range(0, 15, 5):
            self.tick.return_value = ([f'stalled: alfa idle {61 + minute}m with a, b', 'order: item 3: PR 12 has merge '
                                       'conflicts', f'order: item {minute}: PR 12 has merge conflicts'], None)
            self.run_at(*FRIDAY, 17, minute)
        self.tick.return_value = ([], None)
        self.run_at(*MONDAY, 8, 0)
        self.assertEqual(self.sent[0][1].splitlines(), [
            'held off hours:', '- stalled: alfa idle 71m with a, b (3 times)',
            '- order: item 3: PR 12 has merge conflicts (3 times)', '- order: item 0: PR 12 has merge conflicts',
            '- order: item 5: PR 12 has merge conflicts', '- order: item 10: PR 12 has merge conflicts',
            '- heartbeat gap: no run from 5:10 PM to 8:00 AM'])

    def test_a_lead_who_took_the_wake_is_not_escalated_and_user_back_wakes_her(self):
        self.run_at(*FRIDAY, 17, 0)
        self.poll.return_value = 'a (Alfa): can\'t see run 101: 401'
        self.flight.return_value = ([{'entry': 'a'}], [])
        self.run_at(*FRIDAY, 17, 5)
        self.assertEqual([session for session, _ in self.sent], ['L1'])
        self.taken.return_value = True
        self.run_at(*FRIDAY, 17, 20)
        self.assertEqual(self.sent, [])
        self.user.return_value = local(*FRIDAY, 17, 30)
        self.run_at(*FRIDAY, 17, 32)
        self.assertEqual(self.sent, [('L1', 'User active at 5:30 PM: on hours again.')])

    def hourly(self):
        sent = []

        def send(now, text, path=None, send=None):
            Path(path).write_text(json.dumps({'sent': now.isoformat()}), encoding='utf-8')
            sent.append((now, text))
            self.transports.append(send)
            return True, 'sent'
        self.transports = []
        updater = Mock(check=Mock(return_value=''), send=Mock(side_effect=send))
        self.heartbeat.hourly = lambda: updater
        self.enterContext(patch.object(team, 'newest_sessions', return_value={
            member: row for member, row in ROWS.items()}))
        return updater, sent

    def test_while_user_is_active_new_update_lines_go_out_at_most_every_five_minutes(self):
        updater, sent = self.hourly()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(team_hours.update(lambda: updater, '  PR 5 merged ', local(*FRIDAY, 18, 1)), 0)
        self.user.return_value = local(*FRIDAY, 18, 0)
        self.heartbeat.status(local(*FRIDAY, 18, 2))
        self.assertEqual(sent, [(local(*FRIDAY, 18, 2), "Here's where the team stands at 6:02 PM.\n\n"
                                                        '- 6:01 PM: PR 5 merged\n')])
        with redirect_stdout(io.StringIO()):
            team_hours.update(lambda: updater, 'Batch deploy started', local(*FRIDAY, 18, 3))
        self.heartbeat.status(local(*FRIDAY, 18, 6))
        self.assertEqual(len(sent), 1)
        self.heartbeat.status(local(*FRIDAY, 18, 7))
        self.assertEqual(sent[-1][1], "Here's where the team stands at 6:07 PM.\n\n- 6:03 PM: Batch deploy started\n")
        self.user.return_value = local(*FRIDAY, 18, 10)
        self.heartbeat.status(local(*FRIDAY, 18, 11))
        self.assertEqual(len(sent), 2)
        self.heartbeat.status(local(*FRIDAY, 18, 12))
        self.assertEqual(sent[-1], (local(*FRIDAY, 18, 12),
                                    "Here's where the team stands at 6:12 PM. No changes since 6:07 PM.\n"))
        self.assertNotIn('No changes', sent[0][1] + sent[1][1])

    def test_an_update_shows_at_the_pc_only_while_users_newest_message_was_typed_there(self):
        _, sent = self.hourly()
        self.user.return_value = self.typed.return_value = local(*FRIDAY, 18, 0)
        self.heartbeat.status(local(*FRIDAY, 18, 2))
        self.typed.return_value = local(*FRIDAY, 17, 58)
        self.heartbeat.status(local(*FRIDAY, 18, 7))
        self.assertEqual(len(sent), 2)
        self.assertEqual(self.transports, [team_hours._at_pc_first,  # pylint: disable=protected-access
                                           team_hours.app_bridge.send_message])

    def test_an_update_the_pc_cant_show_goes_to_the_relay(self):
        relay = self.enterContext(patch.object(team_hours.app_bridge, 'send_message',
                                               return_value=subprocess.CompletedProcess([], 0)))
        outcomes = (subprocess.CompletedProcess([], 0), subprocess.CompletedProcess([], 3),
                    subprocess.TimeoutExpired('powershell.exe', 60), OSError('disk full'))
        for outcome in outcomes:
            with self.subTest(outcome=outcome), patch.object(team_hours, 'show_at_pc', side_effect=[outcome]):
                relay.reset_mock()
                self.assertEqual(team_hours._at_pc_first('github', 'P1', 'update').returncode, 0)  # pylint: disable=protected-access
                self.assertEqual(relay.call_count, 0 if outcome is outcomes[0] else 1)

    def test_a_quiet_first_cycle_says_no_changes_since_ten_minutes_ago(self):
        _, sent = self.hourly()
        self.user.return_value = local(*FRIDAY, 18, 0)
        self.heartbeat.status(local(*FRIDAY, 18, 2))
        self.assertEqual(sent, [(local(*FRIDAY, 18, 2),
                                 "Here's where the team stands at 6:02 PM. No changes since 5:52 PM.\n")])

    def test_only_the_leads_session_records_an_update(self):
        updater = Mock(check=Mock(return_value=''))
        with patch.dict(team_hours.os.environ, {team_hours.team_tick.RUNNER_ENV: 'C1'}):
            with self.assertRaises(ValueError):
                team_hours.update(lambda: updater, 'PR 5 merged', local(*FRIDAY, 18, 1), lead=lambda: 'L1')
        with patch.dict(team_hours.os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                team_hours.update(lambda: updater, 'PR 5 merged', local(*FRIDAY, 18, 1), lead=lambda: None)
        with patch.dict(team_hours.os.environ, {team_hours.team_tick.RUNNER_ENV: 'L1'}), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(team_hours.update(lambda: updater, 'PR 5 merged', local(*FRIDAY, 18, 1),
                                               lead=lambda: 'L1'), 0)
        self.assertEqual([text for _, text in team_hours.updates()], ['PR 5 merged'])

    def test_status_update_list_shows_todays_lines_sent_or_queued_and_the_draft(self):
        team_hours.updates_path().write_text(''.join(
            json.dumps({'at': local(*day, 18, minute).isoformat(), 'text': text}) + '\n'
            for day, minute, text in ((MONDAY, 1, 'not today'), (FRIDAY, 1, 'PR 5 merged'), (FRIDAY, 6, 'Deploy started'))),
            encoding='utf-8')
        (self.folder / 'update-sent.json').write_text(json.dumps({'sent': local(*FRIDAY, 18, 5).isoformat()}),
                                                      encoding='utf-8')
        hourly = Mock(draft=Mock(return_value='6:10 PM draft\n'))
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(team_hours.status_update(['list'], lambda: hourly, now=local(*FRIDAY, 18, 10)), 0)
        self.assertEqual(out.getvalue(), '6:01 PM  sent  PR 5 merged\n6:06 PM  queued  Deploy started\n\n'
                                         '45-minute draft:\n6:10 PM draft\n')

    def test_updates_alone_never_keep_user_active(self):
        updater, sent = self.hourly()
        with redirect_stdout(io.StringIO()):
            team_hours.update(lambda: updater, 'PR 5 merged', local(*FRIDAY, 18, 1))
        self.user.return_value = None
        self.heartbeat.status(local(*FRIDAY, 18, 2))
        self.user.return_value = local(*FRIDAY, 17, 50)
        self.heartbeat.status(local(*FRIDAY, 18, 2))
        self.assertEqual(sent, [])

    def test_an_update_line_the_lint_flags_is_not_recorded(self):
        updater = Mock(check=Mock(return_value='line 1: jargon'))
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(team_hours.update(lambda: updater, 'PR 5 LGTM', local(*FRIDAY, 18, 1)), 1)
        self.assertIn('not recorded', out.getvalue())
        self.assertEqual(team_hours.updates(), [])
        for text in ('  ', '-x', '--send now'):
            with self.assertRaises(ValueError):
                team_hours.update(lambda: updater, text)
        for text in ('-h', '--help'):
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(team_hours.update(lambda: updater, text), 0)
            self.assertIn('usage: ai status-update add', out.getvalue())
        self.assertEqual(team_hours.updates(), [])

    def test_the_full_check_runs_once_four_and_a_half_minutes_have_passed(self):
        team_watchdog.mark_checked(local(*FRIDAY, 18, 10))
        self.assertFalse(self.heartbeat.full_due(local(*FRIDAY, 18, 14)))
        self.assertTrue(self.heartbeat.full_due(local(*FRIDAY, 18, 14, 30)))

    def test_off_hours_scope_keeps_only_p0_p1_and_in_flight_work_and_leaves_the_rest_asleep(self):
        jobs = {'lead': ['p1'], 'runner': ['p3'], 'cloud': ['ship']}
        self.assertEqual(self.heartbeat.scoped(jobs), (jobs, ()))
        self.heartbeat._save({'on': False})  # pylint: disable=protected-access
        wips = [('p1', {'Priority': 'P1'}, ''), ('p3', {'Priority': 'P3'}, ''), ('ship', {'Priority': 'P3'}, '')]
        self.flight.return_value = ([{'entry': 'ship'}], [])
        with patch.object(team_hours.team_downtime, 'active_wips', return_value=wips):
            self.assertEqual(self.heartbeat.scoped(jobs),
                             ({'lead': ['p1'], 'runner': [], 'cloud': ['ship']}, {'runner'}))
        self.heartbeat.scope = 'queue'
        self.assertEqual(self.heartbeat.scoped(jobs), (jobs, ()))

    def test_a_wake_that_fails_reaches_proxy_and_is_tried_again(self):
        self.run_at(*FRIDAY, 17, 0)
        self.flight.return_value = ([{'entry': 'a'}], [])
        self.poll.return_value = "a (Alfa): can't see run 101: 401 at 17:05"
        self.heartbeat.send = lambda github, session, text, opening=None: (self.sent.append((session, text))
                                                             or subprocess.CompletedProcess([], 1 if session == 'L1'
                                                                                            else 0))
        self.run_at(*FRIDAY, 17, 5)
        self.assertEqual([session for session, _ in self.sent], ['L1', 'P1'])
        self.assertIn("couldn't reach the lead: a (Alfa): can't see run 101", self.sent[1][1])
        self.heartbeat.send = lambda github, session, text, opening=None: (self.sent.append((session, text))
                                                             or subprocess.CompletedProcess([], 0))
        self.poll.return_value = "a (Alfa): can't see run 101: 401 at 17:10"
        self.run_at(*FRIDAY, 17, 10)
        self.assertEqual([session for session, _ in self.sent], ['L1'])
        self.poll.return_value = "a (Alfa): can't see run 101: 503 at 17:15"
        self.run_at(*FRIDAY, 17, 15)
        self.assertEqual(self.sent, [])

    def test_a_repair_failing_with_new_error_text_each_run_wakes_the_lead_and_tells_user_once(self):
        self.run_at(*FRIDAY, 17, 0)
        reached = {'L1': False}
        self.heartbeat.send = lambda github, session, text, opening=None: (self.sent.append((session, text))
                                                             or subprocess.CompletedProcess([], 0 if reached.get(
                                                                 session, True) else 1))
        sessions = []
        for minute, member, error in ((5, 'lead', 'host_failed'), (10, 'lead', 'timed out'),
                                      (15, 'cloud', 'host_failed'), (20, 'cloud', 'timed out')):
            reached['L1'] = member != 'lead'
            failed = [['t', member, 'resume', 's1', f'failed: {error}']]
            with patch.object(team_hours, '_failed_repairs', return_value=failed):
                self.run_at(*FRIDAY, 17, minute)
            sessions.append([session for session, _ in self.sent])
        # The lead can't be resumed: each run tries her again, and the user hears it once; then the relay can't be
        # resumed: the lead is woken once.
        self.assertEqual(sessions, [['L1', 'P1'], ['L1'], ['L1'], []])

    def test_held_lines_stay_until_the_morning_send_reaches_the_runner(self):
        self.tick.return_value = (['idle with no job: delta'], None)
        self.run_at(*FRIDAY, 17, 0)
        self.tick.return_value = ([], None)
        self.heartbeat.send = lambda github, session, text, opening=None: (self.sent.append((session, text))
                                                             or subprocess.CompletedProcess([], 1))
        self.run_at(*MONDAY, 8, 0)
        self.heartbeat.send = lambda github, session, text, opening=None: (self.sent.append((session, text))
                                                             or subprocess.CompletedProcess([], 0))
        self.run_at(*MONDAY, 8, 5)
        self.assertEqual(len(self.sent), 1)
        self.assertIn('idle with no job: delta', self.sent[0][1])
        self.run_at(*MONDAY, 8, 10)
        self.assertEqual(self.sent, [])

    def test_a_failing_run_tells_the_lead_once_and_proxy_off_hours(self):
        self.enterContext(patch.object(team, 'newest_sessions', return_value=ROWS))
        self.heartbeat._save({'on': False})  # pylint: disable=protected-access
        failing = [True]

        def broken():
            if failing[0]:
                raise ValueError("time data '2026-12-18 24:00'")
        with redirect_stdout(io.StringIO()):
            self.assertFalse(self.heartbeat.guarded(broken, local(*FRIDAY, 20, 0)))
            self.assertFalse(self.heartbeat.guarded(broken, local(*FRIDAY, 20, 5)))
            # a passing status step every minute never clears the failing run's record (S-KA-7)
            self.assertTrue(self.heartbeat.guarded(lambda: None, local(*FRIDAY, 20, 6)))
            self.assertFalse(self.heartbeat.guarded(broken, local(*FRIDAY, 20, 10)))
        self.assertEqual([session for session, _ in self.sent], ['L1', 'P1'])
        failing[0] = False
        self.assertTrue(self.heartbeat.guarded(broken, local(*FRIDAY, 20, 15)))
        self.assertFalse((self.folder / 'failed-broken.txt').exists())

    def test_a_wake_counts_as_taken_only_once_a_turn_ends_after_it(self):
        path = self.folder / 'events.jsonl'
        at = local(*FRIDAY, 17, 0)
        events = [{'type': 'assistant.turn_end', 'timestamp': (at - timedelta(minutes=1)).isoformat()},
                  {'type': 'user.message', 'timestamp': (at + timedelta(seconds=5)).isoformat(),
                   'data': {'content': 'Watchdog: off hours:'}}]
        path.write_text(''.join(json.dumps(event) + '\n' for event in events), encoding='utf-8')
        self.assertFalse(TAKEN(path, at))
        with path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'type': 'assistant.turn_end', 'timestamp': (at + timedelta(minutes=1))
                                     .isoformat()}) + '\n')
        self.assertTrue(TAKEN(path, at))

    def test_a_dry_run_prints_what_the_start_of_off_hours_would_send_and_changes_nothing(self):
        self.tick.return_value = (['stalled: delta idle 61m with a'], None)
        self.flight.return_value = ([{'entry': 'a'}], ['d (Delta) waits on rollout with no run or definition ID'])
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(self.heartbeat.run(local(*FRIDAY, 12, 0), dry=True), 0)
        self.assertEqual(self.sent, [])
        self.assertFalse((self.folder / 'hours.json').exists())
        self.assertFalse(self.tick.call_args.kwargs['new'])
        self.assertEqual(out.getvalue(), 'would send lead: work-monitor: off hours:\n- d (Delta) waits on rollout with no run or '
                                         'definition ID\nwould hold for the morning: 1 line(s)\n  stalled: delta idle '
                                         '61m with a\n')


if __name__ == '__main__':
    unittest.main()

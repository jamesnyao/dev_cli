"""Tests for off hours: the on/off-hours clock, the in-flight list, and the code-opening audit."""

import ast
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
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
                   ('dev_cli/ai/status_update.py', '_at_pc_first')}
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


if __name__ == '__main__':
    unittest.main()

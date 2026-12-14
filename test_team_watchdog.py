"""Tests for the team watchdog: repairs, their log, and the scheduled task, with no app or Task Scheduler touched."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import team
import team_watchdog

NOW = datetime(2026, 12, 14, 22, 0, tzinfo=timezone.utc)
OK = subprocess.CompletedProcess([], 0, '', '')


def row(session, activity, interrupted=False):
    return {'id': session, 'status': {'activity': {'status': activity}, 'was_interrupted': interrupted}}


class TestRepair(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(team_watchdog, 'state_dir', return_value=self.folder))
        self.resume = self.enterContext(patch.object(team_watchdog.app_bridge, 'resume', return_value=OK))
        self.send = self.enterContext(patch.object(team_watchdog.app_bridge, 'send_message', return_value=OK))

    def repair(self, primaries, minutes=0):
        with redirect_stdout(io.StringIO()):
            return team_watchdog.repair('github', primaries, 'lima', NOW + timedelta(minutes=minutes))

    def test_an_offline_or_unknown_session_is_resumed_at_most_once_per_half_hour(self):
        primaries = {'zulu': row('z1', 'offline'), 'romeo': row('r1', 'unknown'), 'alpha': row('a1', 'busy')}
        for minutes in (0, 10, 31):
            self.assertEqual(self.repair(primaries, minutes), 2)
        self.assertEqual([call.args[1] for call in self.resume.call_args_list], ['z1', 'r1', 'z1', 'r1'])
        self.send.assert_not_called()

    def test_an_interrupted_idle_member_is_woken_twice_then_escalated_once(self):
        primaries = {'zulu': row('z1', 'idle', True), 'lima': row('l1', 'busy')}
        for minutes in (0, 10, 31, 62, 93, 124):
            self.repair(primaries, minutes)
        sent = [call.args[1:] for call in self.send.call_args_list]
        self.assertEqual([session for session, _ in sent], ['z1', 'z1', 'l1'])
        self.assertEqual(sent[0][1], team_watchdog.WAKE)
        self.assertIn('zulu is still interrupted and idle after 2 wakes (session z1)', sent[2][1])
        # Recovery clears her state, and so does a new session for her: either starts the wakes over.
        self.repair({**primaries, 'zulu': row('z1', 'busy')}, 130)
        self.repair(primaries, 131)
        self.repair({**primaries, 'zulu': row('z2', 'idle', True)}, 132)
        self.assertEqual([call.args[1] for call in self.send.call_args_list[3:]], ['z1', 'z2'])

    def test_an_interrupted_busy_or_idle_uninterrupted_member_is_left_alone(self):
        self.assertEqual(self.repair({'zulu': row('z1', 'busy', True), 'romeo': row('r1', 'idle')}), 0)
        self.send.assert_not_called()
        self.resume.assert_not_called()

    def test_without_an_escalation_target_the_failure_is_logged_once(self):
        primaries = {'zulu': row('z1', 'idle', True)}
        for minutes in (0, 31, 62, 93):
            self.repair(primaries, minutes)
        log = (self.folder / 'repairs.log').read_text(encoding='utf-8')
        self.assertEqual(log.count('\tescalate\t'), 1)
        self.assertIn('\tzoe\tescalate\tz1\tlenora failed', log)
        self.assertEqual(self.send.call_count, 2)

    def test_check_lists_the_last_day_of_repairs_and_skips_malformed_lines(self):
        self.repair({'zulu': row('z1', 'unknown')})
        with (self.folder / 'repairs.log').open('a', encoding='utf-8') as stream:
            stream.write('not a line\n2026-12-12T00:00:00+00:00\trin\twake\tr1\tok\n')
        self.assertEqual(team_watchdog.recent(NOW + timedelta(minutes=5)),
                         ['repaired  2026-12-14T22:00:00+00:00  zulu  resume  z1  ok'])

    def test_the_app_starts_detached_minimized_and_without_focus(self):
        with patch.object(team_watchdog.subprocess, 'Popen') as popen, redirect_stdout(io.StringIO()):
            team_watchdog.launch_app('github', NOW)
        self.assertEqual(popen.call_args.args[0], ['github'])
        options = popen.call_args.kwargs
        if team_watchdog.WINDOWS:
            self.assertEqual(options['startupinfo'].wShowWindow, team_watchdog.SW_SHOWMINNOACTIVE)
            self.assertTrue(options['creationflags'] & subprocess.DETACHED_PROCESS)
        else:
            self.assertTrue(options['start_new_session'])
        self.assertIn('\tapp\tlaunch\t-\tstarted', (self.folder / 'repairs.log').read_text(encoding='utf-8'))

    def test_a_failing_credential_is_logged_once_per_half_hour_and_cleared_when_it_works(self):
        results = {'az': 1, 'gh': 0}

        def run(command, **_):
            return subprocess.CompletedProcess(command, results[Path(command[0]).stem.lower()], '', '')

        with patch.object(team_watchdog.shutil, 'which', side_effect=lambda tool: tool), \
                patch.object(team_watchdog.subprocess, 'run', side_effect=run), redirect_stdout(io.StringIO()):
            self.assertEqual(team_watchdog.credentials(NOW), 1)
            self.assertEqual(team_watchdog.credentials(NOW + timedelta(minutes=10)), 1)
            results['az'] = 0
            self.assertEqual(team_watchdog.credentials(NOW + timedelta(minutes=20)), 0)
            results['az'] = 1
            team_watchdog.credentials(NOW + timedelta(minutes=21))
        log = (self.folder / 'repairs.log').read_text(encoding='utf-8')
        self.assertEqual(log.count('\tcredentials\tado\t-\tfailed'), 2)
        self.assertNotIn('\tgithub\t', log)

    def test_check_starts_the_app_only_with_repair(self):
        with patch.object(team.app_bridge, 'github_command', return_value='github'), \
                patch.object(team.app_bridge, 'list_sessions', side_effect=ValueError('app not running')), \
                patch.object(team_watchdog, 'launch_app') as launch:
            with self.assertRaisesRegex(ValueError, 'app not running'):
                team.check({}, False, '/work')
            launch.assert_not_called()
            self.assertEqual(team.check({}, False, '/work', repair=True), 1)
        launch.assert_called_once()


class TestScheduledTask(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.enterContext(patch.object(team_watchdog, 'WINDOWS', True))
        self.enterContext(patch.object(team_watchdog.subprocess, 'run', side_effect=self.schtasks))

    def schtasks(self, command, **_):
        self.calls.append(command)
        if '/XML' in command:
            self.xml = Path(command[command.index('/XML') + 1]).read_text(encoding='utf-16')
        return subprocess.CompletedProcess(command, 0, 'SUCCESS', '')

    def watchdog(self, *arguments):
        with redirect_stdout(io.StringIO()):
            return team_watchdog.watchdog(*arguments)

    def test_install_registers_a_windowless_task_every_ten_minutes_and_at_logon(self):
        self.assertEqual(self.watchdog('install', 'D:\\work', 'lima'), 0)
        self.assertEqual(self.calls[0][:3], ['schtasks', '/Create', '/TN'])
        for part in ('<LogonTrigger>', '<Interval>PT10M</Interval>', '<MultipleInstancesPolicy>IgnoreNew',
                     'ai team check --repair --escalate lima', '<WorkingDirectory>D:\\work</WorkingDirectory>'):
            self.assertIn(part, self.xml)

    def test_status_and_uninstall_query_and_delete_the_task(self):
        self.watchdog('status', 'D:\\work')
        self.watchdog('uninstall', 'D:\\work')
        self.assertEqual([call[1] for call in self.calls], ['/Query', '/Delete'])
        self.assertTrue(all(team_watchdog.TASK in call for call in self.calls))

    def test_only_windows_has_a_scheduled_task(self):
        with patch.object(team_watchdog, 'WINDOWS', False), self.assertRaisesRegex(ValueError, 'cron'):
            self.watchdog('install', '/work')


if __name__ == '__main__':
    unittest.main()

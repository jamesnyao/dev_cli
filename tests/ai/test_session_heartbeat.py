"""Tests for session_heartbeat: the heartbeat's scheduled task."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from dev_cli.ai import teammate as team
from dev_cli.ai import _commands as team_commands
from dev_cli.ai import _session_runtime as team_watchdog
from dev_cli.ai import session_heartbeat


class TestScheduledTask(unittest.TestCase):
    def setUp(self):
        self.calls, self.legacy, self.create, self.stuck = [], True, 0, False
        self.enterContext(patch.object(team_watchdog, 'WINDOWS', True))
        self.enterContext(patch.object(team_watchdog.subprocess, 'run', side_effect=self.schtasks))

    def schtasks(self, command, **_):
        self.calls.append(command)
        if '/XML' in command:
            self.xml = Path(command[command.index('/XML') + 1]).read_text(encoding='utf-16')
        legacy = any(name in command for name in team_watchdog.LEGACY_TASKS)
        code = self.create if '/Create' in command else int(legacy and (not self.legacy or self.stuck and '/Delete' in command))
        return subprocess.CompletedProcess(command, code, 'SUCCESS', '')

    def task_action(self, *arguments):
        with redirect_stdout(io.StringIO()):
            return session_heartbeat.task_action(*arguments)

    def test_install_registers_a_windowless_task_every_ten_minutes_and_at_logon(self):
        with patch.dict(team_watchdog.os.environ, {'DEV': 'D:\\work\\', 'DEVCONFIG': 'box'}):
            self.assertEqual(self.task_action('install', 'D:\\work', 'delta'), 0)
        self.assertEqual(self.calls[0][:3], ['schtasks', '/Create', '/TN'])
        for part in ('<LogonTrigger>', '<Interval>PT5M</Interval>', '<MultipleInstancesPolicy>IgnoreNew',
                     '<WakeToRun>true</WakeToRun>',
                     'team_watchdog.py&quot; --env &quot;DEV=D:\\work&quot; --env &quot;DEVCONFIG=box&quot; '
                     'ai session-heartbeat run --escalate delta', '<WorkingDirectory>D:\\work</WorkingDirectory>'):
            self.assertIn(part, self.xml)

    def test_install_removes_the_old_task_name_only_after_the_new_task_is_registered(self):
        def install():
            self.calls.clear()
            with patch.dict(team_watchdog.os.environ, {'DEV': 'D:\\work', 'DEVCONFIG': 'box'}):
                self.task_action('install', 'D:\\work')
            return [(call[1], call[3]) for call in self.calls]
        new, (old, older) = team_watchdog.TASK, team_watchdog.LEGACY_TASKS
        self.assertEqual(install(), [('/Create', new), ('/Query', old), ('/Delete', old), ('/Query', older),
                                     ('/Delete', older)])
        self.legacy = False
        self.assertEqual(install(), [('/Create', new), ('/Query', old), ('/Query', older)])
        self.legacy, self.create = True, 1
        self.assertEqual(install(), [('/Create', new)])
        # A legacy task that won't delete would run beside the new one, so install fails and names it.
        self.create, self.stuck = 0, True
        with patch.dict(team_watchdog.os.environ, {'DEV': 'D:\\work', 'DEVCONFIG': 'box'}), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(session_heartbeat.task_action('install', 'D:\\work'), 1)
        self.assertIn(f'still registered: "{old}"', out.getvalue())

    def test_install_refuses_without_the_dev_shell_context(self):
        with patch.dict(team_watchdog.os.environ, {'DEV': 'D:\\work'}, clear=True), \
                self.assertRaisesRegex(ValueError, 'DEVCONFIG is not set'):
            self.task_action('install', 'D:\\work')
        self.assertEqual(self.calls, [])

    def test_status_and_uninstall_query_and_delete_the_task(self):
        self.task_action('status', 'D:\\work')
        self.task_action('uninstall', 'D:\\work')
        self.assertEqual([(call[1], call[3]) for call in self.calls],
                         [('/Query', team_watchdog.TASK), ('/Delete', team_watchdog.TASK),
                          *[(verb, name) for name in team_watchdog.LEGACY_TASKS for verb in ('/Query', '/Delete')]])

    def test_status_is_healthy_only_when_enabled_and_a_check_finished_recently(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(team_watchdog, 'state_dir', return_value=folder))
        now = datetime(2026, 12, 15, 19, 30, tzinfo=timezone.utc)
        listing = 'Scheduled Task State: {}\r\nLast Result: 1\r\n'
        installed = subprocess.CompletedProcess([], 0, listing.format('Enabled'), '')
        cases = [(subprocess.CompletedProcess([], 1, '', 'ERROR: The system cannot find the file specified.'), None,
                  1, 'not installed'),
                 (installed, None, 1, 'last completed check never'),  # every run crashed: no stamp
                 (installed, now - timedelta(minutes=40), 1, '40m ago'),
                 (installed, now - timedelta(minutes=7), 0, 'installed, Enabled; last completed check 7m ago'),
                 (subprocess.CompletedProcess([], 0, listing.format('Disabled'), ''), now, 1, 'installed, Disabled')]
        for result, finished, status, text in cases:
            (folder / 'last-check.txt').unlink(missing_ok=True)
            if finished:
                team_watchdog.mark_checked(finished)
            with self.subTest(text=text), redirect_stdout(io.StringIO()) as out:
                self.assertEqual(session_heartbeat._status(result, now), status)  # pylint: disable=protected-access
                self.assertIn(text, out.getvalue())

    def test_a_scheduled_check_stamps_its_completion_even_with_drift(self):
        with patch.object(team, 'check', return_value=1), \
                patch.object(team_watchdog, 'running', return_value=True), \
                patch.object(team_watchdog, 'mark_checked') as mark, patch.dict(team_watchdog.os.environ, {team_commands.SESSION_ENV: ''}):
            self.assertEqual(team.main('session-heartbeat', {}, ['run'], '/work', [], [], str), 1)
            mark.assert_called_once()
        with patch.object(team, 'check', side_effect=RuntimeError('crash')), \
                patch.object(team_watchdog, 'mark_checked') as mark, patch.dict(team_watchdog.os.environ, {team_commands.SESSION_ENV: ''}), self.assertRaises(RuntimeError):
            team.main('session-heartbeat', {}, ['run'], '/work', [], [], str)
        mark.assert_not_called()

    def test_only_windows_has_a_scheduled_task(self):
        with patch.object(team_watchdog, 'WINDOWS', False), self.assertRaisesRegex(ValueError, 'cron'):
            self.task_action('install', '/work')

if __name__ == '__main__':
    unittest.main()

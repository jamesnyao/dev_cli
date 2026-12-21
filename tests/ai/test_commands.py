"""Tests for the team's `ai` command names: the old `ai team ...` aliases and the session refusal of `run`."""

from contextlib import redirect_stdout
from datetime import date
import io
import unittest
from unittest.mock import patch

from dev_cli.ai import teammate as team
from dev_cli.ai import proxy_monitor as team_calls
from dev_cli.ai import _commands as team_commands
from dev_cli.ai import session_heartbeat_pager as team_timers


class TestTranslate(unittest.TestCase):
    def test_each_old_command_line_runs_its_new_command_with_a_notice(self):
        cases = [
            (['specs'], ['teammate', 'list']),
            (['check'], ['teammate', 'check']),
            (['check', '--repair', '--escalate', 'alice-agent'],
             ['session-heartbeat', 'run', '--escalate', 'alice-agent']),
            (['set-session', 'alice-agent', 's1'], ['teammate', 'set', 'alice-agent', 's1']),
            (['cost', '--since', '2h'], ['stats', 'cost', '--since', '2h']),
            (['copilot-keepalive', 'install'], ['session-heartbeat', 'install']),
            (['keepalive-watch', 'status'], ['session-heartbeat-pager', 'status']),
            (['tick'], ['work-monitor', 'status']),
            (['tick', '--new'], ['work-monitor', 'run']),
            (['hours', '--dry-run'], ['off-hours', 'dry-run']),
            (['order', 'add', 'x'], ['blocked', 'add', 'x']),
            (['box', 'key', 'list'], ['pop', 'key', 'list']),
            (['update', 'line'], ['status-update', 'add', 'line']),
            (['brief', '--check', 'b.md'], ['status-update', 'lint', 'b.md']),
            (['report', '--hourly'], ['status-update', 'list']),
            (['report', '--hourly', '--send', '--file', 'f'], ['status-update', 'send', '--file', 'f']),
            (['report', '--since', '2h'], ['summary-report', 'draft', '--since', '2h']),
            ([], ['-h']),
        ]
        for old, new in cases:
            with self.subTest(old=old):
                arguments, notice = team_commands.translate(['team', *old], date(2026, 12, 19))
                self.assertEqual(arguments, new)
                self.assertEqual(notice, f"renamed: use ai {' '.join(new[:2])}")

    def test_an_unknown_verb_and_any_alias_after_the_window_are_refused(self):
        with self.assertRaisesRegex(ValueError, 'ai team nope is not a command; see ai -h'):
            team_commands.translate(['team', 'nope'], date(2026, 12, 19))
        last_day = team_commands.RENAMED_UNTIL
        self.assertEqual(team_commands.translate(['team', 'specs'], last_day)[0], ['teammate', 'list'])
        with self.assertRaisesRegex(ValueError, '^ai team specs was renamed: use ai teammate list$'):
            team_commands.translate(['team', 'specs'], date(2026, 12, 26))


class TestRun(unittest.TestCase):
    def test_each_services_run_is_refused_from_an_agent_session_and_points_to_status(self):
        runs = {'session-heartbeat': lambda: team.main('session-heartbeat', {}, ['run'], '/work', [], [], str),
                'session-heartbeat-pager': lambda: team_timers.main({}, ['run']),
                'proxy-monitor': lambda: team_calls.main({}, ['run'])}
        with patch.dict('os.environ', {team_commands.SESSION_ENV: 's-1'}), redirect_stdout(io.StringIO()):
            for name, run in runs.items():
                with self.subTest(name=name), \
                        self.assertRaisesRegex(ValueError, f'session s-1. Use ai {name} status$'):
                    run()
        with patch.dict('os.environ', {team_commands.SESSION_ENV: ''}):
            self.assertIsNone(team_commands.refuse_session('proxy-monitor'))


if __name__ == '__main__':
    unittest.main()

"""Tests for the session heartbeat's pager: its status, and its one page per stale stretch."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from dev_cli.ai import session_heartbeat_pager


def local(*parts):
    return datetime(*parts).astimezone()


class TestTimers(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch('dev_cli.ai._session_runtime.state_dir', return_value=self.root / 'state'))

    def test_status_fails_when_the_task_is_off_or_the_heartbeat_is_stale(self):
        now = datetime.now(timezone.utc)
        listing = 'Scheduled Task State: {}\r\n'
        cases = [('Enabled', timedelta(minutes=5), 0), ('Enabled', timedelta(minutes=20), 1),
                 ('Enabled', None, 1), ('Disabled', timedelta(minutes=5), 1)]
        for state, age, status in cases:
            with self.subTest(state=state, age=age), patch('dev_cli.ai._session_runtime.WINDOWS', True), \
                    patch('dev_cli.ai._session_runtime.schtasks', return_value=subprocess.CompletedProcess([], 0, listing.format(state))), \
                    patch('dev_cli.ai._session_runtime.last_checked', return_value=now - age if age else None), \
                    redirect_stdout(io.StringIO()) as out:
                self.assertEqual(session_heartbeat_pager.main({}, ['status']), status)
            self.assertEqual('(stale)' in out.getvalue(), not age or age > session_heartbeat_pager.STALE)

    def test_the_watch_alerts_once_per_stale_stretch_and_again_after_a_failed_send(self):
        now = local(2026, 12, 18, 19, 30)
        with patch('dev_cli.ai._session_runtime.last_checked', return_value=now - timedelta(minutes=10)):
            self.assertIsNone(session_heartbeat_pager.watch(now))
        with patch('dev_cli.ai._session_runtime.last_checked', return_value=now - timedelta(minutes=16)):
            self.assertIn('16 minutes ago', session_heartbeat_pager.watch(now))
            self.assertIsNone(session_heartbeat_pager.watch(now + timedelta(minutes=5)))
        with patch('dev_cli.ai._session_runtime.last_checked', return_value=None):
            self.assertIn('no finished run on record', session_heartbeat_pager.watch(now))
        with patch('dev_cli.ai._session_runtime.last_checked', return_value=now), patch('dev_cli.ai._session_runtime.send') as send, \
                patch('dev_cli.ai.teammate.newest_sessions', return_value={'alfa': {'id': 'lead-session'}}), \
                patch('dev_cli.ai.app.github_command', return_value=['gh']):
            self.assertIsNone(session_heartbeat_pager.watch(now + timedelta(minutes=1)))
            config = {'ai': {'teamTimers': {'lead': 'alfa'}, 'team': {}}}
            with patch('dev_cli.ai._session_runtime.last_checked', return_value=datetime.now(timezone.utc) - timedelta(minutes=20)), \
                    patch.dict('os.environ', {'COPILOT_AGENT_SESSION_ID': ''}):
                send.return_value = Mock(returncode=1)
                self.assertEqual(session_heartbeat_pager.main(config, ['run']), 1)
                send.return_value = Mock(returncode=0)
                self.assertEqual(session_heartbeat_pager.main(config, ['run']), 0)
                self.assertEqual(session_heartbeat_pager.main(config, ['run']), 0)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args.args[1], 'lead-session')


if __name__ == '__main__':
    unittest.main()

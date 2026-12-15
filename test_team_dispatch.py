"""Offline team dispatch tests."""

from contextlib import chdir, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import dev


class TeamTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))
        self.config = self.root / 'team.json'
        self.enterContext(patch.dict(os.environ, DEV_TEAM_FILE=str(self.config),
                                     CODEX_THREAD_ID='', COPILOT_AGENT_SESSION_ID=''))
        self.trust = self.enterContext(patch.object(dev, 'trust_claude_workspace'))
        self.member = dict(name='Example', role='writer', thread_id=str(uuid4()))
        self.config.write_text(json.dumps(dict(members=[self.member])))
        self.script = self.root / 'scripts' / 'team.py'
        self.script.parent.mkdir()
        self.script.write_text("raise SystemExit(73)")

    def invoke(self, *args):
        out = io.StringIO()
        with patch.object(sys, 'argv', ['dev', 'team', *args]), redirect_stdout(out), redirect_stderr(out):
            result = dev.main()
        self.trust.assert_not_called()
        return result, out.getvalue()

    def test_project_scope(self):
        self.config.unlink()
        for action in ('check', 'status'):
            with patch('subprocess.run') as run:
                run.return_value.returncode = 73
                self.assertEqual(self.invoke(action, '--shift', 'test shift')[0], 73)
                run.assert_called_once_with([sys.executable, str(self.script), action, '--shift', 'test shift'])
        with chdir(self.script.parent):
            status, output = self.invoke('check', '--shift', 'test')
            self.assertEqual(status, 1)
            self.assertIn('scripts/team.py', output)

    def test_private_directory(self):
        with patch('subprocess.run') as run:
            self.assertEqual(self.invoke('roster'), (0, 'writer\tExample\n'))
            self.assertEqual(self.invoke('queue', 'missing', '--message', 'hello')[0], 1)
            self.config.write_text(json.dumps(dict(members=[self.member, self.member])))
            status, output = self.invoke('queue', 'writer', '--message', 'hello')
            self.assertEqual(status, 1)
            self.assertNotIn(self.member['thread_id'], output)
            self.config.write_text(json.dumps(dict(members=[self.member, dict(self.member, role='other')])))
            self.assertEqual(self.invoke('queue', 'writer', '--message', 'hello')[0], 1)
            run.assert_not_called()

    def test_private_queue(self):
        binary = self.root / ('codex.exe' if os.name == 'nt' else 'codex')
        binary.touch(mode=0o700)
        with patch('os.get_exec_path', return_value=[str(self.root)]), patch('subprocess.run') as run:
            run.return_value.returncode = 17
            self.assertEqual(self.invoke('queue', 'Writer', '--message', 'test & more'), (17, ''))
            run.assert_called_once_with([str(binary), 'queue', '--thread', self.member['thread_id'],
                                         '--message', 'test & more'], cwd=Path.home())

    def test_existing_commands(self):
        with patch.object(dev, 'load_config', return_value={}), patch.object(dev, 'get_base_path'), \
                patch.object(dev.ai, 'run_chat', return_value=27) as chat:
            for action in ('specs', 'check', 'stats', 'ack', 'presence', 'greet', 'watchdog'):
                self.assertEqual(self.invoke(action)[0], 27)
                self.assertEqual(chat.call_args.args[1], ['team', action])
            with patch.dict(os.environ, COPILOT_AGENT_SESSION_ID='agent'):
                self.assertEqual(self.invoke('check', '--repair')[0], 27)
                self.assertEqual(chat.call_args.args[1], ['team', 'check', '--repair'])
                self.assertEqual(self.invoke('--app', 'codex', 'roster')[0], 0)

    def test_session_selection(self):
        with patch.dict(os.environ, CODEX_THREAD_ID='thread'), patch('subprocess.run') as run:
            self.assertEqual(self.invoke('roster')[0], 0)
            with self.assertRaises(SystemExit):
                self.invoke('check')
            with patch.dict(os.environ, COPILOT_AGENT_SESSION_ID='agent'):
                self.assertEqual(self.invoke('queue', 'writer', '--message', 'test')[0], 1)
                self.assertEqual(self.invoke('--app', 'codex', 'roster')[0], 0)
                with patch.object(dev, 'load_config', return_value={}), patch.object(dev, 'get_base_path'), \
                        patch.object(dev.ai, 'run_chat', return_value=27) as chat:
                    self.assertEqual(self.invoke('--app', 'ghcopilot', 'stats')[0], 27)
                    self.assertEqual(chat.call_args.args[1], ['team', 'stats'])
            run.assert_not_called()

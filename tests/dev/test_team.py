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
from tests import ROOT
from dev_cli.core import dev_config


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

    def test_project_dispatch(self):
        for args in [('ack', 'writer', '--version', 'a b'), ('watchdog', 'status', '--project'),
                     ('watchdog', 'start'), ('watchdog', 'end')]:
            with patch('subprocess.run') as run:
                run.return_value.returncode = 73
                self.assertEqual(self.invoke('--app', 'codex', *args)[0], 73)
                run.assert_called_once_with([sys.executable, str(self.script), *args])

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
                                         '--message', 'test & more'], cwd=Path.home(), timeout=30)

    def test_existing_commands(self):
        with patch.object(dev_config, 'load_config', return_value={}), patch.object(dev_config, 'get_base_path'), \
                patch('dev_cli.ai.cli.run_chat', return_value=27) as chat:
            for action in ('specs', 'check', 'stats', 'ack', 'presence', 'greet', 'watchdog'):
                self.assertEqual(self.invoke(action)[0], 27)
                self.assertEqual(chat.call_args.args[1], ['team', action])
            for line in (['stats', 'cost'], ['teammate', 'list'], ['work-monitor', 'status']):
                self.assertEqual(self.invoke(*line)[0], 27)
                self.assertEqual(chat.call_args.args[1], line)
            with patch.dict(os.environ, COPILOT_AGENT_SESSION_ID='agent'):
                self.assertEqual(self.invoke('check', '--repair')[0], 27)
                self.assertEqual(chat.call_args.args[1], ['team', 'check', '--repair'])
                self.assertEqual(self.invoke('--app', 'codex', 'roster')[0], 0)

    def test_session_selection(self):
        with patch.dict(os.environ, CODEX_THREAD_ID='thread'), patch('subprocess.run') as run:
            self.assertEqual(self.invoke('roster')[0], 0)
            with self.assertRaises(SystemExit):
                self.invoke('unknown')
            with patch.dict(os.environ, COPILOT_AGENT_SESSION_ID='agent'):
                self.assertEqual(self.invoke('queue', 'writer', '--message', 'test')[0], 1)
                self.assertEqual(self.invoke('--app', 'codex', 'roster')[0], 0)
                with patch.object(dev_config, 'load_config', return_value={}), patch.object(dev_config, 'get_base_path'), \
                        patch('dev_cli.ai.cli.run_chat', return_value=27) as chat:
                    self.assertEqual(self.invoke('--app', 'ghcopilot', 'stats')[0], 27)
                    self.assertEqual(chat.call_args.args[1], ['team', 'stats'])
            run.assert_not_called()


# Stand in for the app process only. Exercise the real CLI, pipes and argument handling.
APP = r"""
import json, os, sys, time
from pathlib import Path
if sys.argv[1] == 'queue':
    with Path('queued').open('a') as file:
        print(json.dumps(sys.argv[2:]), file=file)
    sys.exit(int(os.getenv('QUEUE_RESULT', '0')))
assert sys.argv[1:] == ['app-server', 'proxy']
members = json.loads(Path('team.json').read_text())['members']
import base64, hashlib
src, dst = sys.stdin.buffer, sys.stdout.buffer
assert src.readline().startswith(b'GET / ')
headers = dict(line.strip().split(b': ', 1) for line in iter(src.readline, b'\r\n'))
key = headers[b'Sec-WebSocket-Key']
response = base64.b64encode(hashlib.sha1(key+b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest())
dst.write(b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
          b'Sec-WebSocket-Accept: '+response+b'\r\n\r\n')
dst.flush()
while True:
    op, size = src.read(2)
    assert size & 128
    size &= 127
    if size == 126:
        size = int.from_bytes(src.read(2), 'big')
    mask = src.read(4)
    payload = bytes(v ^ mask[i%4] for i,v in enumerate(src.read(size)))
    if op == 138:
        assert payload == b'ok'
        continue
    assert op == 129
    row = json.loads(payload)
    method = row['method']
    if method == 'initialized':
        continue
    params = row['params']
    if method == 'initialize':
        result = {}
    elif method == 'thread/read':
        assert params['includeTurns'] is False
        key = params['threadId']
        state = next(m['state'] for m in members if m['thread_id'] == key)
        result = {'thread': {'id': os.getenv('BAD_ID', key), 'status': {'type': state}}}
    else:
        assert method == 'thread/turns/list' and params['itemsView'] == 'notLoaded'
        end = int(os.environ['FIXED_TIME']) - (15 if 'cursor' in params else 5)
        result = {'data': [{'startedAt': end - 20, 'completedAt': end}]}
        if 'cursor' not in params or os.getenv('STUCK'):
            result['nextCursor'] = 'next'
    payload = json.dumps({'id': row['id'], 'result': result}).encode()
    rest = payload[2:]
    length = bytes([len(rest)]) if len(rest)<126 else b'\x7e'+len(rest).to_bytes(2,'big')
    dst.write(b'\x01\x02'+payload[:2]+b'\x89\x02ok\x80'+length+rest)
    dst.flush()
"""


class TeamWorkflow(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.members = [dict(name=role.title(), role=role, state=state, thread_id=str(uuid4()))
                        for role, state in [('writer', 'idle'), ('editor', 'idle'), ('artist', 'active'),
                                            ('reader', 'idle')]]
        import time
        self.timestamp = str(int(time.time()))
        self.config = self.home / 'team.json'
        self.save()
        self.env = {k: v for k, v in os.environ.items() if k.upper() in ('SYSTEMROOT', 'WINDIR', 'PATH')}
        self.env.update(FIXED_TIME=self.timestamp, HOME=str(self.home), USERPROFILE=str(self.home), DEV_TEAM_FILE=str(self.config),
                        CODEX_THREAD_ID=self.members[0]['thread_id'])
        (self.home / 'app.py').write_text(APP)

    def save(self):
        greeting = dict(message='A & B', **{'except': ['reader']})
        self.config.write_text(json.dumps(dict(members=self.members, teamGreeting=greeting)))

    def cli(self, *args, code=0):
        import subprocess
        entry = ("import sys;sys.path.insert(0,sys.argv.pop(1));import dev;from dev_cli.dev import team as team_dispatch;"
                 "team_dispatch._command=lambda:[sys.executable,'app.py'];sys.exit(dev.main())")
        result = subprocess.run([sys.executable, '-B', '-c', entry, str(ROOT), 'team', *args],
                                env=self.env, cwd=self.home, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, code, result.stderr)
        for row in self.members:
            self.assertNotIn(row['thread_id'], result.stdout)
        return result.stdout

    def test_specs_and_presence(self):
        self.assertEqual(json.loads(self.cli('specs', '--json'))[0], {'name': 'Writer', 'role': 'writer'})
        self.assertEqual(self.cli('watchdog', 'status'), self.cli('check'))
        self.assertEqual(self.cli('presence', 'writer', '--via', 'artist'), 'writer  idle\nartist  active\n')
        self.cli('ack', 'writer', code=1)
        self.cli('watchdog', 'install', code=1)

    def test_page_merge_and_incomplete_stats(self):
        self.assertEqual(self.cli('stats', '--since', '1h').count('busy 30s  idle 3570s'), 4)
        self.env['STUCK'] = 'yes'
        self.assertEqual(self.cli('stats', code=1).count('unknown'), 4)

    def test_greet_and_queue(self):
        queued = self.home / 'queued'
        self.assertIn('would queue', self.cli('greet', '--dry-run'))
        self.assertFalse(queued.exists())
        self.cli('greet')
        self.assertEqual(json.loads(queued.read_text()), ['--thread', self.members[1]['thread_id'],
                                                          '--message', 'A & B'])
        self.cli('queue', 'artist', '--message', 'later')
        self.env['QUEUE_RESULT'] = '9'
        self.assertIn('unconfirmed', self.cli('greet', code=1))
        self.assertEqual(len(queued.read_text().splitlines()), 3)

    def test_unknown_is_never_idle(self):
        self.members[1]['state'] = 'notLoaded'
        self.save()
        self.assertIn('notLoaded', self.cli('greet', code=1))
        self.env['BAD_ID'] = str(uuid4())
        self.assertIn('unknown', self.cli('greet', code=1))
        self.assertFalse((self.home / 'queued').exists())

    def test_file_input_is_exact_and_respects_exclusions(self):
        path = self.home / 'message with spaces.txt'
        message = 'First & second\r\n"quoted" $HOME \u2605\n'
        path.write_bytes(message.encode('utf-8-sig'))
        queued = self.home / 'queued'
        self.assertIn('would queue', self.cli('greet', '--dry-run', '--msg-path', path.name))
        self.assertFalse(queued.exists())
        self.cli('greet', '--msg-path', path.name)
        self.cli('queue', 'artist', '--msg-path', str(path))
        self.assertEqual([json.loads(line) for line in queued.read_text().splitlines()],
                         [['--thread', self.members[index]['thread_id'], '--message', message] for index in (1, 2)])

    def test_bad_file_never_falls_back(self):
        path = self.home / 'message.txt'
        self.cli('greet', '--msg-path', path.name, code=1)
        for bad in (b' ', b'\xff', b'no\0', b'a'*65537):
            path.write_bytes(bad)
            self.cli('greet', '--msg-path', path.name, code=1)
        self.cli('queue', 'editor', '--message', 'inline', '--msg-path', path.name, code=2)
        self.assertFalse((self.home / 'queued').exists())

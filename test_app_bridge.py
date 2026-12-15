"""Network-free tests for messaging GitHub Copilot app sessions by name."""

from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import app_bridge

SESSIONS = [
    {'type': 'chat', 'id': 'chat-1', 'title': 'Anna'},
    {'type': 'session', 'id': 'session-1', 'name': 'Mike'},
    {'type': 'session', 'id': 'session-2', 'name': 'Twin'},
    {'type': 'session', 'id': 'session-3', 'name': 'twin'},
]


class TestAppBridge(unittest.TestCase):
    def setUp(self):
        self.dev = SimpleNamespace(emit_ok=Mock())
        self.enterContext(patch.object(app_bridge.shutil, 'which', return_value='github'))
        self.run = self.enterContext(patch.object(app_bridge.subprocess, 'run'))
        self.run.side_effect = self.fake_run

    @staticmethod
    def fake_run(command, **_):
        if command[1:] == ['session', 'list', '--json']:
            return subprocess.CompletedProcess(command, 0, json.dumps(SESSIONS), '')
        return subprocess.CompletedProcess(command, 0, '', '')

    def last_command(self):
        return self.run.call_args.args[0]

    def test_send_resolves_chat_titles_and_session_names_case_insensitively(self):
        for target, session in (('anna', 'chat-1'), ('MIKE', 'session-1'), ('session-2', 'session-2')):
            with self.subTest(target=target):
                self.assertEqual(app_bridge.main(['send', target, 'hello', 'there'], self.dev), 0)
                self.assertEqual(self.last_command(), ['github', 'session', 'send', session, 'hello there'])
        self.assertIn('Sent to', self.dev.emit_ok.call_args.args[0])

    def test_titled_labels_match_their_name_after_an_exact_match(self):
        rows = [{'id': 'p-mike', 'name': 'Researcher - Mike'}, {'id': 'p-alpha', 'name': 'Infra Engineer - Alpha'},
                {'id': 'c-alpha', 'title': 'Alpha'}]
        with patch.object(app_bridge, 'list_sessions', return_value=rows):
            for target, session in (('mike', 'p-mike'), ('researcher - mike', 'p-mike'), ('ALPHA', 'c-alpha')):
                with self.subTest(target=target):
                    self.assertEqual(app_bridge.resolve('github', target), session)
        twins = [{'id': 'a', 'name': 'Researcher - Mike'}, {'id': 'b', 'title': 'Reviewer - Mike'}]
        with patch.object(app_bridge, 'list_sessions', return_value=twins):
            with self.assertRaisesRegex(ValueError, 'Several app sessions are named'):
                app_bridge.resolve('github', 'mike')

    def test_team_members_resolve_to_the_session_running_their_agent_never_by_name(self):
        rows = [{'id': 'c-alpha', 'title': 'Alpha'}, {'id': 'p-alpha', 'name': 'Infrastructure - Alpha'},
                {'id': 'p-mike', 'name': 'Renamed'}, {'id': 'p-zed', 'name': 'Zed'}]
        members = {'alpha': 'alpha', 'mike': 'mike', 'zed': 'zed'}
        stored = {'p-alpha': {'agent': 'alpha'}, 'p-mike': {'agent': 'mike'}}
        with patch.object(app_bridge, 'list_sessions', return_value=rows), \
                patch.object(app_bridge, 'settings', return_value=stored):
            for target, session in (('Alpha', 'p-alpha'), ('mike', 'p-mike'), ('p-zed', 'p-zed')):
                with self.subTest(target=target):
                    self.assertEqual(app_bridge.resolve('github', target, members), session)
            with self.assertRaisesRegex(ValueError, "No app session runs agent 'zed'. Use a session ID"):
                app_bridge.resolve('github', 'zed', members)
            # Without the roster, a name still finds a chat.
            self.assertEqual(app_bridge.resolve('github', 'alpha'), 'c-alpha')
        with patch.object(app_bridge, 'list_sessions', return_value=rows), \
                patch.object(app_bridge, 'settings', return_value={**stored, 'c-alpha': {'agent': 'alpha'}}):
            with self.assertRaisesRegex(ValueError, "Several app sessions run agent 'alpha': c-alpha, p-alpha"):
                app_bridge.resolve('github', 'alpha', members)

    def test_send_and_log_pass_their_options_through(self):
        app_bridge.main(['send', 'Anna', '--mode', 'plan', 'hi'], self.dev)
        self.assertEqual(self.last_command(), ['github', 'session', 'send', '--mode', 'plan', 'chat-1', 'hi'])
        app_bridge.main(['log', 'Mike', '--last', '5'], self.dev)
        self.assertEqual(self.last_command(), ['github', 'session', 'log', '--last', '5', 'session-1'])
        app_bridge.main(['log', 'Mike'], self.dev)
        self.assertEqual(self.last_command(), ['github', 'session', 'log', 'session-1'])

    def test_send_and_log_relay_the_app_output(self):
        def chatty(command, **_):
            if command[1] == 'session' and command[2] in ('send', 'log'):
                return subprocess.CompletedProcess(command, 1, f'{command[2]} out\n', f'{command[2]} err\n')
            return self.fake_run(command)
        self.run.side_effect = chatty
        for action in (['send', 'Anna', 'hi'], ['log', 'Anna']):
            with self.subTest(action=action[0]), redirect_stdout(io.StringIO()) as out, \
                    redirect_stderr(io.StringIO()) as err:
                self.assertEqual(app_bridge.main(action, self.dev), 1)
                self.assertEqual((out.getvalue(), err.getvalue()), (f'{action[0]} out\n', f'{action[0]} err\n'))

    def test_unknown_and_ambiguous_names_fail_without_sending(self):
        for target, message in (('nobody', 'No app session is named'), ('TWIN', 'Several app sessions are named')):
            with self.subTest(target=target):
                self.run.reset_mock()
                with self.assertRaisesRegex(ValueError, message):
                    app_bridge.main(['send', target, 'hi'], self.dev)
                self.assertEqual(self.run.call_count, 1)

    def test_failed_listing_and_missing_app_are_errors(self):
        self.run.side_effect = lambda command, **_: subprocess.CompletedProcess(command, 1, '', 'app not running')
        with self.assertRaisesRegex(ValueError, 'app not running'):
            app_bridge.main(['send', 'Anna', 'hi'], self.dev)
        with patch.object(app_bridge.shutil, 'which', return_value=None), \
                patch.dict(app_bridge.os.environ, {'LOCALAPPDATA': self.enterContext(tempfile.TemporaryDirectory())}):
            with self.assertRaisesRegex(ValueError, 'was not found'):
                app_bridge.main(['list'], self.dev)

    def test_send_returns_the_app_status(self):
        def failing_send(command, **_):
            if command[1:3] == ['session', 'send']:
                return subprocess.CompletedProcess(command, 1, '', '')
            return self.fake_run(command)
        self.run.side_effect = failing_send
        self.assertEqual(app_bridge.main(['send', 'Anna', 'hi'], self.dev), 1)
        self.dev.emit_ok.assert_not_called()

    def test_settings_read_a_copy_of_the_app_database(self):
        database = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'data.db'
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.executescript(
                'CREATE TABLE sessions (id, agent, model, reasoning_effort, context_tier, mode, auto_approve,'
                ' remote_control_enabled, interruption_reason, execution_location, is_running);'
                'CREATE TABLE session_automations (session_id, interval, every_minutes, schedule_hour,'
                ' schedule_minute, schedule_day, cron_expression, paused_at, updated_at);'
                "INSERT INTO sessions VALUES ('s1', 'mike', 'm', 'high', 'default', 'interactive', 1, 1, NULL, NULL, 0),"
                " ('s2', 'x', 'm', 'low', 'default', 'autopilot', 0, 0, NULL, NULL, 1);"
                "INSERT INTO session_automations VALUES ('s1', 'minutes', 5, 9, 0, 1, NULL, NULL, '1'),"
                " ('s1', 'weekly', NULL, 9, 30, 1, NULL, 'now', '2');")
        self.assertEqual(app_bridge.settings(['s1', 'gone'], database), {'s1': {
            'agent': 'mike', 'model': 'm', 'reasoning_effort': 'high', 'context_tier': 'default', 'mode': 'interactive',
            'auto_approve': 1,
            'remote_control_enabled': 1, 'interruption_reason': None, 'execution_location': None,
            'schedules': ['every 5m', 'weekly mon 09:30 paused']}})
        self.assertEqual(app_bridge.settings(['s1'], database.with_name('missing.db')), {})
        database.with_name('torn.db').write_bytes(b'not a database')
        with self.assertRaisesRegex(ValueError, 'Could not read app settings'):
            app_bridge.settings(['s1'], database.with_name('torn.db'))

    def test_routes_naming_finds_automation_and_enabled_workflow_prompts(self):
        database = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'data.db'
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.executescript(
                'CREATE TABLE session_automations (session_id, prompt);'
                'CREATE TABLE workflows (name, prompt, enabled);'
                "INSERT INTO session_automations VALUES ('lima', 'message Cloud at chat-old'), ('victor', 'tick');"
                "INSERT INTO workflows VALUES ('nightly', 'ping chat-old', 1), ('retired', 'ping chat-old', 0);")
        self.assertEqual(app_bridge.routes_naming('chat-old', database), ['automation of lima', 'workflow nightly'])
        self.assertEqual(app_bridge.routes_naming('chat-new', database), [])


if __name__ == '__main__':
    unittest.main()

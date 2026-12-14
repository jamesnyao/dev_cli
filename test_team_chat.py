"""Tests for the local team chat: storage, mention delivery, the page server, and the CLI."""

import errno
from io import StringIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import urllib.error
import urllib.request

import team_chat


ROOT = Path(__file__).resolve().parent
HOOKS = ROOT / 'copilot-plugin' / 'hooks'


class ChatTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.temp / 'chat'

    def write_team(self):
        team = self.temp / 'team'
        (team / 'intros').mkdir(parents=True)
        (team / 'roster.json').write_text(json.dumps({'team': 'Tea Club', 'members': [
            {'id': 'Host', 'name': 'Hotel', 'title': 'Director', 'tagline': '', 'intro': 'intros/host.md'},
            {'id': 'kilo', 'name': 'Kilo', 'title': 'Engineer', 'tagline': 'Roster line', 'intro': 'intros/kilo.md'},
            {'id': 'mo', 'name': 'Mo', 'title': 'Researcher', 'intro': 'intros/missing.md'}]}), encoding='utf-8')
        (team / 'intros' / 'host.md').write_text('---\r\ntagline: Front matter line\r\n---\r\n\r\nHello there.\r\n',
                                                 encoding='utf-8')
        (team / 'intros' / 'kilo.md').write_text('# Kilo\n\nJust text.\n', encoding='utf-8')
        return team

    def deliver(self, member):
        output = StringIO()
        team_chat.deliver(self.root, member, output)
        return json.loads(output.getvalue())['additionalContext'] if output.getvalue() else None


class TestStorageAndDelivery(ChatTestCase):
    def test_messages_are_appended_with_offsets_and_partial_lines_are_ignored(self):
        first = team_chat.post(self.root, 'User', '  hello \u2615  ')
        second = team_chat.post(self.root, 'alpha', 'hi @user')
        with (self.root / team_chat.MESSAGES).open('ab') as stream:
            stream.write(b'{"time": "2026')
        found, end = team_chat.messages(self.root)
        self.assertEqual([(m['id'], m['from'], m['text']) for m in found],
                         [(0, 'user', 'hello \u2615'), (second['id'], 'alpha', 'hi @user')])
        self.assertEqual(first['id'], 0)
        self.assertEqual(team_chat.messages(self.root, end), ([], end))

    def test_invalid_messages_are_rejected(self):
        for sender, text in (('alpha', '   '), ('alpha', 'x' * (team_chat.MAX_TEXT + 1)), ('a b', 'hi'), ('', 'hi')):
            with self.subTest(sender=sender, text=text[:5]), self.assertRaises(ValueError):
                team_chat.post(self.root, sender, text)
        self.assertEqual(team_chat.messages(self.root), ([], 0))

    def test_concurrent_writers_never_lose_or_interleave_messages(self):
        script = ('import sys, team_chat\nfrom pathlib import Path\n'
                  'for n in range(25): team_chat.post(Path(sys.argv[1]), "w" + sys.argv[2], f"message {n}")\n')
        writers = [subprocess.Popen([sys.executable, '-c', script, str(self.root), str(index)], cwd=ROOT)
                   for index in range(4)]
        self.assertEqual([writer.wait(timeout=60) for writer in writers], [0] * 4)
        found = team_chat.messages(self.root)[0]
        self.assertEqual(len(found), 100)
        for index in range(4):
            self.assertEqual([m['text'] for m in found if m['from'] == f'w{index}'],
                             [f'message {n}' for n in range(25)])

    def test_mentions_and_team_reach_the_member_once_but_not_their_own_messages(self):
        team_chat.post(self.root, 'user', 'Morning @Alpha! Coffee?')
        team_chat.post(self.root, 'user', 'Hi @alexander and email@alpha.dev')
        team_chat.post(self.root, 'alpha', 'Hello @team, I made scones')
        team_chat.post(self.root, 'oscar', 'Welcome back @team')
        context = self.deliver('alpha')
        self.assertIn('not human approval', context)
        self.assertIn('user: Morning @Alpha! Coffee?', context)
        self.assertIn('oscar: Welcome back @team', context)
        self.assertNotIn('alexander', context)
        self.assertNotIn('scones', context)
        self.assertIsNone(self.deliver('alpha'))
        team_chat.post(self.root, 'juliet', '@alpha review please')
        self.assertIn('juliet: @alpha review please', self.deliver('alpha'))
        self.assertIn('scones', self.deliver('oscar'))

    def test_delivery_is_capped_and_points_at_the_rest(self):
        for n in range(team_chat.DELIVERY_LIMIT + 5):
            team_chat.post(self.root, 'user', f'@alpha note {n}')
        context = self.deliver('alpha')
        self.assertIn('(5 older mentions omitted; run `ai chat read`.)', context)
        self.assertNotIn('note 4\n', context + '\n')
        self.assertIn(f'note {team_chat.DELIVERY_LIMIT + 4}', context)

    def test_cursor_advances_only_after_the_context_is_written(self):
        team_chat.post(self.root, 'user', '@alpha are you there?')
        broken = Mock(write=Mock(side_effect=OSError('closed')))
        with patch.dict(os.environ, {'DEV_AI_AGENT': 'alpha'}):
            self.assertEqual(team_chat.hook('prompt', self.root, broken), 0)
        self.assertFalse((self.root / 'cursors' / 'alpha.json').exists())
        self.assertIn('are you there?', self.deliver('alpha'))

    def test_prompt_hook_is_silent_and_succeeds_on_any_error(self):
        team_chat.post(self.root, 'user', '@alpha hello')
        (self.root / 'cursors').mkdir()
        (self.root / 'cursors' / 'alpha.json').write_text('not json', encoding='utf-8')
        for environment in ({'DEV_AI_AGENT': 'alpha'}, {'DEV_AI_AGENT': ''}, {'DEV_AI_AGENT': '../etc'}):
            output = StringIO()
            with self.subTest(environment=environment), patch.dict(os.environ, environment):
                self.assertEqual(team_chat.hook('prompt', self.root, output), 0)
                self.assertEqual(output.getvalue(), '')
        self.assertEqual([path.name for path in (self.root / 'cursors').iterdir()], ['alpha.json'])

    def test_a_torn_or_foreign_line_does_not_block_later_messages(self):
        team_chat.post(self.root, 'user', '@alpha before')
        with (self.root / team_chat.MESSAGES).open('ab') as stream:
            stream.write(b'{"time": "2026\n[1, 2]\n{"from": "x"}\n')
        team_chat.post(self.root, 'user', '@alpha after')
        self.assertEqual([m['text'] for m in team_chat.messages(self.root)[0]], ['@alpha before', '@alpha after'])
        context = self.deliver('alpha')
        self.assertIn('before', context)
        self.assertIn('after', context)
        self.assertIsNone(self.deliver('alpha'))


class TestPluginHooks(ChatTestCase):
    def run_hook(self, event, agent='alpha'):
        command = json.loads((HOOKS / 'hooks.json').read_text(encoding='utf-8'))['hooks'][event][0]
        shell = (['powershell', '-NoProfile', '-Command', command['powershell']] if os.name == 'nt'
                 else ['bash', '-c', command['bash']])
        environment = {**os.environ, 'HOME': str(self.temp), 'USERPROFILE': str(self.temp),
                       'COPILOT_HOOK_DIR': str(HOOKS), 'DEV_AI_PYTHON': sys.executable}
        environment.pop('DEV_AI_AGENT', None)
        if agent:
            environment['DEV_AI_AGENT'] = agent
        return subprocess.run(shell, env=environment, capture_output=True, text=True, timeout=60, check=False)

    def test_prompt_hook_delivers_through_the_real_command(self):
        state = self.temp / '.dev_temp' / 'dev_cli' / 'chat'
        team_chat.post(state, 'user', '@alpha welcome \u2728')
        result = self.run_hook('userPromptSubmitted')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('user: @alpha welcome \u2728', json.loads(result.stdout)['additionalContext'])
        self.assertEqual(self.run_hook('userPromptSubmitted').stdout.strip(), '')

    def test_plugin_hooks_do_nothing_outside_an_ai_member_session(self):
        result = self.run_hook('userPromptSubmitted', agent=None)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, ''))
        self.assertFalse((self.temp / '.dev_temp').exists())


class TestTeamAndServer(ChatTestCase):
    def test_roster_reads_titles_taglines_and_intros(self):
        team = team_chat.load_team({'team': str(self.write_team())})
        self.assertEqual(team['team'], 'Tea Club')
        self.assertEqual([(m['id'], m['title'], m['tagline'], m['intro']) for m in team['members']], [
            ('host', 'Director', 'Front matter line', 'Hello there.'),
            ('kilo', 'Engineer', 'Roster line', 'Just text.'),
            ('mo', 'Researcher', '', '')])

    def test_agent_identities_win_over_the_roster_name_and_title(self):
        team = team_chat.load_team({'team': str(self.write_team())}, {'kilo': {'name': 'Kilo', 'title': 'Infra'}})
        self.assertEqual([(m['id'], m['name'], m['title']) for m in team['members']][:2], [
            ('host', team['members'][0]['name'], 'Director'), ('kilo', 'Kilo', 'Infra')])

    def test_options_are_validated(self):
        for options in ([], {'room': 'x'}, {'team': 3}, {'port': 0}, {'port': 'x'}, {'port': True}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                team_chat.validate(options)
        self.assertEqual(team_chat.validate({'team': 'x', 'port': 9000}), {'team': 'x', 'port': 9000})
        with self.assertRaises(ValueError):
            team_chat.validate({'relay': 'not a member!'})

    def serve(self, folder=None, on_post=None):
        team = team_chat.load_team({'team': str(folder or self.write_team())})
        httpd = team_chat.server(self.root, team, 0, on_post)
        self.addCleanup(httpd.server_close)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.shutdown)
        return f'http://127.0.0.1:{httpd.server_port}'

    @staticmethod
    def request(url, data=None, headers=None):
        request = urllib.request.Request(url, data=data, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def test_avatars_serve_only_images_resolved_inside_the_team_folder(self):
        folder = self.write_team()
        (folder / 'avatars').mkdir()
        (folder / 'avatars' / 'kilo.png').write_bytes(b'\x89PNG kilo')
        (folder / 'avatars' / 'host.webp').write_bytes(b'RIFF host')
        (folder / 'avatars' / 'vector.svg').write_text('<svg/>', encoding='utf-8')
        (self.temp / 'secret.png').write_bytes(b'secret')
        roster = json.loads((folder / 'roster.json').read_text(encoding='utf-8'))
        roster['members'][0]['avatar'] = 'avatars/host.webp'
        roster['members'][1]['avatar'] = 'avatars/kilo.png'
        roster['members'][2]['avatar'] = '../secret.png'
        roster['members'] += [{'id': 'abs', 'name': 'Abs', 'avatar': str(folder / 'avatars' / 'kilo.png')},
                              {'id': 'svg', 'name': 'Svg', 'avatar': 'avatars/vector.svg'},
                              {'id': 'gone', 'name': 'Gone', 'avatar': 'avatars/gone.png'}]
        (folder / 'roster.json').write_text(json.dumps(roster), encoding='utf-8')
        base = self.serve(folder)
        team = json.loads(self.request(base + '/api/team')[1])
        self.assertEqual({m['id']: m['avatar'] for m in team['members']}, {
            'host': True, 'kilo': True, 'mo': False, 'abs': True, 'svg': False, 'gone': False})
        self.assertNotIn(str(folder), json.dumps(team))
        for path, expected in (('kilo', (200, b'\x89PNG kilo')), ('host', (200, b'RIFF host')),
                               ('mo', (404, None)), ('svg', (404, None)), ('gone', (404, None)),
                               ('..%2Fsecret.png', (404, None)), ('../secret.png', (404, None))):
            with self.subTest(path=path):
                status, body = self.request(f'{base}/avatar/{path}')
                self.assertEqual(status, expected[0])
                if expected[1]:
                    self.assertEqual(body, expected[1])
        with urllib.request.urlopen(base + '/avatar/kilo', timeout=10) as response:
            self.assertEqual(response.headers['Content-Type'], 'image/png')
        self.assertEqual(self.request(base + '/avatar/kilo', headers={'Host': 'evil.example'})[0], 403)

    def test_page_team_and_messages_round_trip_as_the_host(self):
        base = self.serve()
        status, page = self.request(base + '/')
        self.assertEqual(status, 200)
        self.assertIn(b'Our little team chat', page)
        team = json.loads(self.request(base + '/api/team')[1])
        self.assertEqual(team['host'], 'host')
        self.assertEqual([m['id'] for m in team['members']], ['host', 'kilo', 'mo'])
        status, body = self.request(base + '/api/messages', json.dumps({'text': 'hi @kilo'}).encode(),
                                    {'Content-Type': 'application/json', 'Origin': base})
        self.assertEqual((status, json.loads(body)['from']), (201, 'host'))
        listed = json.loads(self.request(base + '/api/messages?after=0')[1])
        self.assertEqual([m['text'] for m in listed['messages']], ['hi @kilo'])
        self.assertEqual(json.loads(self.request(base + f"/api/messages?after={listed['next']}")[1])['messages'], [])

    def test_a_page_post_wakes_in_the_background_and_a_second_host_cannot_bind(self):
        woken, done = [], threading.Event()
        base = self.serve(on_post=lambda message: (woken.append(message['text']), done.set()))
        status, _ = self.request(base + '/api/messages', json.dumps({'text': 'hi @kilo'}).encode(),
                                 {'Content-Type': 'application/json', 'Origin': base})
        self.assertTrue(done.wait(10))
        self.assertEqual((status, woken), (201, ['hi @kilo']))
        team = team_chat.load_team({'team': str(self.temp / 'team')})
        with self.assertRaises(OSError):
            team_chat.server(self.root, team, int(base.rsplit(':', 1)[1])).server_close()

    def test_other_sites_and_rebound_hosts_cannot_use_the_api(self):
        base = self.serve()
        body = json.dumps({'text': 'sneaky'}).encode()
        for headers in ({'Content-Type': 'text/plain'},
                        {'Content-Type': 'application/json', 'Origin': 'https://example.com'},
                        {'Content-Type': 'application/json', 'Host': 'evil.example:80'}):
            with self.subTest(headers=headers):
                self.assertEqual(self.request(base + '/api/messages', body, headers)[0], 403)
        self.assertEqual(self.request(base + '/api/team', headers={'Host': 'evil.example'})[0], 403)
        self.assertEqual(self.request(base + '/api/messages', json.dumps({'text': ' '}).encode(),
                                      {'Content-Type': 'application/json'})[0], 400)
        self.assertEqual(team_chat.messages(self.root), ([], 0))


class TestWake(ChatTestCase):
    def test_mentions_wake_members_and_team_or_no_mention_wakes_the_relay(self):
        known = {'host', 'kilo', 'mo'}
        for text, relay, expected in (('hi @kilo', 'mo', ['kilo']), ('hello all', 'mo', ['mo']),
                                      ('@team lunch', 'mo', ['mo']), ('@KILO and @team', 'mo', ['kilo', 'mo']),
                                      ('@mo hi', 'mo', ['mo']), ('@host @nobody', 'mo', ['mo']),
                                      ('hello all', None, []), ('hello all', 'host', [])):
            with self.subTest(text=text, relay=relay):
                self.assertEqual(team_chat.recipients(text, 'host', relay, known), expected)

    def test_each_wake_is_logged_and_a_failure_never_raises(self):
        def send(member, text):
            if member == 'mo':
                raise OSError('app is closed')
            return True, f'{member}-session'
        team_chat.wake(self.root, {'id': 12, 'text': 'hi'}, ['kilo', 'mo'], send)
        log = [json.loads(line) for line in (self.root / team_chat.WAKES).read_text(encoding='utf-8').splitlines()]
        self.assertEqual([(entry['post'], entry['member'], entry['ok'], entry['detail']) for entry in log],
                         [(12, 'kilo', True, 'kilo-session'), (12, 'mo', False, 'app is closed')])


class TestCommand(ChatTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(team_chat, 'state_dir', return_value=self.root))
        self.dev = SimpleNamespace(emit_ok=Mock())
        self.options = {'team': str(self.write_team())}

    def test_send_uses_as_then_the_session_agent_then_the_host(self):
        with patch.dict(os.environ, {'DEV_AI_AGENT': 'kilo'}):
            team_chat.main(self.options, ['send', 'hello', '@team', '--as', 'Mo'], self.dev)
            team_chat.main(self.options, ['send', 'from', 'kilo'], self.dev)
        with patch.dict(os.environ, {'DEV_AI_AGENT': ''}):
            team_chat.main(self.options, ['send', 'from host'], self.dev)
        self.assertEqual([(m['from'], m['text']) for m in team_chat.messages(self.root)[0]],
                         [('mo', 'hello @team'), ('kilo', 'from kilo'), ('host', 'from host')])
        self.assertEqual(self.dev.emit_ok.call_args_list[0].args[0], 'Posted as Mo.')

    def test_ai_chat_send_never_wakes_anyone_even_as_the_host(self):
        send = Mock(return_value=(True, ''))
        with patch.dict(os.environ, {'DEV_AI_AGENT': ''}):
            team_chat.main({**self.options, 'relay': 'mo'}, ['send', '@kilo', 'hi'], self.dev, send)
        self.assertFalse((self.root / team_chat.WAKES).exists())
        send.assert_not_called()

    def test_serve_wakes_the_relay_through_the_given_function_with_reply_instructions(self):
        wake_member = Mock(return_value=(True, 'session-1'))
        with patch.object(team_chat, 'server') as server:
            server.return_value.serve_forever.side_effect = KeyboardInterrupt
            team_chat.main({**self.options, 'relay': 'mo'}, ['serve', '--port', '9'], self.dev, wake_member)
        on_post = server.call_args.args[3]
        on_post({'id': 5, 'text': 'hello all'})
        member, text = wake_member.call_args.args
        self.assertEqual(member, 'mo')
        self.assertTrue(text.startswith('Hotel posted in the team chat (message 5): hello all'))
        self.assertIn('ai chat send --as mo', text)

    @unittest.skipUnless(os.name == 'nt', 'the logon start is Windows-only')
    def test_install_bakes_devconfig_and_dev_into_the_logon_start_and_refuses_without_them(self):
        autostart = self.enterContext(patch.object(team_chat, '_set_autostart'))
        self.dev.__file__ = str(ROOT / 'dev.py')
        with patch.dict(os.environ, {'DEVCONFIG': 'box', 'DEV': ''}), \
                self.assertRaisesRegex(ValueError, 'needs DEV set'):
            team_chat.main(self.options, ['serve', '--install'], self.dev)
        autostart.assert_not_called()
        with patch.dict(os.environ, {'DEVCONFIG': 'box', 'DEV': str(self.temp)}):
            self.assertEqual(team_chat.main(self.options, ['serve', '--install'], self.dev), 0)
        script = self.root / 'serve.pyw'
        self.assertIn(repr({'DEVCONFIG': 'box', 'DEV': str(self.temp)}), script.read_text(encoding='utf-8'))
        self.assertTrue(autostart.call_args.args[0].endswith(str(script)))
        team_chat.main(self.options, ['serve', '--uninstall'], self.dev)
        autostart.assert_called_with(None)
        self.assertFalse(script.exists())

    def test_the_launcher_starts_the_tool_with_its_environment_and_logs_its_output(self):
        tool = self.temp / 'tool' / 'tool.py'
        tool.parent.mkdir()
        (tool.parent / 'sibling.py').write_text('', encoding='utf-8')
        tool.write_text('import json, os, sys\nimport sibling\n'
                        'print(json.dumps([sys.argv[1:], os.environ.get("DEVCONFIG"), os.environ.get("DEV")]))\n',
                        encoding='utf-8')
        script, log = self.temp / 'serve.pyw', self.temp / 'host.log'
        script.write_text(team_chat.launcher(sys.executable, tool, {'DEVCONFIG': 'box', 'DEV': 'D:\\work'}, log),
                          encoding='utf-8')
        bare = {key: value for key, value in os.environ.items() if key.upper() in ('SYSTEMROOT', 'PATH')}
        subprocess.run([sys.executable, str(script), '--port', '9'], env=bare, check=True, timeout=30)
        for _ in range(100):
            if log.is_file() and log.read_text(encoding='utf-8').strip():
                break
            time.sleep(0.1)
        self.assertEqual(json.loads(log.read_text(encoding='utf-8')),
                         [['ai', '--', 'chat', 'serve', '--port', '9'], 'box', 'D:\\work'])

    def test_serve_exits_quietly_when_another_host_holds_the_port(self):
        self.dev.emit_info = Mock()
        busy = OSError(errno.EADDRINUSE, 'in use')
        with patch.object(team_chat, 'server', side_effect=busy):
            self.assertEqual(team_chat.main(self.options, ['serve', '--port', '9'], self.dev), 0)
        self.assertIn('already held', self.dev.emit_info.call_args.args[0])

    def test_read_prints_names_and_filters_by_time(self):
        team_chat.post(self.root, 'kilo', 'old news')
        log = self.root / team_chat.MESSAGES
        log.write_text(re.sub(r'"time": "[^"]+"', '"time": "2020-01-01T00:00:00Z"', log.read_text(encoding='utf-8')),
                       encoding='utf-8')
        team_chat.post(self.root, 'host', 'fresh news')
        for arguments, expected in ((['read'], ['old news', 'fresh news']), (['read', '--since', '1h'], ['fresh news']),
                                    (['read', '--since', '2019-12-31'], ['old news', 'fresh news'])):
            output = StringIO()
            with self.subTest(arguments=arguments), patch('sys.stdout', output):
                self.assertEqual(team_chat.main(self.options, arguments, self.dev), 0)
                self.assertEqual([line.split('] ', 1)[1] for line in output.getvalue().splitlines()],
                                 [f"{'Kilo' if text == 'old news' else 'Hotel'}: {text}" for text in expected])
        output = StringIO()
        with patch('sys.stdout', output):
            team_chat.main(self.options, ['read', '--json'], self.dev)
        self.assertEqual([m['text'] for m in json.loads(output.getvalue())], ['old news', 'fresh news'])


if __name__ == '__main__':
    unittest.main()

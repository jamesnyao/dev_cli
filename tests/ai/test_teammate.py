"""Tests for the ai.team roster: launch specs, app session checks, and stats, with no Copilot sessions started."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from dev_cli.ai import cli as ai
from dev_cli.ai import teammate as team
from dev_cli.ai import _vscode_host as vscode_host

ALFA = {'contextTier': 'long_context', 'kickoff': 'Hi Alfa; say "hi" and continue.'}
BETA = {'contextTier': 'default', 'kickoff': 'Hi Beta.'}
ROSTER = {'alfa': ALFA, 'beta': BETA}
AGENTS = {'alfa': '---\nname: Infra Engineer - Alfa\ndescription: >\n  Builds: tools.\nmodel: claude-opus-5.5\n'
                  'reasoning-effort: high\n---\nmodel: not front matter\n',
          'beta': '---\nname: Researcher - Beta\n---\n'}


class TestAliases(unittest.TestCase):
    def test_a_first_name_wins_over_a_colliding_agent_id(self):
        agents = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        (agents / 'alfa.agent.md').write_text('---\nname: Infra Engineer - Beta\n---\n', encoding='utf-8')
        (agents / 'beta.agent.md').write_text('---\nname: Build Engineer - Alfa\n---\n', encoding='utf-8')
        self.assertEqual(team.aliases(ROSTER, [agents]), {'alfa': 'beta', 'beta': 'alfa'})


class TestTeam(unittest.TestCase):
    def setUp(self):
        self.agents = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for member, text in AGENTS.items():
            (self.agents / f'{member}.agent.md').write_text(text, encoding='utf-8')

    def main(self, *arguments, roster=None):
        with redirect_stdout(io.StringIO()) as out:
            status = team.main('teammate', roster or ROSTER, list(arguments), '/work',
                               [self.agents / 'missing', self.agents])
        return status, out.getvalue()

    def test_roster_needs_exactly_the_text_member_fields(self):
        for spec in ({'contextTier': 'default'}, {**ALFA, 'model': 'x'}, {**ALFA, 'kickoff': ''},
                     {**ALFA, 'kickoff': 5}, {**ALFA, 'scheduled': 'yes'}, {**ALFA, 'onCall': 1},
                     {**ALFA, 'mode': 'fleet'}, {**ALFA, 'color': ''}, {**ALFA, 'color': 'red square'},
                     {**ALFA, 'color': 5}):
            with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, 'ai.team must map'):
                ai.provider_name({'ai': {'team': {'alfa': spec}}})
        self.assertEqual(ai.provider_name({'ai': {'team': {'alfa': {**ALFA, 'onCall': True}, 'beta': {**BETA, 'scheduled': True}}}}),
                         'ghcopilot')
        colored = team.roster({'alfa': {**ALFA, 'color': '\U0001F7E5'}, 'beta': {**BETA, 'color': '\u2601\ufe0f'}})
        self.assertEqual(colored['beta']['color'], '\u2601\ufe0f')

    def test_a_roster_color_marks_her_in_terminal_output_and_lines_up_its_columns(self):
        colored = {'alfa': {'color': '\U0001F7E5'}, 'beta': {}}
        self.assertEqual(team.tagged(colored, 'alfa'), '\U0001F7E5 alfa')
        self.assertEqual(team.tagged(colored, 'beta'), 'beta')
        column = team._column  # pylint: disable=protected-access
        self.assertEqual([column(colored, member) for member in ('alfa', 'beta', 'team')],
                         ['\U0001F7E5 alfa    ', '   beta    ', '   team    '])
        self.assertEqual(column({'beta': {}}, 'beta'), 'beta    ')

    def test_every_member_needs_an_agent_file(self):
        with self.assertRaisesRegex(ValueError, 'Team member zed needs an agent file'):
            self.main('list', roster={**ROSTER, 'zed': BETA})

    def test_specs_take_name_model_and_effort_from_the_agent_front_matter(self):
        status, out = self.main('list', '--json')
        files = {member: str(self.agents / f'{member}.agent.md') for member in ('alfa', 'beta')}
        first = {member: f'First read your agent file in full ({path}) and follow it. ' for member, path in files.items()}
        self.assertEqual((status, json.loads(out)), (0, [
            {'id': 'alfa', 'name': 'Alfa', 'title': 'Infra Engineer', 'sessionName': 'Infra Engineer (A)',
             'agent': 'Infra Engineer - Alfa', 'model': 'claude-opus-5.5', 'reasoningEffort': 'high', **ALFA,
             'agentFile': files['alfa'], 'kickoff': first['alfa'] + ALFA['kickoff']},
            {'id': 'beta', 'name': 'Beta', 'title': 'Researcher', 'sessionName': 'Researcher (B)',
             'agent': 'Researcher - Beta', 'model': None, 'reasoningEffort': None, **BETA,
             'agentFile': files['beta'], 'kickoff': first['beta'] + BETA['kickoff']}]))
        self.assertEqual(self.main('list')[1].splitlines()[1], 'beta  Researcher - Beta  -  -  default')

    def test_an_agent_named_like_its_session_takes_her_first_name_from_its_id_or_the_roster(self):
        (self.agents / 'alfa.agent.md').write_text('---\nname: Infra Engineer (A)\n---\n', encoding='utf-8')
        (self.agents / 'beta.agent.md').write_text('---\nname: team-relay\n---\n', encoding='utf-8')
        specs = json.loads(self.main('list', '--json', roster={'alfa': ALFA, 'beta': {**BETA, 'name': 'relay'}})[1])
        self.assertEqual([(spec['name'], spec['title'], spec['sessionName'], spec['agent']) for spec in specs], [
            ('Alfa', 'Infra Engineer', 'Infra Engineer (A)', 'Infra Engineer (A)'),
            ('relay', 'team-relay', 'team-relay', 'team-relay')])
        with self.assertRaisesRegex(ValueError, 'ai.team must map'):
            self.main('list', roster={'alfa': {**ALFA, 'name': ''}})

    def test_only_stats_reads_work_lists_so_a_malformed_config_cannot_break_specs(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(team.main('teammate', ROSTER, ['list'], '/work', [self.agents], ['work.txt'], str), 0)
        with self.assertRaisesRegex(ValueError, 'workLists must map'):
            team.main('stats', ROSTER, ['team'], '/work', [self.agents], ['work.txt'], str)


class TestTeamCheck(unittest.TestCase):
    ROWS = [{'id': 'alfa-child', 'name': 'Alfa', 'created_at': '0', 'path': '/work', 'creator_session_id': 'p'},
            {'id': 'alfa-old', 'name': 'Infra Engineer - Alfa', 'created_at': '1', 'path': '/work'},
            {'id': 'chat-1', 'title': 'User chat', 'created_at': '1'},
            {'id': 'beta-named', 'name': 'Researcher - Beta', 'created_at': '1'},
            {'id': 'alfa-run', 'name': 'Infra Engineer - Alfa', 'created_at': '2'},
            {'id': 'alfa-new', 'name': 'Infra Engineer - Alfa', 'created_at': '3'}]
    ALFA = {'agent': 'alfa', 'model': 'claude-opus-5.5', 'reasoning_effort': 'high', 'context_tier': 'long_context',
            'auto_approve': 1, 'remote_control_enabled': 0, 'schedules': []}
    # The live session alfa-new reads is_running 0 in the database; only the app's activity says it is busy.
    SETTINGS = {'alfa-child': {**ALFA, 'is_running': 0}, 'alfa-old': {**ALFA, 'is_running': 1},
                'alfa-run': {**ALFA, 'is_running': 1},
                'alfa-new': {**ALFA, 'model': 'gpt', 'remote_control_enabled': 1, 'is_running': 0,
                             'schedules': ['every 5m']},
                'chat-1': {'agent': None, 'is_running': 0}, 'beta-named': {'agent': None, 'is_running': 0}}
    STATUS = {'alfa-child': 'idle', 'alfa-old': 'idle', 'alfa-run': 'waiting', 'alfa-new': 'busy', 'chat-1': 'idle',
              'beta-named': 'idle'}

    @classmethod
    def status(cls, _github, session):
        activity = cls.STATUS[session]
        return {'activity': {'status': 'busy' if activity == 'waiting' else activity},
                'awaiting_user_input': activity == 'waiting', 'session_type': 'folder'}

    def setUp(self):
        self.agents = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for member, text in AGENTS.items():
            (self.agents / f'{member}.agent.md').write_text(text, encoding='utf-8')
        for name, value in (('github_command', 'github'), ('list_sessions', [dict(row) for row in self.ROWS]),
                            ('settings', self.SETTINGS)):
            self.enterContext(patch.object(team.app_bridge, name, return_value=value))
        self.enterContext(patch.object(team.app_bridge, 'session_status', side_effect=self.status))
        self.archive = self.enterContext(patch.object(team.app_bridge, 'archive',
                                                      return_value=subprocess.CompletedProcess([], 0)))
        self.acks = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(team, 'ack_dir', return_value=self.acks))
        self.enterContext(patch.object(team.team_watchdog, 'state_dir', return_value=self.acks / 'watchdog'))
        self.enterContext(patch.object(team.team_watchdog, 'power_lines', return_value=[]))
        with redirect_stdout(io.StringIO()):
            for member in ROSTER:
                team.ack(member, [self.agents])

    def check(self, *flags, roster=ROSTER):
        with redirect_stdout(io.StringIO()) as out:
            status = team.main('teammate', roster, ['check', *flags], '/work', [self.agents])
        return status, out.getvalue().splitlines()

    def test_on_the_vscode_host_each_member_is_her_titled_session_with_its_approval(self):
        class Host:  # pylint: disable=too-few-public-methods
            ARCHIVED, IN_PROGRESS, INPUT_NEEDED = 64, 8, 16
            state = staticmethod(vscode_host.state)

            @staticmethod
            def sessions():
                return {'a-old': {'title': 'Infra Engineer (A)', 'status': 1 | 64},
                        'a-live': {'title': 'Infra Engineer (A)', 'status': 1 | 32},
                        'b-live': {'title': 'Researcher (B)', 'status': 8}}

            @staticmethod
            def metadata(session):
                if session == 'b-live':
                    raise ValueError('no session database for b-live')
                return {'configValues': '{"autoApprove": "default", "mode": "interactive"}'}

            approval = staticmethod(lambda meta: json.loads(meta['configValues'])['autoApprove'])
            mode = staticmethod(lambda meta: json.loads(meta['configValues'])['mode'])
            agent = staticmethod(lambda session, meta: 'Infra Engineer - Alfa')

        found = team.survey_vscode(team.members(ROSTER, [self.agents], list(ROSTER)), Host, [self.agents])
        alfa, beta = found['members']['alfa'], found['members']['beta']
        self.assertEqual((alfa['row']['id'], alfa['activity'], alfa['row']['mode'], alfa['row']['attached']),
                         ('a-live', 'idle', 'interactive', 'Infra Engineer - Alfa'))
        self.assertIn('auto-approve off (want on)', alfa['drift'])
        self.assertEqual((beta['activity'], beta['drift'][-1]), ('busy', 'settings unknown (no session database for b-live)'))
        self.assertEqual(found['extras'], [])

    def test_a_cloud_member_needs_a_cloud_host_and_no_remote_control(self):
        spec = {'model': None, 'reasoningEffort': None, 'contextTier': None, 'location': 'cloud'}
        local = {'agent': 'lambda', 'remote_control_enabled': 0, 'execution_location': 'local'}
        # The value data.db stored for a GitHub sandbox chat (ae57455e, 12-15).
        hosted = {**local, 'execution_location': '{"kind":"remote","host_id":"aa8d0d0f-9ea8-47de-b1cf-6c8f380ec107"}'}
        for row in (local, {**local, 'execution_location': '{"kind":"local","host_id":"remote"}'}):
            self.assertEqual(team._drift('lambda', spec, row), ['runs locally (want cloud)'])  # pylint: disable=protected-access
        self.assertEqual(team._drift('lambda', spec, hosted), [])  # pylint: disable=protected-access
        del spec['location']
        self.assertEqual(team._drift('lambda', spec, hosted),  # pylint: disable=protected-access
                         ['runs on a cloud host (want local)'])
        self.assertEqual(team._drift('lambda', {**spec, 'remoteControl': True}, hosted),  # pylint: disable=protected-access
                         ['runs on a cloud host (want local)', 'remote control off (want on)'])
        with self.assertRaisesRegex(ValueError, 'location'):
            team.roster({'alfa': {**ALFA, 'location': 'moon'}})

    def test_a_cloud_member_is_found_by_her_pinned_chat_not_an_agent(self):
        team_ = {'alfa': {}, 'lambda': {'location': 'cloud', 'session': 'c1'}}
        self.assertEqual(team._owner({'id': 'c1', 'agent': None}, team_), 'lambda')  # pylint: disable=protected-access
        self.assertEqual(team._owner({'id': 'a1', 'agent': 'alfa'}, team_), 'alfa')  # pylint: disable=protected-access
        for spec in ({**ALFA, 'location': 'cloud'}, {**ALFA, 'session': 'c1'},
                     {**ALFA, 'location': 'cloud', 'session': ''}):
            with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, 'cloud needs its session ID'):
                team.roster({'alfa': spec})
        spec = {'model': 'opus', 'reasoningEffort': 'high', 'contextTier': 'default', 'location': 'cloud'}
        chat = {'agent': None, 'model': 'opus', 'reasoning_effort': 'high', 'context_tier': None,
                'execution_location': '{"kind":"remote","host_id":"h"}', 'remote_control_enabled': 0}
        self.assertEqual(team._drift('lambda', spec, chat), [])  # pylint: disable=protected-access

    def test_kickoff_carries_her_profile_and_live_session_ids(self):
        roster = {**ROSTER, 'beta': {**BETA, 'kickoff': 'Reach Alfa at {session:alfa}.'}}
        found = {'alfa': {'id': 'alfa-live'}}
        with patch.object(team, 'newest_sessions', return_value=found), \
                patch.object(team.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run, \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(team.kickoff('beta', roster, [self.agents], 'github'), 0)
        self.assertEqual(out.getvalue(), '\n\nReach Alfa at alfa-live.\n')
        if os.name == 'nt':
            self.assertTrue(run.call_args.kwargs['input'].startswith('\ufeff'.encode('utf-16-le')))
            with patch.object(team, 'newest_sessions', return_value=found), \
                    patch.object(team.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1)), \
                    redirect_stdout(io.StringIO()) as out:
                self.assertEqual(team.kickoff('beta', roster, [self.agents], 'github'), 0)
            self.assertIn('clipboard is unavailable', out.getvalue())
        with patch.object(team, 'newest_sessions', return_value=found), \
                patch.object(team.app_bridge, 'send_message',
                             return_value=subprocess.CompletedProcess([], 0)) as send, \
                redirect_stdout(io.StringIO()):
            self.assertEqual(team.kickoff('beta', roster, [self.agents], 'github', send='chat-9'), 0)
        self.assertEqual(send.call_args.args[1:], ('chat-9', '\n\nReach Alfa at alfa-live.'))
        with patch.object(team, 'newest_sessions', return_value={'alfa': None}), \
                self.assertRaisesRegex(ValueError, 'No app session for alfa'):
            team.kickoff('beta', roster, [self.agents], 'github')

    def test_reload_carries_her_updated_profile_to_her_relay_never_her_own_chat(self):
        (self.agents / 'beta.agent.md').write_text('---\nname: Researcher (B)\n---\n\nNew rules.\n', encoding='utf-8')
        roster = {**ROSTER, 'beta': {**BETA, 'name': 'Bea', 'location': 'cloud', 'session': 'chat-7'}}
        text = 'This is for Bea, not for User: your updated profile follows, word for word.\n\nNew rules.\n\n' + \
            team.RELOAD
        with patch.object(team.app_bridge, 'send_message', return_value=subprocess.CompletedProcess([], 0)) as send, \
                patch.object(team.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(team.kickoff('beta', roster, [self.agents], 'github', reload=True), 0)
            send.assert_not_called()
            self.assertEqual(team.kickoff('beta', roster, [self.agents], 'github', send='lead-1', reload=True), 0)
        self.assertEqual(send.call_args.args[1:], ('lead-1', text))
        self.assertEqual(out.getvalue(), text + '\nsent beta her updated profile at lead-1\n')

    def test_set_session_pins_a_confirmed_chat_in_the_roster_file(self):
        path = self.acks / 'dev_config.json'
        path.write_text(json.dumps({'ai': {'team': {'beta': dict(BETA)}}}), encoding='utf-8')
        with patch.object(team.app_bridge, 'session_status', side_effect=ValueError('no such chat')), \
                self.assertRaisesRegex(ValueError, 'no such chat'):
            team.set_session(path, 'beta', 'c1', 'github')
        self.assertNotIn('session', path.read_text(encoding='utf-8'))
        with patch.object(team.app_bridge, 'session_status', return_value={}), redirect_stdout(io.StringIO()):
            team.set_session(path, 'beta', 'c1', 'github')
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['ai']['team']['beta'],
                         {**BETA, 'location': 'cloud', 'session': 'c1'})
        with self.assertRaisesRegex(ValueError, 'installed roster'):
            team.set_session(path, 'beta', 'c2', 'github', canonical=str(path))

    def test_set_session_refuses_an_archived_chat_and_names_the_one_it_replaces(self):
        path = self.acks / 'dev_config.json'
        path.write_text(json.dumps({'ai': {'team': {'beta': {**BETA, 'location': 'cloud', 'session': 'old'}}}}),
                        encoding='utf-8')
        with patch.object(team.app_bridge, 'session_status', return_value={'archived_at': '2026-12-15'}), \
                self.assertRaisesRegex(ValueError, 'archived'):
            team.set_session(path, 'beta', 'stale', 'github')
        with patch.object(team.app_bridge, 'session_status', return_value={}), \
                patch.object(team.app_bridge, 'routes_naming', return_value=['automation of delta']), \
                self.assertRaisesRegex(ValueError, 'still send to old: automation of delta'):
            team.set_session(path, 'beta', 'new', 'github')
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['ai']['team']['beta']['session'], 'old')
        with patch.object(team.app_bridge, 'session_status', return_value={}), \
                patch.object(team.app_bridge, 'routes_naming', return_value=[]), \
                redirect_stdout(io.StringIO()) as out:
            team.set_session(path, 'beta', 'new', 'github')
        self.assertIn('it replaces old', out.getvalue())
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['ai']['team']['beta']['session'], 'new')

    def test_set_session_with_a_probe_pins_only_after_the_nonce_comes_back(self):
        path = self.acks / 'dev_config.json'
        path.write_text(json.dumps({'ai': {'team': {'beta': dict(BETA)}}}), encoding='utf-8')
        root = self.acks / 'sessions'
        (root / 'delta').mkdir(parents=True)
        sent = []

        def send(github, session, text):
            sent.append(text)
            nonce = text.split('"')[1]
            event = {'type': 'user.message', 'data': {'content': f'{nonce}', 'source': 'agent-lambda'}}
            (root / 'delta' / 'events.jsonl').write_text(json.dumps(event) + '\n', encoding='utf-8')
            return subprocess.CompletedProcess([], 0)
        idle = {'activity': {'status': 'idle'}}
        self.enterContext(patch.object(team.app_bridge, 'routes_naming', return_value=[]))
        self.enterContext(patch.dict(team.os.environ, {'COPILOT_AGENT_SESSION_ID': 'me'}))
        for reply, status, error in (('me', idle, 'yours only reads it'), ('delta', {'activity': {'status': 'busy'}},
                                                                            'is busy')):
            with patch.object(team.app_bridge, 'session_status', return_value=status), \
                    self.assertRaisesRegex(ValueError, error):
                team.set_session(path, 'beta', 'c1', 'github', reply=reply)
        with patch.object(team.app_bridge, 'session_status', return_value=idle), \
                patch.object(team, 'session_root', return_value=root), \
                patch.object(team.app_bridge, 'send_message', side_effect=send), redirect_stdout(io.StringIO()):
            team.set_session(path, 'beta', 'c1', 'github', reply='delta')
        self.assertIn('send exactly', sent[0])
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['ai']['team']['beta']['session'], 'c1')
        (root / 'delta' / 'events.jsonl').unlink()
        with patch.object(team.app_bridge, 'session_status', return_value=idle), \
                patch.object(team, 'session_root', return_value=root), \
                patch.object(team, 'PROBE_WAIT', timedelta(0)), \
                patch.object(team.app_bridge, 'send_message', return_value=subprocess.CompletedProcess([], 0)), \
                self.assertRaisesRegex(ValueError, 'did not answer'):
            team.set_session(path, 'beta', 'c2', 'github', reply='delta')
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['ai']['team']['beta']['session'], 'c1')

    def test_drift_shows_until_her_ack_matches_the_current_agent_file(self):
        def drift(lines):
            return [line.strip() for line in lines if 'agent file' in line]
        # setUp acknowledged every member's current file: no drift.
        self.assertEqual(drift(self.check()[1]), [])
        agent = self.agents / 'alfa.agent.md'
        agent.write_text(agent.read_text(encoding='utf-8') + 'A new rule.\n', encoding='utf-8')
        self.assertEqual(len(drift(self.check()[1])), 1)
        self.assertIn('changed since her ack', drift(self.check()[1])[0])
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(team.main('teammate', ROSTER, ['ack', 'alfa'], '/work', [self.agents]), 0)
        self.assertIn('alfa acknowledged alfa.agent.md', out.getvalue())
        self.assertEqual(drift(self.check()[1]), [])
        # A missing or unreadable ack is never taken as acknowledged.
        for text in (None, 'not json', '{"content": "x", "at": 5}'):
            with self.subTest(text=text):
                record = self.acks / 'alfa.json'
                record.unlink(missing_ok=True)
                if text:
                    record.write_text(text, encoding='utf-8')
                self.assertIn('not acknowledged', drift(self.check()[1])[0])
        with self.assertRaisesRegex(ValueError, 'Unknown team member zed'):
            team.main('teammate', ROSTER, ['ack', 'zed'], '/work', [self.agents])
        with self.assertRaisesRegex(ValueError, 'Team member alfa has no agent file alfa.agent.md'):
            team.ack('alfa', [self.agents / 'missing'])

    def test_presence_refuses_a_malformed_greeting_before_touching_any_session(self):
        with patch.object(team.app_bridge, 'github_command') as github, \
                self.assertRaisesRegex(ValueError, 'ai.teamGreeting must be'):
            team.main('teammate', ROSTER, ['presence', 'alfa', '--via', 'beta', '--switch'], '/work', [self.agents],
                      greeting={'message': ' '})
        github.assert_not_called()

    def test_team_tables_must_match_the_agent_files_and_roster(self):
        registry, card = self.acks / 'team.md', self.acks / 'card.md'
        registry.write_text('Intro\n\n| Id | Name | Title |\n| --- | --- | --- |\n'
                            '| `alfa` | Alfa (she/her) | Infra |\n| `beta` | Beta | Researcher |\n\n'
                            '| Task | Command |\n| --- | --- |\n| Name | Title |\n', encoding='utf-8')
        card.write_text('| Name | Title | Session |\n|---|---|---|\n| Alpha | Infra Engineer | Infra (A) |\n',
                        encoding='utf-8')
        with redirect_stdout(io.StringIO()) as out:
            team.main('teammate', ROSTER, ['check'], '/work', [self.agents], None, str, [str(registry), str(card)])
        self.assertEqual([line.strip() for line in out.getvalue().splitlines() if '.md:' in line], [
            "team.md: title 'Infra' (want 'Infra Engineer')",
            'card.md: no row for her'])
        card.write_text('| Name | Title | Session |\n|---|---|---|\n| Alfa | Infra Engineer | Infra (A) |\n',
                        encoding='utf-8')
        with redirect_stdout(io.StringIO()) as out:
            team.main('teammate', ROSTER, ['check'], '/work', [self.agents], None, str, [str(card)])
        self.assertIn("card.md: session 'Infra (A)' (want 'Infra Engineer (A)')", out.getvalue())
        card.write_text('| Name | Title | Session | Color |\n|---|---|---|---|\n'
                        '| Alfa | Infra Engineer | Infra Engineer (A) | \U0001F7E6 |\n', encoding='utf-8')
        with redirect_stdout(io.StringIO()) as out:
            team.main('teammate', {**ROSTER, 'alfa': {**ALFA, 'color': '\U0001F7E5'}}, ['check'], '/work', [self.agents], None, str,
                      [str(card)])
        self.assertIn("card.md: color '\U0001F7E6' (want '\U0001F7E5')", out.getvalue())
        with self.assertRaisesRegex(ValueError, 'ai.teamTables file .*missing.md does not exist'):
            team.main('teammate', ROSTER, ['check'], '/work', [self.agents], None, str, [str(self.acks / 'missing.md')])
        with self.assertRaisesRegex(ValueError, 'ai.teamTables must be a list'):
            team.main('teammate', ROSTER, ['check'], '/work', [self.agents], None, str, 'team.md')

    def test_a_session_started_under_an_old_agent_name_drifts_until_recreated(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        events = root / 'alfa-new' / 'events.jsonl'
        events.parent.mkdir()
        events.write_text('{"__copilotSelectedAgentBuiltin": false, "type": "subagent.selected", "data": {"agentName": "Infra Engineer - Old"}}\nnot json\n'
                          '{"__copilotSelectedAgentBuiltin": false, "type": "subagent.selected", "data": {"agentName": "Infra Engineer - Alfa2"}}\n',
                          encoding='utf-8')
        with patch.object(team, 'session_root', return_value=root):
            lines = self.check()[1]
            self.assertIn("  agent name 'Infra Engineer - Alfa2' (want 'Infra Engineer - Alfa'; recreate her session)",
                          lines)
            events.write_text('{"__copilotSelectedAgentBuiltin": false, "type": "subagent.selected", "data": {"agentName": "Infra Engineer - Alfa"}}\n',
                              encoding='utf-8')
            self.assertFalse(any('agent name' in line for line in self.check()[1]))
            # VS Code logs its agent ID as agentName and the name as agentDisplayName.
            events.write_text('{"__copilotSelectedAgentBuiltin": false, "type": "subagent.selected", "data": {"agentName": "vscode-agent-05a4", '
                              '"agentDisplayName": "Infra Engineer - Alfa"}}\n', encoding='utf-8')
            self.assertFalse(any('agent name' in line for line in self.check()[1]))

    def test_a_session_resumes_by_agent_id_so_only_another_bound_file_drifts(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        events = root / 'alfa-new' / 'events.jsonl'
        events.parent.mkdir()
        selected = '{{"__copilotSelectedAgentBuiltin": false, "__copilotSelectedAgentDefinitionId": "{}", ' \
                   '"type": "subagent.selected", "data": {{"agentName": "Old Title - Someone"}}}}\n'
        events.write_text(selected.format('alfa'), encoding='utf-8')
        with patch.object(team, 'session_root', return_value=root):
            self.assertFalse(any('recreate' in line for line in self.check()[1]))
            events.write_text(selected.format('beta'), encoding='utf-8')
            self.assertIn("  runs agent 'beta' (want 'alfa'; recreate her session)", self.check()[1])

    def test_a_built_in_agent_a_task_tool_selects_is_not_her_profile(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        events = root / 'alfa-new' / 'events.jsonl'
        events.parent.mkdir()
        events.write_text('{"__copilotSelectedAgentBuiltin": false, "type": "subagent.selected", '
                          '"data": {"agentName": "Infra Engineer - Alfa"}}\n'
                          '{"type": "subagent.selected", "data": {"agentName": "explore", '
                          '"agentDisplayName": "Explore Agent"}}\n', encoding='utf-8')
        with patch.object(team, 'session_root', return_value=root):
            self.assertFalse(any('agent name' in line for line in self.check()[1]))

    def test_auto_approve_active_schedules_and_an_agent_name_matching_the_session_name_are_required(self):
        beta = {'agent': 'beta', 'model': 'm', 'reasoning_effort': 'e', 'context_tier': 'default', 'auto_approve': 0,
               'remote_control_enabled': 0, 'is_running': 1, 'schedules': ['every 5m paused']}
        with patch.object(team.app_bridge, 'list_sessions', return_value=[{'id': 'beta-1', 'name': 'Beta'}]), \
                patch.object(team.app_bridge, 'settings', return_value={'beta-1': beta}), \
                patch.dict(self.STATUS, {'beta-1': 'busy'}):
            lines = self.check(roster={'beta': {**BETA, 'scheduled': True}})[1]
        self.assertEqual(lines[1:], ['  auto-approve off (want on)', '  no active schedule (want one)',
                                     "  agent file name 'Researcher - Beta' (want her session name 'Beta')"])
        with patch.object(team.app_bridge, 'list_sessions', return_value=[{'id': 'beta-1', 'name': 'Beta'}]), \
                patch.object(team.app_bridge, 'settings', return_value={'beta-1': {**beta, 'mode': 'autopilot'}}), \
                patch.dict(self.STATUS, {'beta-1': 'busy'}):
            lines = self.check(roster={'beta': {**BETA, 'mode': 'interactive'}})[1]
        self.assertIn('  mode autopilot (want interactive)', lines)

    def test_reports_drift_missing_members_and_extra_sessions(self):
        self.assertEqual(self.check(), (1, [
            'alfa  drift  alfa-new  busy  gpt  high  long_context  auto-approve on  remote on  schedule every 5m  '
            'Infra Engineer - Alfa',
            '  model gpt (want claude-opus-5.5)',
            '  remote control on (want off)',
            'beta  missing',  # a session named for her is not hers unless it runs her agent
            'extra  chat-1  idle  User chat',
            'extra  beta-named  idle  Researcher - Beta',
            'stale  alfa-child  idle  Alfa',
            'stale  alfa-old  idle  Infra Engineer - Alfa',
            'stale  alfa-run  waiting  Infra Engineer - Alfa']))
        self.archive.assert_not_called()

    def test_her_roster_color_leads_her_check_line(self):
        status, lines = self.check(roster={**ROSTER, 'alfa': {**ALFA, 'color': '\U0001F7E5'}})
        self.assertEqual((status, lines[0][:13]), (1, '\U0001F7E5 alfa  drift'))

    def test_archive_stale_archives_only_members_idle_uncreated_extra_sessions(self):
        lines = self.check('--archive-stale')[1]
        self.assertIn('archived  alfa-old  idle  Infra Engineer - Alfa', lines)
        self.assertIn('stale  alfa-child  idle  Alfa', lines)
        self.assertIn('stale  alfa-run  waiting  Infra Engineer - Alfa', lines)
        self.archive.assert_called_once_with('github', 'alfa-old')

    def test_unreadable_app_settings_leave_the_check_running_with_a_note(self):
        with patch.object(team.app_bridge, 'settings', side_effect=ValueError('Could not copy data.db: [Errno 13]')):
            status, lines = self.check('--archive-stale')
        self.assertIn('note: app settings unknown: Could not copy data.db: [Errno 13]', lines)
        self.assertTrue(any(line.startswith('alfa  ') for line in lines))
        self.archive.assert_not_called()

    def test_a_session_with_an_active_automation_is_kept_and_preferred(self):
        scheduled = {**self.SETTINGS['alfa-old'], 'schedules': ['every 5m']}
        with patch.dict(self.SETTINGS, {'alfa-old': scheduled}):
            lines = self.check('--archive-stale')[1]
        self.assertIn('stale  alfa-old  idle  Infra Engineer - Alfa', lines)
        self.archive.assert_not_called()
        # Unknown automations or activity never allow an archive.
        settings = {key: value for key, value in self.SETTINGS.items() if key != 'alfa-old'}
        with patch.object(team.app_bridge, 'settings', return_value=settings):
            self.check('--archive-stale')
        with patch.dict(self.STATUS, {'alfa-old': 'unknown'}):
            self.check('--archive-stale')
        self.archive.assert_not_called()
        # With no busy or waiting session, the one whose automation is active is hers, not the newest.
        unscheduled = {**self.SETTINGS['alfa-new'], 'schedules': []}
        with patch.dict(self.SETTINGS, {'alfa-old': scheduled, 'alfa-new': unscheduled}), \
                patch.dict(self.STATUS, {'alfa-new': 'idle', 'alfa-run': 'idle'}):
            self.assertTrue(self.check()[1][0].startswith('alfa  ok  alfa-old  idle'))


class TestTeamCost(unittest.TestCase):
    TEAM = {'alfa': {'agent': 'Infra Engineer - Alfa', 'name': 'Alfa'},
            'beta': {'agent': 'ES Researcher - Beta', 'name': 'Beta'}}
    NOW = datetime(2026, 12, 14, 11, 0, tzinfo=timezone.utc)

    def test_units_and_credits_sum_per_member_inside_the_window_and_an_unpriced_call_is_counted(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def usage(minutes_ago, model, cost=None, nano=0, prompt=100):
            data = {'model': model, 'inputTokens': prompt, 'copilotUsage': {'totalNanoAiu': nano}}
            if cost is not None:
                data['cost'] = cost
            return {'type': 'session.usage_record', 'data': {'usage': data},
                    'timestamp': (self.NOW - timedelta(minutes=minutes_ago)).isoformat()}
        for name, agent, records in (
                ('a1', 'Infra Engineer - Alfa', [usage(30, 'opus', 15, 12e9, 300), usage(10, 'opus', 15, 13e9, 500),
                                                 usage(60 * 24, 'opus', 15, 1e9)]),
                ('b1', 'ES Researcher - Beta', [usage(5, 'sol', 1, 12e9), usage(4, 'sol')])):
            path = root / name / 'events.jsonl'
            path.parent.mkdir()
            events = [{'__copilotSelectedAgentBuiltin': False, 'type': 'subagent.selected', 'data': {'agentName': agent}}, *records]
            path.write_text('\n'.join(json.dumps(event) for event in events) + '\n', encoding='utf-8')
        with redirect_stdout(io.StringIO()) as out:
            team.cost(self.TEAM, root, self.NOW - timedelta(hours=2), self.NOW)
        lines = [' '.join(line.split()) for line in out.getvalue().splitlines()[1:]]
        self.assertEqual(lines, ['alfa calls 2 units 30 credits 25.0 avg prompt 400 opus',
                                 'beta calls 2 units 1 credits 12.0 avg prompt 100 sol unpriced 1',
                                 'team calls 4 units 31 credits 37.0'])


class TestTeamStats(unittest.TestCase):
    TEAM = {'alfa': {'agent': 'Infra Engineer - Alfa', 'name': 'Alfa'},
            'beta': {'agent': 'ES Researcher - Beta', 'name': 'Beta'}}
    NOW = datetime(2026, 12, 14, 11, 0, tzinfo=timezone.utc)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def session(self, name, agent, *turns, open_at=None):
        """Write a session's events: (start, end) minutes past 10:00 per turn, plus a turn left open."""
        events = [{'__copilotSelectedAgentBuiltin': False, 'type': 'subagent.selected', 'data': {'agentName': agent}}]
        stamp = lambda minute: (self.NOW - timedelta(minutes=60 - minute)).isoformat().replace('+00:00', 'Z')
        for start, end in turns:
            events += [{'type': 'assistant.turn_start', 'timestamp': stamp(start)},
                       {'type': 'tool.execution_start', 'timestamp': stamp(start)},
                       {'type': 'assistant.turn_end', 'timestamp': stamp(end)}]
        if open_at is not None:
            events.append({'type': 'assistant.turn_start', 'timestamp': stamp(open_at)})
        path = self.root / name / 'events.jsonl'
        path.parent.mkdir()
        path.write_text('\n'.join(json.dumps(event) for event in events) + '\nnot json\n', encoding='utf-8')
        last = (self.NOW - timedelta(minutes=60 - (open_at + 5 if open_at is not None else 59))).timestamp()
        os.utime(path, (last, last))

    def lines(self, owners=None, team_specs=None, unread=()):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(team.stats(team_specs or self.TEAM, self.root, None, self.NOW, owners, unread), 0)
        return {line.split()[0]: ' '.join(line.split()) for line in out.getvalue().splitlines()}

    def test_a_member_whose_first_session_began_later_counts_from_then(self):
        self.session('a1', 'Infra Engineer - Alfa', (0, 10))
        self.session('b1', 'ES Researcher - Beta', (40, 50))
        path = self.root / 'b1' / 'events.jsonl'
        began = json.dumps({'type': 'session.start', 'timestamp': (self.NOW - timedelta(minutes=30)).isoformat()})
        stamp = path.stat().st_mtime
        path.write_text(began + '\n' + path.read_text(encoding='utf-8'), encoding='utf-8')
        os.utime(path, (stamp, stamp))
        lines = self.lines()
        self.assertEqual(lines['beta'], 'beta busy 10m idle 20m 33% longest idle 10m idle >10m 0 idle now 10m '
                                        f"from {(self.NOW - timedelta(minutes=30)).astimezone():%H:%M}")
        self.assertEqual(lines['team'], 'team busy 20m idle 1h10m 22%')

    def test_busy_is_the_union_of_turns_across_a_members_sessions(self):
        self.session('a1', 'Infra Engineer - Alfa', (0, 10), (30, 40))
        self.session('a2', 'Infra Engineer - Alfa', (5, 15))
        self.session('s1', 'Researcher - Beta', (20, 25), open_at=50)  # retitled agent, turn still open
        self.session('x1', 'Someone Else', (0, 60))
        lines = self.lines()
        # The window starts at the team's first turn (10:00): Alfa is busy 10:00-10:15 and 10:30-10:40.
        self.assertEqual(lines['Team'], 'Team stats 12-14 '
                         f"{(self.NOW - timedelta(hours=1)).astimezone():%H:%M}-{self.NOW.astimezone():%H:%M}"
                         ' (1h00m), from Copilot session turn events')
        self.assertEqual(lines['alfa'], 'alfa busy 25m idle 35m 42% longest idle 20m idle >10m 2 idle now 20m')
        # Beta's open turn ends at the file's last write (10:55): idle 20m before, 25m between, 5m now.
        self.assertEqual(lines['beta'], 'beta busy 10m idle 50m 17% longest idle 25m idle >10m 2 idle now 5m')
        self.assertEqual(lines['team'], 'team busy 35m idle 1h25m 29%')

    def test_owners_show_who_has_a_job_and_who_is_idle_without_one(self):
        self.session('a1', 'Infra Engineer - Alfa', (0, 10))
        self.session('s1', 'ES Researcher - Beta', (0, 10))
        lines = self.lines({'beta': ['some-job']})
        self.assertTrue(lines['alfa'].endswith('idle now 50m job no'))
        self.assertTrue(lines['beta'].endswith('job yes'))
        self.assertEqual(lines['idle'], 'idle in turn history with no job in flight '
                         '(confirm live with ai teammate check): alfa')
        # A scheduled member, woken by her automation, or an on-call one, waiting for someone, is never flagged.
        for flag in ('scheduled', 'onCall'):
            exempt = {**self.TEAM, 'alfa': {**self.TEAM['alfa'], flag: True}}
            self.assertNotIn('idle', self.lines({'beta': ['some-job']}, exempt))
        # With a work list unread, a member without a known job may own one there: unknown, not flagged.
        lines = self.lines({'beta': ['some-job']}, unread=['ledger.txt'])
        self.assertTrue(lines['alfa'].endswith('idle now 50m job ?'))
        self.assertTrue(lines['beta'].endswith('job yes'))
        self.assertEqual(lines['job'], 'job ? : could not read ledger.txt')
        self.assertNotIn('idle', lines)

    def test_since_takes_durations_and_iso_times(self):
        self.assertEqual(team._since('90m', self.NOW), self.NOW - timedelta(minutes=90))  # pylint: disable=protected-access
        self.assertEqual(team._since('2026-12-14T09:30:00Z', self.NOW),  # pylint: disable=protected-access
                         datetime(2026, 12, 14, 9, 30, tzinfo=timezone.utc))
        with self.assertRaisesRegex(ValueError, 'duration such as 90m, 2h, or 1d'):
            team._since('bogus', self.NOW)  # pylint: disable=protected-access
        with self.assertRaisesRegex(ValueError, 'must be in the past'):
            team._since('2026-12-15T09:30:00Z', self.NOW)  # pylint: disable=protected-access


class TestTeamBrief(unittest.TestCase):
    def test_the_lint_runs_on_the_brief_and_never_passes_when_it_cannot_run(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        script = folder / 'guard.mjs'
        script.write_text('', encoding='utf-8')
        dev = SimpleNamespace(expand_config_path=str, emit_ok=Mock(), emit_error=Mock())
        with patch.object(team.shutil, 'which', return_value='node'), \
                patch.object(team.subprocess, 'run', side_effect=[SimpleNamespace(returncode=1),
                                                                  SimpleNamespace(returncode=0)]) as run:
            self.assertEqual(team.brief(str(script), 'brief.md', dev), 1)
            dev.emit_ok.assert_not_called()
            self.assertEqual(team.brief(str(script), None, dev), 0)
        self.assertEqual([call.args[0] for call in run.call_args_list],
                         [['node', str(script), 'brief.md'], ['node', str(script)]])
        dev.emit_ok.assert_called_once()
        for lint, node, why in ((None, 'node', 'ai.briefLint is not set'), (str(folder / 'gone.mjs'), 'node',
                                                                             'does not exist'),
                                (str(script), None, 'node is not on PATH')):
            with self.subTest(why), patch.object(team.shutil, 'which', return_value=node), \
                    patch.object(team.subprocess, 'run') as run:
                self.assertEqual(team.brief(lint, None, dev), 2)
                run.assert_not_called()
                self.assertRegex(dev.emit_error.call_args.args[0], f"^can't run the brief lint: .*{why}")


if __name__ == '__main__':
    unittest.main()

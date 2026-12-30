"""Tests for the ai.team roster: launch specs, app session checks, and stats, with no Copilot sessions started."""

from contextlib import redirect_stdout
from datetime import timedelta
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from dev_cli.ai import cli
from dev_cli.ai import stats
from dev_cli.ai import teammate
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
        self.assertEqual(teammate.aliases(ROSTER, [agents]), {'alfa': 'beta', 'beta': 'alfa'})


class TestTeam(unittest.TestCase):
    def setUp(self):
        self.agents = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for member, text in AGENTS.items():
            (self.agents / f'{member}.agent.md').write_text(text, encoding='utf-8')

    def main(self, *arguments, roster=None):
        with redirect_stdout(io.StringIO()) as out:
            status = teammate.main(roster or ROSTER, list(arguments), '/work',
                               [self.agents / 'missing', self.agents])
        return status, out.getvalue()

    def test_roster_needs_exactly_the_text_member_fields(self):
        for spec in ({'contextTier': 'default'}, {**ALFA, 'model': 'x'}, {**ALFA, 'kickoff': ''},
                     {**ALFA, 'kickoff': 5}, {**ALFA, 'scheduled': 'yes'}, {**ALFA, 'onCall': 1},
                     {**ALFA, 'mode': 'fleet'}, {**ALFA, 'color': ''}, {**ALFA, 'color': 'red square'},
                     {**ALFA, 'color': 5}, {**ALFA, 'standby': ''}, {**ALFA, 'standby': 'a\nb'}):
            with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, 'ai.team must map'):
                cli.provider_name({'ai': {'team': {'alfa': spec}}})
        self.assertEqual(cli.provider_name({'ai': {'team': {'alfa': {**ALFA, 'onCall': True}, 'beta': {**BETA, 'scheduled': True}}}}),
                         'ghcopilot')
        colored = teammate.roster({'alfa': {**ALFA, 'color': '\U0001F7E5', 'standby': 'the next safety review'},
                                   'beta': {**BETA, 'color': '\u2601\ufe0f'}})
        self.assertEqual(colored['beta']['color'], '\u2601\ufe0f')

    def test_a_roster_color_marks_her_in_terminal_output_and_lines_up_its_columns(self):
        colored = {'alfa': {'color': '\U0001F7E5'}, 'beta': {}}
        self.assertEqual(teammate.tagged(colored, 'alfa'), '\U0001F7E5 alfa')
        self.assertEqual(teammate.tagged(colored, 'beta'), 'beta')
        column = teammate.member_column  # pylint: disable=protected-access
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
            self.assertEqual(teammate.main(ROSTER, ['list'], '/work', [self.agents], ['work.txt'], str), 0)
        with self.assertRaisesRegex(ValueError, 'workLists must map'):
            stats.main(ROSTER, ['team'], [self.agents], ['work.txt'], str)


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
            self.enterContext(patch.object(teammate.app, name, return_value=value))
        self.enterContext(patch.object(teammate.app, 'session_status', side_effect=self.status))
        self.archive = self.enterContext(patch.object(teammate.app, 'archive',
                                                      return_value=subprocess.CompletedProcess([], 0)))
        self.acks = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(teammate, 'ack_dir', return_value=self.acks))
        self.enterContext(patch.object(teammate.session_runtime, 'state_dir', return_value=self.acks / 'watchdog'))
        self.enterContext(patch.object(teammate.session_runtime, 'power_lines', return_value=[]))
        with redirect_stdout(io.StringIO()):
            for member in ROSTER:
                teammate.ack(member, [self.agents])

    def check(self, *flags, roster=ROSTER):
        with redirect_stdout(io.StringIO()) as out:
            status = teammate.main(roster, ['check', *flags], '/work', [self.agents])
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

        found = teammate.survey_vscode(teammate.members(ROSTER, [self.agents], list(ROSTER)), Host, [self.agents])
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
            self.assertEqual(teammate._drift('lambda', spec, row), ['runs locally (want cloud)'])  # pylint: disable=protected-access
        self.assertEqual(teammate._drift('lambda', spec, hosted), [])  # pylint: disable=protected-access
        del spec['location']
        self.assertEqual(teammate._drift('lambda', spec, hosted),  # pylint: disable=protected-access
                         ['runs on a cloud host (want local)'])
        self.assertEqual(teammate._drift('lambda', {**spec, 'remoteControl': True}, hosted),  # pylint: disable=protected-access
                         ['runs on a cloud host (want local)', 'remote control off (want on)'])
        with self.assertRaisesRegex(ValueError, 'location'):
            teammate.roster({'alfa': {**ALFA, 'location': 'The Moon'}})
        # The call's routing keys on initials, so two members can't share one; the cloud member, never named on a
        # call, may.
        with self.assertRaisesRegex(ValueError, 'distinct initials.*shared: A'):
            teammate.roster({'alfa': ALFA, 'abel': ALFA})
        self.assertIn('cora', teammate.roster({'cora': ALFA, 'cloud': {**ALFA, 'location': 'cloud', 'session': 'c'}}))

    def test_a_cloud_member_is_found_by_her_pinned_chat_not_an_agent(self):
        team_ = {'alfa': {}, 'lambda': {'location': 'cloud', 'session': 'c1'}}
        self.assertEqual(teammate._owner({'id': 'c1', 'agent': None}, team_), 'lambda')  # pylint: disable=protected-access
        self.assertEqual(teammate._owner({'id': 'a1', 'agent': 'alfa'}, team_), 'alfa')  # pylint: disable=protected-access
        for spec in ({**ALFA, 'location': 'cloud'}, {**ALFA, 'session': 'c1'},
                     {**ALFA, 'location': 'cloud', 'session': ''}, {**ALFA, 'location': 'surface', 'session': ''},
                     {**ALFA, 'location': 'local', 'session': 'c1'}, {**ALFA, 'location': 'The Mac'}):
            with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, 'cloud needs its session ID'):
                teammate.roster({'alfa': spec})
        # A remote member's chat runs on a machine this one may not list; the team's own location is named.
        with patch.object(teammate, 'HOME', 'pc'):
            team_ = teammate.roster({'alfa': {**ALFA, 'location': 'pc'},
                                     'beta': {**ALFA, 'location': 'surface', 'session': 's1'}})
            self.assertEqual([teammate.remote(spec) for spec in team_.values()], [False, True])
            self.assertFalse(teammate.remote({'location': 'cloud'}) or teammate.remote({}))
            with self.assertRaisesRegex(ValueError, 'cloud needs its session ID'):
                teammate.roster({'alfa': {**ALFA, 'location': 'pc', 'session': 's1'}})
        spec = {'model': 'opus', 'reasoningEffort': 'high', 'contextTier': 'default', 'location': 'cloud'}
        chat = {'agent': None, 'model': 'opus', 'reasoning_effort': 'high', 'context_tier': None,
                'execution_location': '{"kind":"remote","host_id":"h"}', 'remote_control_enabled': 0}
        self.assertEqual(teammate._drift('lambda', spec, chat), [])  # pylint: disable=protected-access

    def test_kickoff_carries_her_profile_and_live_session_ids(self):
        roster = {**ROSTER, 'beta': {**BETA, 'kickoff': 'Reach Alfa at {session:alfa}.'}}
        found = {'alfa': {'id': 'alfa-live'}}
        with patch.object(teammate, 'newest_sessions', return_value=found), \
                patch.object(teammate.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run, \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(teammate.kickoff('beta', roster, [self.agents], 'github'), 0)
        self.assertEqual(out.getvalue(), '\n\nReach Alfa at alfa-live.\n')
        if os.name == 'nt':
            self.assertTrue(run.call_args.kwargs['input'].startswith('\ufeff'.encode('utf-16-le')))
            with patch.object(teammate, 'newest_sessions', return_value=found), \
                    patch.object(teammate.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1)), \
                    redirect_stdout(io.StringIO()) as out:
                self.assertEqual(teammate.kickoff('beta', roster, [self.agents], 'github'), 0)
            self.assertIn('clipboard is unavailable', out.getvalue())
        with patch.object(teammate, 'newest_sessions', return_value=found), \
                patch.object(teammate.app, 'send_message',
                             return_value=subprocess.CompletedProcess([], 0)) as send, \
                redirect_stdout(io.StringIO()):
            self.assertEqual(teammate.kickoff('beta', roster, [self.agents], 'github', send='chat-9'), 0)
        self.assertEqual(send.call_args.args[1:], ('chat-9', '\n\nReach Alfa at alfa-live.'))
        with patch.object(teammate, 'newest_sessions', return_value={'alfa': None}), \
                self.assertRaisesRegex(ValueError, 'No app session for alfa'):
            teammate.kickoff('beta', roster, [self.agents], 'github')
        # A remote member's pinned chat is used as is: this computer's app may not list it.
        roster['alfa'] = {**roster['alfa'], 'location': 'surface', 'session': 'alfa-surface'}
        with patch.object(teammate, 'newest_sessions') as newest, \
                patch.object(teammate.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(teammate.kickoff('beta', roster, [self.agents], 'github'), 0)
        newest.assert_not_called()
        self.assertEqual(out.getvalue(), '\n\nReach Alfa at alfa-surface.\n')

    def test_reload_carries_her_updated_profile_to_her_relay_never_her_own_chat(self):
        (self.agents / 'beta.agent.md').write_text('---\nname: Researcher (B)\n---\n\nNew rules.\n', encoding='utf-8')
        roster = {**ROSTER, 'beta': {**BETA, 'name': 'Bea', 'location': 'cloud', 'session': 'chat-7'}}
        text = 'This is for Bea, not for User: your updated profile follows, word for word.\n\nNew rules.\n\n' + \
            teammate.RELOAD
        with patch.object(teammate.app, 'send_message', return_value=subprocess.CompletedProcess([], 0)) as send, \
                patch.object(teammate.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(teammate.kickoff('beta', roster, [self.agents], 'github', reload=True), 0)
            send.assert_not_called()
            self.assertEqual(teammate.kickoff('beta', roster, [self.agents], 'github', send='lead-1', reload=True), 0)
        self.assertEqual(send.call_args.args[1:], ('lead-1', text))
        self.assertEqual(out.getvalue(), text + '\nsent beta her updated profile at lead-1\n')

    def test_set_session_pins_a_confirmed_chat_in_the_roster_file(self):
        path = self.acks / 'dev_config.json'
        path.write_text(json.dumps({'ai': {'team': {'beta': dict(BETA)}}}), encoding='utf-8')
        with patch.object(teammate.app, 'session_status', side_effect=ValueError('no such chat')), \
                self.assertRaisesRegex(ValueError, 'no such chat'):
            teammate.set_session(path, 'beta', 'c1', 'github')
        self.assertNotIn('session', path.read_text(encoding='utf-8'))
        with patch.object(teammate.app, 'session_status', return_value={}), redirect_stdout(io.StringIO()):
            teammate.set_session(path, 'beta', 'c1', 'github')
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['ai']['team']['beta'],
                         {**BETA, 'location': 'cloud', 'session': 'c1'})
        with self.assertRaisesRegex(ValueError, 'installed roster'):
            teammate.set_session(path, 'beta', 'c2', 'github', canonical=str(path))

    def test_set_session_refuses_an_archived_chat_and_names_the_one_it_replaces(self):
        path = self.acks / 'dev_config.json'
        path.write_text(json.dumps({'ai': {'team': {'beta': {**BETA, 'location': 'cloud', 'session': 'old'}}}}),
                        encoding='utf-8')
        with patch.object(teammate.app, 'session_status', return_value={'archived_at': '2026-12-15'}), \
                self.assertRaisesRegex(ValueError, 'archived'):
            teammate.set_session(path, 'beta', 'stale', 'github')
        with patch.object(teammate.app, 'session_status', return_value={}), \
                patch.object(teammate.app, 'routes_naming', return_value=['automation of delta']), \
                self.assertRaisesRegex(ValueError, 'still send to old: automation of delta'):
            teammate.set_session(path, 'beta', 'new', 'github')
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['ai']['team']['beta']['session'], 'old')
        with patch.object(teammate.app, 'session_status', return_value={}), \
                patch.object(teammate.app, 'routes_naming', return_value=[]), \
                redirect_stdout(io.StringIO()) as out:
            teammate.set_session(path, 'beta', 'new', 'github')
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
        self.enterContext(patch.object(teammate.app, 'routes_naming', return_value=[]))
        self.enterContext(patch.dict(teammate.os.environ, {'COPILOT_AGENT_SESSION_ID': 'me'}))
        for reply, status, error in (('me', idle, 'yours only reads it'), ('delta', {'activity': {'status': 'busy'}},
                                                                            'is busy')):
            with patch.object(teammate.app, 'session_status', return_value=status), \
                    self.assertRaisesRegex(ValueError, error):
                teammate.set_session(path, 'beta', 'c1', 'github', reply=reply)
        with patch.object(teammate.app, 'session_status', return_value=idle), \
                patch.object(teammate, 'session_root', return_value=root), \
                patch.object(teammate.app, 'send_message', side_effect=send), redirect_stdout(io.StringIO()):
            teammate.set_session(path, 'beta', 'c1', 'github', reply='delta')
        self.assertIn('send exactly', sent[0])
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['ai']['team']['beta']['session'], 'c1')
        (root / 'delta' / 'events.jsonl').unlink()
        with patch.object(teammate.app, 'session_status', return_value=idle), \
                patch.object(teammate, 'session_root', return_value=root), \
                patch.object(teammate, 'PROBE_WAIT', timedelta(0)), \
                patch.object(teammate.app, 'send_message', return_value=subprocess.CompletedProcess([], 0)), \
                self.assertRaisesRegex(ValueError, 'did not answer'):
            teammate.set_session(path, 'beta', 'c2', 'github', reply='delta')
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
            self.assertEqual(teammate.main(ROSTER, ['ack', 'alfa'], '/work', [self.agents]), 0)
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
            teammate.main(ROSTER, ['ack', 'zed'], '/work', [self.agents])
        with self.assertRaisesRegex(ValueError, 'Team member alfa has no agent file alfa.agent.md'):
            teammate.ack('alfa', [self.agents / 'missing'])

    def test_presence_refuses_a_malformed_greeting_before_touching_any_session(self):
        with patch.object(teammate.app, 'github_command') as github, \
                self.assertRaisesRegex(ValueError, 'ai.teamGreeting must be'):
            teammate.main(ROSTER, ['presence', 'alfa', '--via', 'beta', '--switch'], '/work', [self.agents],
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
            teammate.main(ROSTER, ['check'], '/work', [self.agents], None, str, [str(registry), str(card)])
        self.assertEqual([line.strip() for line in out.getvalue().splitlines() if '.md:' in line], [
            "team.md: title 'Infra' (want 'Infra Engineer')",
            'card.md: no row for her'])
        card.write_text('| Name | Title | Session |\n|---|---|---|\n| Alfa | Infra Engineer | Infra (A) |\n',
                        encoding='utf-8')
        with redirect_stdout(io.StringIO()) as out:
            teammate.main(ROSTER, ['check'], '/work', [self.agents], None, str, [str(card)])
        self.assertIn("card.md: session 'Infra (A)' (want 'Infra Engineer (A)')", out.getvalue())
        card.write_text('| Name | Title | Session | Color |\n|---|---|---|---|\n'
                        '| Alfa | Infra Engineer | Infra Engineer (A) | \U0001F7E6 |\n', encoding='utf-8')
        with redirect_stdout(io.StringIO()) as out:
            teammate.main({**ROSTER, 'alfa': {**ALFA, 'color': '\U0001F7E5'}}, ['check'], '/work', [self.agents], None, str,
                      [str(card)])
        self.assertIn("card.md: color '\U0001F7E6' (want '\U0001F7E5')", out.getvalue())
        with self.assertRaisesRegex(ValueError, 'ai.teamTables file .*missing.md does not exist'):
            teammate.main(ROSTER, ['check'], '/work', [self.agents], None, str, [str(self.acks / 'missing.md')])
        with self.assertRaisesRegex(ValueError, 'ai.teamTables must be a list'):
            teammate.main(ROSTER, ['check'], '/work', [self.agents], None, str, 'team.md')

    def test_a_session_started_under_an_old_agent_name_drifts_until_recreated(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        events = root / 'alfa-new' / 'events.jsonl'
        events.parent.mkdir()
        events.write_text('{"__copilotSelectedAgentBuiltin": false, "type": "subagent.selected", "data": {"agentName": "Infra Engineer - Old"}}\nnot json\n'
                          '{"__copilotSelectedAgentBuiltin": false, "type": "subagent.selected", "data": {"agentName": "Infra Engineer - Alfa2"}}\n',
                          encoding='utf-8')
        with patch.object(teammate, 'session_root', return_value=root):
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
        with patch.object(teammate, 'session_root', return_value=root):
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
        with patch.object(teammate, 'session_root', return_value=root):
            self.assertFalse(any('agent name' in line for line in self.check()[1]))

    def test_auto_approve_active_schedules_and_an_agent_name_matching_the_session_name_are_required(self):
        beta = {'agent': 'beta', 'model': 'm', 'reasoning_effort': 'e', 'context_tier': 'default', 'auto_approve': 0,
               'remote_control_enabled': 0, 'is_running': 1, 'schedules': ['every 5m paused']}
        with patch.object(teammate.app, 'list_sessions', return_value=[{'id': 'beta-1', 'name': 'Beta'}]), \
                patch.object(teammate.app, 'settings', return_value={'beta-1': beta}), \
                patch.dict(self.STATUS, {'beta-1': 'busy'}):
            lines = self.check(roster={'beta': {**BETA, 'scheduled': True}})[1]
        self.assertEqual(lines[1:], ['  auto-approve off (want on)', '  no active schedule (want one)',
                                     "  agent file name 'Researcher - Beta' (want her session name 'Beta')"])
        with patch.object(teammate.app, 'list_sessions', return_value=[{'id': 'beta-1', 'name': 'Beta'}]), \
                patch.object(teammate.app, 'settings', return_value={'beta-1': {**beta, 'mode': 'autopilot'}}), \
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

    def test_an_occasional_members_missing_session_is_normal_and_never_repaired(self):
        roster = {'beta': {**BETA, 'occasional': True}}
        with patch.object(teammate.app, 'list_sessions', return_value=[]):
            self.assertEqual(self.check(roster=roster), (0, ['beta  offline (occasional)']))
        # Her session from a machine now off is never resumed, unlike any other member's offline session.
        rows = [{'id': 'beta-1', 'name': 'Beta', 'created_at': '1'}]
        settings = {'beta-1': {**self.ALFA, 'agent': 'beta', 'context_tier': 'default'}}
        team = teammate.members(roster, [self.agents], ['beta'])
        with patch.object(teammate.app, 'list_sessions', return_value=rows), \
                patch.object(teammate.app, 'settings', return_value=settings), \
                patch.dict(self.STATUS, {'beta-1': 'offline'}), \
                patch.object(teammate.session_runtime, 'repair', return_value=0) as repair, \
                patch.object(teammate.session_runtime, 'credentials', return_value=0), \
                patch.object(teammate.session_runtime, 'app_up'), redirect_stdout(io.StringIO()):
            teammate.check(team, False, '/work', [self.agents], repair=True)
        self.assertEqual(repair.call_args.args[1], {})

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
        with patch.object(teammate.app, 'settings', side_effect=ValueError('Could not copy data.db: [Errno 13]')):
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
        with patch.object(teammate.app, 'settings', return_value=settings):
            self.check('--archive-stale')
        with patch.dict(self.STATUS, {'alfa-old': 'unknown'}):
            self.check('--archive-stale')
        self.archive.assert_not_called()
        # With no busy or waiting session, the one whose automation is active is hers, not the newest.
        unscheduled = {**self.SETTINGS['alfa-new'], 'schedules': []}
        with patch.dict(self.SETTINGS, {'alfa-old': scheduled, 'alfa-new': unscheduled}), \
                patch.dict(self.STATUS, {'alfa-new': 'idle', 'alfa-run': 'idle'}):
            self.assertTrue(self.check()[1][0].startswith('alfa  ok  alfa-old  idle'))


if __name__ == '__main__':
    unittest.main()

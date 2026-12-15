"""Tests for the ai.team roster: launch specs, app session checks, and stats, with no Copilot sessions started."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import ai
import team

ALPHA = {'contextTier': 'long_context', 'kickoff': 'Hi Alpha; say "hi" and continue.'}
MIKE = {'contextTier': 'default', 'kickoff': 'Hi Mike.'}
ROSTER = {'alpha': ALPHA, 'mike': MIKE}
AGENTS = {'alpha': '---\nname: Infra Engineer - Alpha\ndescription: >\n  Builds: tools.\nmodel: claude-opus-5.5\n'
                  'reasoning-effort: high\n---\nmodel: not front matter\n',
          'mike': '---\nname: Researcher - Mike\n---\n'}


class TestTeam(unittest.TestCase):
    def setUp(self):
        self.agents = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for member, text in AGENTS.items():
            (self.agents / f'{member}.agent.md').write_text(text, encoding='utf-8')

    def main(self, *arguments, roster=None):
        with redirect_stdout(io.StringIO()) as out:
            status = team.main(roster or ROSTER, list(arguments), '/work', [self.agents / 'missing', self.agents])
        return status, out.getvalue()

    def test_roster_needs_exactly_the_text_member_fields(self):
        for spec in ({'contextTier': 'default'}, {**ALPHA, 'model': 'x'}, {**ALPHA, 'kickoff': ''},
                     {**ALPHA, 'kickoff': 5}, {**ALPHA, 'scheduled': 'yes'}, {**ALPHA, 'onCall': 1},
                     {**ALPHA, 'mode': 'fleet'}):
            with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, 'ai.team must map'):
                ai.provider_name({'ai': {'team': {'alpha': spec}}})
        self.assertEqual(ai.provider_name({'ai': {'team': {'alpha': {**ALPHA, 'onCall': True}, 'mike': {**MIKE, 'scheduled': True}}}}),
                         'ghcopilot')

    def test_every_member_needs_an_agent_file(self):
        with self.assertRaisesRegex(ValueError, 'Team member zed needs an agent file'):
            self.main('specs', roster={**ROSTER, 'zed': MIKE})

    def test_specs_take_name_model_and_effort_from_the_agent_front_matter(self):
        status, out = self.main('specs', '--json')
        self.assertEqual((status, json.loads(out)), (0, [
            {'id': 'alpha', 'name': 'Alpha', 'title': 'Infra Engineer', 'sessionName': 'Infra Engineer (A)',
             'agent': 'Infra Engineer - Alpha', 'model': 'claude-opus-5.5', 'reasoningEffort': 'high', **ALPHA},
            {'id': 'mike', 'name': 'Mike', 'title': 'Researcher', 'sessionName': 'Researcher (S)',
             'agent': 'Researcher - Mike', 'model': None, 'reasoningEffort': None, **MIKE}]))
        self.assertEqual(self.main('specs')[1].splitlines()[1], 'mike  Researcher - Mike  -  -  default')

    def test_only_stats_reads_work_lists_so_a_malformed_config_cannot_break_specs(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(team.main(ROSTER, ['specs'], '/work', [self.agents], ['work.txt'], str), 0)
        with self.assertRaisesRegex(ValueError, 'workLists must map'):
            team.main(ROSTER, ['stats'], '/work', [self.agents], ['work.txt'], str)


class TestTeamCheck(unittest.TestCase):
    ROWS = [{'id': 'alpha-child', 'name': 'Alpha', 'created_at': '0', 'path': '/work', 'creator_session_id': 'p'},
            {'id': 'alpha-old', 'name': 'Alpha', 'created_at': '1', 'path': '/work'},
            {'id': 'chat-1', 'title': 'User chat', 'created_at': '1'},
            {'id': 'mike-named', 'name': 'Researcher - Mike', 'created_at': '1'},
            {'id': 'alpha-run', 'name': 'Infra Engineer - Alpha', 'created_at': '2'},
            {'id': 'alpha-new', 'name': 'Infra Engineer', 'created_at': '3'}]
    ALPHA = {'agent': 'alpha', 'model': 'claude-opus-5.5', 'reasoning_effort': 'high', 'context_tier': 'long_context',
            'auto_approve': 1, 'remote_control_enabled': 1, 'schedules': []}
    # The live session alpha-new reads is_running 0 in the database; only the app's activity says it is busy.
    SETTINGS = {'alpha-child': {**ALPHA, 'is_running': 0}, 'alpha-old': {**ALPHA, 'is_running': 1},
                'alpha-run': {**ALPHA, 'is_running': 1},
                'alpha-new': {**ALPHA, 'model': 'gpt', 'remote_control_enabled': 0, 'is_running': 0,
                             'schedules': ['every 5m']},
                'chat-1': {'agent': None, 'is_running': 0}, 'mike-named': {'agent': None, 'is_running': 0}}
    STATUS = {'alpha-child': 'idle', 'alpha-old': 'idle', 'alpha-run': 'waiting', 'alpha-new': 'busy', 'chat-1': 'idle',
              'mike-named': 'idle'}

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
        with redirect_stdout(io.StringIO()):
            for member in ROSTER:
                team.ack(member, [self.agents])

    def check(self, *flags, roster=ROSTER):
        with redirect_stdout(io.StringIO()) as out:
            status = team.main(roster, ['check', *flags], '/work', [self.agents])
        return status, out.getvalue().splitlines()

    def test_a_cloud_member_needs_a_cloud_host_and_no_remote_control(self):
        spec = {'model': None, 'reasoningEffort': None, 'contextTier': None, 'location': 'cloud'}
        local = {'agent': 'cloud', 'remote_control_enabled': 0, 'execution_location': 'local'}
        # The value data.db stored for a GitHub sandbox chat (ae57455e, 12-15).
        hosted = {**local, 'execution_location': '{"kind":"remote","host_id":"aa8d0d0f-9ea8-47de-b1cf-6c8f380ec107"}'}
        for row in (local, {**local, 'execution_location': '{"kind":"local","host_id":"remote"}'}):
            self.assertEqual(team._drift('cloud', spec, row), ['runs locally (want cloud)'])  # pylint: disable=protected-access
        self.assertEqual(team._drift('cloud', spec, hosted), [])  # pylint: disable=protected-access
        del spec['location']
        self.assertEqual(team._drift('cloud', spec, hosted),  # pylint: disable=protected-access
                         ['runs on a cloud host (want local)', 'remote control off (want on)'])
        with self.assertRaisesRegex(ValueError, 'location'):
            team.roster({'alpha': {**ALPHA, 'location': 'moon'}})

    def test_a_cloud_member_is_found_by_her_pinned_chat_not_an_agent(self):
        team_ = {'alpha': {}, 'cloud': {'location': 'cloud', 'session': 'c1'}}
        self.assertEqual(team._owner({'id': 'c1', 'agent': None}, team_), 'cloud')  # pylint: disable=protected-access
        self.assertEqual(team._owner({'id': 'a1', 'agent': 'alpha'}, team_), 'alpha')  # pylint: disable=protected-access
        for spec in ({**ALPHA, 'location': 'cloud'}, {**ALPHA, 'session': 'c1'},
                     {**ALPHA, 'location': 'cloud', 'session': ''}):
            with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, 'cloud needs its session ID'):
                team.roster({'alpha': spec})
        spec = {'model': 'opus', 'reasoningEffort': 'high', 'contextTier': 'default', 'location': 'cloud'}
        chat = {'agent': None, 'model': 'opus', 'reasoning_effort': 'high', 'context_tier': None,
                'execution_location': '{"kind":"remote","host_id":"h"}', 'remote_control_enabled': 0}
        self.assertEqual(team._drift('cloud', spec, chat), [])  # pylint: disable=protected-access

    def test_kickoff_carries_her_profile_and_live_session_ids(self):
        roster = {**ROSTER, 'mike': {**MIKE, 'kickoff': 'Reach Alpha at {session:alpha}.'}}
        found = {'alpha': {'id': 'alpha-live'}}
        with patch.object(team, 'newest_sessions', return_value=found), \
                patch.object(team.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run, \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(team.kickoff('mike', roster, [self.agents], 'github'), 0)
        self.assertEqual(out.getvalue(), '\n\nReach Alpha at alpha-live.\n')
        if os.name == 'nt':
            self.assertTrue(run.call_args.kwargs['input'].startswith('\ufeff'.encode('utf-16-le')))
            with patch.object(team, 'newest_sessions', return_value=found), \
                    patch.object(team.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1)), \
                    redirect_stdout(io.StringIO()) as out:
                self.assertEqual(team.kickoff('mike', roster, [self.agents], 'github'), 0)
            self.assertIn('clipboard is unavailable', out.getvalue())
        with patch.object(team, 'newest_sessions', return_value=found), \
                patch.object(team.app_bridge, 'send_message',
                             return_value=subprocess.CompletedProcess([], 0)) as send, \
                redirect_stdout(io.StringIO()):
            self.assertEqual(team.kickoff('mike', roster, [self.agents], 'github', send='chat-9'), 0)
        self.assertEqual(send.call_args.args[1:], ('chat-9', '\n\nReach Alpha at alpha-live.'))
        with patch.object(team, 'newest_sessions', return_value={'alpha': None}), \
                self.assertRaisesRegex(ValueError, 'No app session for alpha'):
            team.kickoff('mike', roster, [self.agents], 'github')

    def test_set_session_pins_a_confirmed_chat_in_the_roster_file(self):
        path = self.acks / 'dev_config.json'
        path.write_text(json.dumps({'ai': {'team': {'mike': dict(MIKE)}}}), encoding='utf-8')
        with patch.object(team.app_bridge, 'session_status', side_effect=ValueError('no such chat')), \
                self.assertRaisesRegex(ValueError, 'no such chat'):
            team.set_session(path, 'mike', 'c1', 'github')
        self.assertNotIn('session', path.read_text(encoding='utf-8'))
        with patch.object(team.app_bridge, 'session_status', return_value={}), redirect_stdout(io.StringIO()):
            team.set_session(path, 'mike', 'c1', 'github')
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['ai']['team']['mike'],
                         {**MIKE, 'location': 'cloud', 'session': 'c1'})
        with self.assertRaisesRegex(ValueError, 'installed roster'):
            team.set_session(path, 'mike', 'c2', 'github', canonical=str(path))

    def test_set_session_refuses_an_archived_chat_and_names_the_one_it_replaces(self):
        path = self.acks / 'dev_config.json'
        path.write_text(json.dumps({'ai': {'team': {'mike': {**MIKE, 'location': 'cloud', 'session': 'old'}}}}),
                        encoding='utf-8')
        with patch.object(team.app_bridge, 'session_status', return_value={'archived_at': '2026-12-15'}), \
                self.assertRaisesRegex(ValueError, 'archived'):
            team.set_session(path, 'mike', 'stale', 'github')
        with patch.object(team.app_bridge, 'session_status', return_value={}), \
                patch.object(team.app_bridge, 'routes_naming', return_value=['automation of lima']), \
                self.assertRaisesRegex(ValueError, 'still send to old: automation of lima'):
            team.set_session(path, 'mike', 'new', 'github')
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['ai']['team']['mike']['session'], 'old')
        with patch.object(team.app_bridge, 'session_status', return_value={}), \
                patch.object(team.app_bridge, 'routes_naming', return_value=[]), \
                redirect_stdout(io.StringIO()) as out:
            team.set_session(path, 'mike', 'new', 'github')
        self.assertIn('it replaces old', out.getvalue())
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['ai']['team']['mike']['session'], 'new')

    def test_set_session_with_a_probe_pins_only_after_the_nonce_comes_back(self):
        path = self.acks / 'dev_config.json'
        path.write_text(json.dumps({'ai': {'team': {'mike': dict(MIKE)}}}), encoding='utf-8')
        root = self.acks / 'sessions'
        (root / 'lima').mkdir(parents=True)
        sent = []

        def send(github, session, text):
            sent.append(text)
            nonce = text.split('"')[1]
            event = {'type': 'user.message', 'data': {'content': f'{nonce}', 'source': 'agent-cloud'}}
            (root / 'lima' / 'events.jsonl').write_text(json.dumps(event) + '\n', encoding='utf-8')
            return subprocess.CompletedProcess([], 0)
        idle = {'activity': {'status': 'idle'}}
        self.enterContext(patch.object(team.app_bridge, 'routes_naming', return_value=[]))
        self.enterContext(patch.dict(team.os.environ, {'COPILOT_AGENT_SESSION_ID': 'me'}))
        for reply, status, error in (('me', idle, 'yours only reads it'), ('lima', {'activity': {'status': 'busy'}},
                                                                            'is busy')):
            with patch.object(team.app_bridge, 'session_status', return_value=status), \
                    self.assertRaisesRegex(ValueError, error):
                team.set_session(path, 'mike', 'c1', 'github', reply=reply)
        with patch.object(team.app_bridge, 'session_status', return_value=idle), \
                patch.object(team, 'session_root', return_value=root), \
                patch.object(team.app_bridge, 'send_message', side_effect=send), redirect_stdout(io.StringIO()):
            team.set_session(path, 'mike', 'c1', 'github', reply='lima')
        self.assertIn('send exactly', sent[0])
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['ai']['team']['mike']['session'], 'c1')
        (root / 'lima' / 'events.jsonl').unlink()
        with patch.object(team.app_bridge, 'session_status', return_value=idle), \
                patch.object(team, 'session_root', return_value=root), \
                patch.object(team, 'PROBE_WAIT', timedelta(0)), \
                patch.object(team.app_bridge, 'send_message', return_value=subprocess.CompletedProcess([], 0)), \
                self.assertRaisesRegex(ValueError, 'did not answer'):
            team.set_session(path, 'mike', 'c2', 'github', reply='lima')
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['ai']['team']['mike']['session'], 'c1')

    def test_drift_shows_until_her_ack_matches_the_current_agent_file(self):
        def drift(lines):
            return [line.strip() for line in lines if 'agent file' in line]
        # setUp acknowledged every member's current file: no drift.
        self.assertEqual(drift(self.check()[1]), [])
        agent = self.agents / 'alpha.agent.md'
        agent.write_text(agent.read_text(encoding='utf-8') + 'A new rule.\n', encoding='utf-8')
        self.assertEqual(len(drift(self.check()[1])), 1)
        self.assertIn('changed since her ack', drift(self.check()[1])[0])
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(team.main(ROSTER, ['ack', 'alpha'], '/work', [self.agents]), 0)
        self.assertIn('alpha acknowledged alpha.agent.md', out.getvalue())
        self.assertEqual(drift(self.check()[1]), [])
        # A missing or unreadable ack is never taken as acknowledged.
        for text in (None, 'not json', '{"content": "x", "at": 5}'):
            with self.subTest(text=text):
                record = self.acks / 'alpha.json'
                record.unlink(missing_ok=True)
                if text:
                    record.write_text(text, encoding='utf-8')
                self.assertIn('not acknowledged', drift(self.check()[1])[0])
        with self.assertRaisesRegex(ValueError, 'Unknown team member zed'):
            team.main(ROSTER, ['ack', 'zed'], '/work', [self.agents])
        with self.assertRaisesRegex(ValueError, 'Team member alpha has no agent file alpha.agent.md'):
            team.ack('alpha', [self.agents / 'missing'])

    def test_presence_refuses_a_malformed_greeting_before_touching_any_session(self):
        with patch.object(team.app_bridge, 'github_command') as github, \
                self.assertRaisesRegex(ValueError, 'ai.teamGreeting must be'):
            team.main(ROSTER, ['presence', 'alpha', '--via', 'mike', '--switch'], '/work', [self.agents],
                      greeting={'message': ' '})
        github.assert_not_called()

    def test_team_tables_must_match_the_agent_files_and_roster(self):
        registry, card = self.acks / 'team.md', self.acks / 'card.md'
        registry.write_text('Intro\n\n| Id | Name | Title |\n| --- | --- | --- |\n'
                            '| `alpha` | Alpha (she/her) | Infra |\n| `mike` | Mike | Researcher |\n\n'
                            '| Task | Command |\n| --- | --- |\n| Name | Title |\n', encoding='utf-8')
        card.write_text('| Name | Title | Session |\n|---|---|---|\n| Alpha | Infra Engineer | Infra (A) |\n',
                        encoding='utf-8')
        with redirect_stdout(io.StringIO()) as out:
            team.main(ROSTER, ['check'], '/work', [self.agents], None, str, [str(registry), str(card)])
        self.assertEqual([line.strip() for line in out.getvalue().splitlines() if '.md:' in line], [
            "team.md: title 'Infra' (want 'Infra Engineer')",
            'card.md: no row for her'])
        card.write_text('| Name | Title | Session |\n|---|---|---|\n| Alpha | Infra Engineer | Infra (A) |\n',
                        encoding='utf-8')
        with redirect_stdout(io.StringIO()) as out:
            team.main(ROSTER, ['check'], '/work', [self.agents], None, str, [str(card)])
        self.assertIn("card.md: session 'Infra (A)' (want 'Infra Engineer (A)')", out.getvalue())
        with self.assertRaisesRegex(ValueError, 'ai.teamTables file .*missing.md does not exist'):
            team.main(ROSTER, ['check'], '/work', [self.agents], None, str, [str(self.acks / 'missing.md')])
        with self.assertRaisesRegex(ValueError, 'ai.teamTables must be a list'):
            team.main(ROSTER, ['check'], '/work', [self.agents], None, str, 'team.md')

    def test_a_session_started_under_an_old_agent_name_drifts_until_recreated(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        events = root / 'alpha-new' / 'events.jsonl'
        events.parent.mkdir()
        events.write_text('{"type": "subagent.selected", "data": {"agentName": "Infra Engineer - Old"}}\nnot json\n'
                          '{"type": "subagent.selected", "data": {"agentName": "Infra Engineer - Alex2"}}\n',
                          encoding='utf-8')
        with patch.object(team, 'session_root', return_value=root):
            lines = self.check()[1]
            self.assertIn("  agent name 'Infra Engineer - Alex2' (want 'Infra Engineer - Alpha'; recreate her session)",
                          lines)
            events.write_text('{"type": "subagent.selected", "data": {"agentName": "Infra Engineer - Alpha"}}\n',
                              encoding='utf-8')
            self.assertFalse(any('agent name' in line for line in self.check()[1]))

    def test_auto_approve_and_active_schedules_are_required_and_any_session_name_is_fine(self):
        mike = {'agent': 'mike', 'model': 'm', 'reasoning_effort': 'e', 'context_tier': 'default', 'auto_approve': 0,
               'remote_control_enabled': 1, 'is_running': 1, 'schedules': ['every 5m paused']}
        with patch.object(team.app_bridge, 'list_sessions', return_value=[{'id': 'mike-1', 'name': 'Mike'}]), \
                patch.object(team.app_bridge, 'settings', return_value={'mike-1': mike}), \
                patch.dict(self.STATUS, {'mike-1': 'busy'}):
            lines = self.check(roster={'mike': {**MIKE, 'scheduled': True}})[1]
        self.assertEqual(lines[1:], ['  auto-approve off (want on)', '  no active schedule (want one)'])
        with patch.object(team.app_bridge, 'list_sessions', return_value=[{'id': 'mike-1', 'name': 'Mike'}]), \
                patch.object(team.app_bridge, 'settings', return_value={'mike-1': {**mike, 'mode': 'autopilot'}}), \
                patch.dict(self.STATUS, {'mike-1': 'busy'}):
            lines = self.check(roster={'mike': {**MIKE, 'mode': 'interactive'}})[1]
        self.assertIn('  mode autopilot (want interactive)', lines)

    def test_reports_drift_missing_members_and_extra_sessions(self):
        self.assertEqual(self.check(), (1, [
            'alpha  drift  alpha-new  busy  gpt  high  long_context  auto-approve on  remote off  schedule every 5m  '
            'Infra Engineer',
            '  model gpt (want claude-opus-5.5)',
            '  remote control off (want on)',
            'mike  missing',  # a session named for her is not hers unless it runs her agent
            'extra  chat-1  idle  User chat',
            'extra  mike-named  idle  Researcher - Mike',
            'stale  alpha-child  idle  Alpha',
            'stale  alpha-old  idle  Alpha',
            'stale  alpha-run  waiting  Infra Engineer - Alpha']))
        self.archive.assert_not_called()

    def test_archive_stale_archives_only_members_idle_uncreated_extra_sessions(self):
        lines = self.check('--archive-stale')[1]
        self.assertIn('archived  alpha-old  idle  Alpha', lines)
        self.assertIn('stale  alpha-child  idle  Alpha', lines)
        self.assertIn('stale  alpha-run  waiting  Infra Engineer - Alpha', lines)
        self.archive.assert_called_once_with('github', 'alpha-old')

    def test_a_session_with_an_active_automation_is_kept_and_preferred(self):
        scheduled = {**self.SETTINGS['alpha-old'], 'schedules': ['every 5m']}
        with patch.dict(self.SETTINGS, {'alpha-old': scheduled}):
            lines = self.check('--archive-stale')[1]
        self.assertIn('stale  alpha-old  idle  Alpha', lines)
        self.archive.assert_not_called()
        # Unknown automations or activity never allow an archive.
        settings = {key: value for key, value in self.SETTINGS.items() if key != 'alpha-old'}
        with patch.object(team.app_bridge, 'settings', return_value=settings):
            self.check('--archive-stale')
        with patch.dict(self.STATUS, {'alpha-old': 'unknown'}):
            self.check('--archive-stale')
        self.archive.assert_not_called()
        # With no busy or waiting session, the one whose automation is active is hers, not the newest.
        unscheduled = {**self.SETTINGS['alpha-new'], 'schedules': []}
        with patch.dict(self.SETTINGS, {'alpha-old': scheduled, 'alpha-new': unscheduled}), \
                patch.dict(self.STATUS, {'alpha-new': 'idle', 'alpha-run': 'idle'}):
            self.assertTrue(self.check()[1][0].startswith('alpha  ok  alpha-old  idle'))


class TestTeamStats(unittest.TestCase):
    TEAM = {'alpha': {'agent': 'Infra Engineer - Alpha', 'name': 'Alpha'},
            'mike': {'agent': 'ES Researcher - Mike', 'name': 'Mike'}}
    NOW = datetime(2026, 12, 14, 11, 0, tzinfo=timezone.utc)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def session(self, name, agent, *turns, open_at=None):
        """Write a session's events: (start, end) minutes past 10:00 per turn, plus a turn left open."""
        events = [{'type': 'subagent.selected', 'data': {'agentName': agent}}]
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

    def test_busy_is_the_union_of_turns_across_a_members_sessions(self):
        self.session('a1', 'Infra Engineer - Alpha', (0, 10), (30, 40))
        self.session('a2', 'Infra Engineer - Alpha', (5, 15))
        self.session('s1', 'Researcher - Mike', (20, 25), open_at=50)  # retitled agent, turn still open
        self.session('x1', 'Someone Else', (0, 60))
        lines = self.lines()
        # The window starts at the team's first turn (10:00): Alpha is busy 10:00-10:15 and 10:30-10:40.
        self.assertEqual(lines['Team'], 'Team stats 12-14 '
                         f"{(self.NOW - timedelta(hours=1)).astimezone():%H:%M}-{self.NOW.astimezone():%H:%M}"
                         ' (1h00m), from Copilot session turn events')
        self.assertEqual(lines['alpha'], 'alpha busy 25m idle 35m 42% longest idle 20m idle >10m 2 idle now 20m')
        # Mike's open turn ends at the file's last write (10:55): idle 20m before, 25m between, 5m now.
        self.assertEqual(lines['mike'], 'mike busy 10m idle 50m 17% longest idle 25m idle >10m 2 idle now 5m')
        self.assertEqual(lines['team'], 'team busy 35m idle 1h25m 29%')

    def test_owners_show_who_has_a_job_and_who_is_idle_without_one(self):
        self.session('a1', 'Infra Engineer - Alpha', (0, 10))
        self.session('s1', 'ES Researcher - Mike', (0, 10))
        lines = self.lines({'mike': ['some-job']})
        self.assertTrue(lines['alpha'].endswith('idle now 50m job no'))
        self.assertTrue(lines['mike'].endswith('job yes'))
        self.assertEqual(lines['idle'], 'idle in turn history with no job in flight '
                         '(confirm live with ai team check): alpha')
        # A scheduled member, woken by her automation, or an on-call one, waiting for someone, is never flagged.
        for flag in ('scheduled', 'onCall'):
            exempt = {**self.TEAM, 'alpha': {**self.TEAM['alpha'], flag: True}}
            self.assertNotIn('idle', self.lines({'mike': ['some-job']}, exempt))
        # With a work list unread, a member without a known job may own one there: unknown, not flagged.
        lines = self.lines({'mike': ['some-job']}, unread=['ledger.txt'])
        self.assertTrue(lines['alpha'].endswith('idle now 50m job ?'))
        self.assertTrue(lines['mike'].endswith('job yes'))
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


if __name__ == '__main__':
    unittest.main()

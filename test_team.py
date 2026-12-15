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

ALEX = {'contextTier': 'long_context', 'kickoff': 'Hi Alex; say "hi" and continue.'}
SAM = {'contextTier': 'default', 'kickoff': 'Hi Sam.'}
ROSTER = {'alex': ALEX, 'sam': SAM}
AGENTS = {'alex': '---\nname: Infra Engineer - Alex\ndescription: >\n  Builds: tools.\nmodel: claude-opus-5.5\n'
                  'reasoning-effort: high\n---\nmodel: not front matter\n',
          'sam': '---\nname: Researcher - Sam\n---\n'}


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
        for spec in ({'contextTier': 'default'}, {**ALEX, 'model': 'x'}, {**ALEX, 'kickoff': ''},
                     {**ALEX, 'kickoff': 5}, {**ALEX, 'scheduled': 'yes'}, {**ALEX, 'onCall': 1},
                     {**ALEX, 'mode': 'fleet'}):
            with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, 'ai.team must map'):
                ai.provider_name({'ai': {'team': {'alex': spec}}})
        self.assertEqual(ai.provider_name({'ai': {'team': {'alex': {**ALEX, 'onCall': True}, 'sam': {**SAM, 'scheduled': True}}}}),
                         'ghcopilot')

    def test_every_member_needs_an_agent_file(self):
        with self.assertRaisesRegex(ValueError, 'Team member zed needs an agent file'):
            self.main('specs', roster={**ROSTER, 'zed': SAM})

    def test_specs_take_name_model_and_effort_from_the_agent_front_matter(self):
        status, out = self.main('specs', '--json')
        self.assertEqual((status, json.loads(out)), (0, [
            {'id': 'alex', 'name': 'Alex', 'title': 'Infra Engineer', 'sessionName': 'Infra Engineer (A)',
             'agent': 'Infra Engineer - Alex', 'model': 'claude-opus-5.5', 'reasoningEffort': 'high', **ALEX},
            {'id': 'sam', 'name': 'Sam', 'title': 'Researcher', 'sessionName': 'Researcher (S)',
             'agent': 'Researcher - Sam', 'model': None, 'reasoningEffort': None, **SAM}]))
        self.assertEqual(self.main('specs')[1].splitlines()[1], 'sam  Researcher - Sam  -  -  default')

    def test_only_stats_reads_work_lists_so_a_malformed_config_cannot_break_specs(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(team.main(ROSTER, ['specs'], '/work', [self.agents], ['work.txt'], str), 0)
        with self.assertRaisesRegex(ValueError, 'workLists must map'):
            team.main(ROSTER, ['stats'], '/work', [self.agents], ['work.txt'], str)


class TestTeamCheck(unittest.TestCase):
    ROWS = [{'id': 'alex-child', 'name': 'Alex', 'created_at': '0', 'path': '/work', 'creator_session_id': 'p'},
            {'id': 'alex-old', 'name': 'Alex', 'created_at': '1', 'path': '/work'},
            {'id': 'chat-1', 'title': 'James chat', 'created_at': '1'},
            {'id': 'sam-named', 'name': 'Researcher - Sam', 'created_at': '1'},
            {'id': 'alex-run', 'name': 'Infra Engineer - Alex', 'created_at': '2'},
            {'id': 'alex-new', 'name': 'Infra Engineer', 'created_at': '3'}]
    ALEX = {'agent': 'alex', 'model': 'claude-opus-5.5', 'reasoning_effort': 'high', 'context_tier': 'long_context',
            'auto_approve': 1, 'remote_control_enabled': 1, 'schedules': []}
    # The live session alex-new reads is_running 0 in the database; only the app's activity says it is busy.
    SETTINGS = {'alex-child': {**ALEX, 'is_running': 0}, 'alex-old': {**ALEX, 'is_running': 1},
                'alex-run': {**ALEX, 'is_running': 1},
                'alex-new': {**ALEX, 'model': 'gpt', 'remote_control_enabled': 0, 'is_running': 0,
                             'schedules': ['every 5m']},
                'chat-1': {'agent': None, 'is_running': 0}, 'sam-named': {'agent': None, 'is_running': 0}}
    STATUS = {'alex-child': 'idle', 'alex-old': 'idle', 'alex-run': 'waiting', 'alex-new': 'busy', 'chat-1': 'idle',
              'sam-named': 'idle'}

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
            team.roster({'alex': {**ALEX, 'location': 'moon'}})

    def test_a_cloud_member_is_found_by_her_pinned_chat_not_an_agent(self):
        team_ = {'alex': {}, 'cloud': {'location': 'cloud', 'session': 'c1'}}
        self.assertEqual(team._owner({'id': 'c1', 'agent': None}, team_), 'cloud')  # pylint: disable=protected-access
        self.assertEqual(team._owner({'id': 'a1', 'agent': 'alex'}, team_), 'alex')  # pylint: disable=protected-access
        for spec in ({**ALEX, 'location': 'cloud'}, {**ALEX, 'session': 'c1'},
                     {**ALEX, 'location': 'cloud', 'session': ''}):
            with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, 'cloud needs its session ID'):
                team.roster({'alex': spec})
        spec = {'model': 'opus', 'reasoningEffort': 'high', 'contextTier': 'default', 'location': 'cloud'}
        chat = {'agent': None, 'model': 'opus', 'reasoning_effort': 'high', 'context_tier': None,
                'execution_location': '{"kind":"remote","host_id":"h"}', 'remote_control_enabled': 0}
        self.assertEqual(team._drift('cloud', spec, chat), [])  # pylint: disable=protected-access

    def test_kickoff_carries_her_profile_and_live_session_ids(self):
        roster = {**ROSTER, 'sam': {**SAM, 'kickoff': 'Reach Alex at {session:alex}.'}}
        found = {'alex': {'id': 'alex-live'}}
        with patch.object(team, 'newest_sessions', return_value=found), \
                patch.object(team.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run, \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(team.kickoff('sam', roster, [self.agents], 'github'), 0)
        self.assertEqual(out.getvalue(), '\n\nReach Alex at alex-live.\n')
        if os.name == 'nt':
            self.assertTrue(run.call_args.kwargs['input'].startswith('\ufeff'.encode('utf-16-le')))
            with patch.object(team, 'newest_sessions', return_value=found), \
                    patch.object(team.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1)), \
                    redirect_stdout(io.StringIO()) as out:
                self.assertEqual(team.kickoff('sam', roster, [self.agents], 'github'), 0)
            self.assertIn('clipboard is unavailable', out.getvalue())
        with patch.object(team, 'newest_sessions', return_value=found), \
                patch.object(team.app_bridge, 'send_message',
                             return_value=subprocess.CompletedProcess([], 0)) as send, \
                redirect_stdout(io.StringIO()):
            self.assertEqual(team.kickoff('sam', roster, [self.agents], 'github', send='chat-9'), 0)
        self.assertEqual(send.call_args.args[1:], ('chat-9', '\n\nReach Alex at alex-live.'))
        with patch.object(team, 'newest_sessions', return_value={'alex': None}), \
                self.assertRaisesRegex(ValueError, 'No app session for alex'):
            team.kickoff('sam', roster, [self.agents], 'github')

    def test_set_session_pins_a_confirmed_chat_in_the_roster_file(self):
        path = self.acks / 'dev_config.json'
        path.write_text(json.dumps({'ai': {'team': {'sam': dict(SAM)}}}), encoding='utf-8')
        with patch.object(team.app_bridge, 'session_status', side_effect=ValueError('no such chat')), \
                self.assertRaisesRegex(ValueError, 'no such chat'):
            team.set_session(path, 'sam', 'c1', 'github')
        self.assertNotIn('session', path.read_text(encoding='utf-8'))
        with patch.object(team.app_bridge, 'session_status', return_value={}), redirect_stdout(io.StringIO()):
            team.set_session(path, 'sam', 'c1', 'github')
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['ai']['team']['sam'],
                         {**SAM, 'location': 'cloud', 'session': 'c1'})
        with self.assertRaisesRegex(ValueError, 'installed roster'):
            team.set_session(path, 'sam', 'c2', 'github', canonical=str(path))

    def test_set_session_refuses_an_archived_chat_and_names_the_one_it_replaces(self):
        path = self.acks / 'dev_config.json'
        path.write_text(json.dumps({'ai': {'team': {'sam': {**SAM, 'location': 'cloud', 'session': 'old'}}}}),
                        encoding='utf-8')
        with patch.object(team.app_bridge, 'session_status', return_value={'archived_at': '2026-12-15'}), \
                self.assertRaisesRegex(ValueError, 'archived'):
            team.set_session(path, 'sam', 'stale', 'github')
        with patch.object(team.app_bridge, 'session_status', return_value={}), \
                patch.object(team.app_bridge, 'routes_naming', return_value=['automation of lenora']), \
                self.assertRaisesRegex(ValueError, 'still send to old: automation of lenora'):
            team.set_session(path, 'sam', 'new', 'github')
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['ai']['team']['sam']['session'], 'old')
        with patch.object(team.app_bridge, 'session_status', return_value={}), \
                patch.object(team.app_bridge, 'routes_naming', return_value=[]), \
                redirect_stdout(io.StringIO()) as out:
            team.set_session(path, 'sam', 'new', 'github')
        self.assertIn('it replaces old', out.getvalue())
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['ai']['team']['sam']['session'], 'new')

    def test_set_session_with_a_probe_pins_only_after_the_nonce_comes_back(self):
        path = self.acks / 'dev_config.json'
        path.write_text(json.dumps({'ai': {'team': {'sam': dict(SAM)}}}), encoding='utf-8')
        root = self.acks / 'sessions'
        (root / 'lenora').mkdir(parents=True)
        sent = []

        def send(github, session, text):
            sent.append(text)
            nonce = text.split('"')[1]
            event = {'type': 'user.message', 'data': {'content': f'{nonce}', 'source': 'agent-cloud'}}
            (root / 'lenora' / 'events.jsonl').write_text(json.dumps(event) + '\n', encoding='utf-8')
            return subprocess.CompletedProcess([], 0)
        idle = {'activity': {'status': 'idle'}}
        self.enterContext(patch.object(team.app_bridge, 'routes_naming', return_value=[]))
        self.enterContext(patch.dict(team.os.environ, {'COPILOT_AGENT_SESSION_ID': 'me'}))
        for reply, status, error in (('me', idle, 'yours only reads it'), ('lenora', {'activity': {'status': 'busy'}},
                                                                            'is busy')):
            with patch.object(team.app_bridge, 'session_status', return_value=status), \
                    self.assertRaisesRegex(ValueError, error):
                team.set_session(path, 'sam', 'c1', 'github', reply=reply)
        with patch.object(team.app_bridge, 'session_status', return_value=idle), \
                patch.object(team, 'session_root', return_value=root), \
                patch.object(team.app_bridge, 'send_message', side_effect=send), redirect_stdout(io.StringIO()):
            team.set_session(path, 'sam', 'c1', 'github', reply='lenora')
        self.assertIn('send exactly', sent[0])
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['ai']['team']['sam']['session'], 'c1')
        (root / 'lenora' / 'events.jsonl').unlink()
        with patch.object(team.app_bridge, 'session_status', return_value=idle), \
                patch.object(team, 'session_root', return_value=root), \
                patch.object(team, 'PROBE_WAIT', timedelta(0)), \
                patch.object(team.app_bridge, 'send_message', return_value=subprocess.CompletedProcess([], 0)), \
                self.assertRaisesRegex(ValueError, 'did not answer'):
            team.set_session(path, 'sam', 'c2', 'github', reply='lenora')
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['ai']['team']['sam']['session'], 'c1')

    def test_drift_shows_until_her_ack_matches_the_current_agent_file(self):
        def drift(lines):
            return [line.strip() for line in lines if 'agent file' in line]
        # setUp acknowledged every member's current file: no drift.
        self.assertEqual(drift(self.check()[1]), [])
        agent = self.agents / 'alex.agent.md'
        agent.write_text(agent.read_text(encoding='utf-8') + 'A new rule.\n', encoding='utf-8')
        self.assertEqual(len(drift(self.check()[1])), 1)
        self.assertIn('changed since her ack', drift(self.check()[1])[0])
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(team.main(ROSTER, ['ack', 'alex'], '/work', [self.agents]), 0)
        self.assertIn('alex acknowledged alex.agent.md', out.getvalue())
        self.assertEqual(drift(self.check()[1]), [])
        # A missing or unreadable ack is never taken as acknowledged.
        for text in (None, 'not json', '{"content": "x", "at": 5}'):
            with self.subTest(text=text):
                record = self.acks / 'alex.json'
                record.unlink(missing_ok=True)
                if text:
                    record.write_text(text, encoding='utf-8')
                self.assertIn('not acknowledged', drift(self.check()[1])[0])
        with self.assertRaisesRegex(ValueError, 'Unknown team member zed'):
            team.main(ROSTER, ['ack', 'zed'], '/work', [self.agents])
        with self.assertRaisesRegex(ValueError, 'Team member alex has no agent file alex.agent.md'):
            team.ack('alex', [self.agents / 'missing'])

    def test_presence_refuses_a_malformed_greeting_before_touching_any_session(self):
        with patch.object(team.app_bridge, 'github_command') as github, \
                self.assertRaisesRegex(ValueError, 'ai.teamGreeting must be'):
            team.main(ROSTER, ['presence', 'alex', '--via', 'sam', '--switch'], '/work', [self.agents],
                      greeting={'message': ' '})
        github.assert_not_called()

    def test_team_tables_must_match_the_agent_files_and_roster(self):
        registry, card = self.acks / 'team.md', self.acks / 'card.md'
        registry.write_text('Intro\n\n| Id | Name | Title |\n| --- | --- | --- |\n'
                            '| `alex` | Alex (she/her) | Infra |\n| `sam` | Sam | Researcher |\n\n'
                            '| Task | Command |\n| --- | --- |\n| Name | Title |\n', encoding='utf-8')
        card.write_text('| Name | Title | Session |\n|---|---|---|\n| Alexandra | Infra Engineer | Infra (A) |\n',
                        encoding='utf-8')
        with redirect_stdout(io.StringIO()) as out:
            team.main(ROSTER, ['check'], '/work', [self.agents], None, str, [str(registry), str(card)])
        self.assertEqual([line.strip() for line in out.getvalue().splitlines() if '.md:' in line], [
            "team.md: title 'Infra' (want 'Infra Engineer')",
            'card.md: no row for her'])
        card.write_text('| Name | Title | Session |\n|---|---|---|\n| Alex | Infra Engineer | Infra (A) |\n',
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
        events = root / 'alex-new' / 'events.jsonl'
        events.parent.mkdir()
        events.write_text('{"type": "subagent.selected", "data": {"agentName": "Infra Engineer - Old"}}\nnot json\n'
                          '{"type": "subagent.selected", "data": {"agentName": "Infra Engineer - Alex2"}}\n',
                          encoding='utf-8')
        with patch.object(team, 'session_root', return_value=root):
            lines = self.check()[1]
            self.assertIn("  agent name 'Infra Engineer - Alex2' (want 'Infra Engineer - Alex'; recreate her session)",
                          lines)
            events.write_text('{"type": "subagent.selected", "data": {"agentName": "Infra Engineer - Alex"}}\n',
                              encoding='utf-8')
            self.assertFalse(any('agent name' in line for line in self.check()[1]))

    def test_auto_approve_and_active_schedules_are_required_and_any_session_name_is_fine(self):
        sam = {'agent': 'sam', 'model': 'm', 'reasoning_effort': 'e', 'context_tier': 'default', 'auto_approve': 0,
               'remote_control_enabled': 1, 'is_running': 1, 'schedules': ['every 5m paused']}
        with patch.object(team.app_bridge, 'list_sessions', return_value=[{'id': 'sam-1', 'name': 'Sam'}]), \
                patch.object(team.app_bridge, 'settings', return_value={'sam-1': sam}), \
                patch.dict(self.STATUS, {'sam-1': 'busy'}):
            lines = self.check(roster={'sam': {**SAM, 'scheduled': True}})[1]
        self.assertEqual(lines[1:], ['  auto-approve off (want on)', '  no active schedule (want one)'])
        with patch.object(team.app_bridge, 'list_sessions', return_value=[{'id': 'sam-1', 'name': 'Sam'}]), \
                patch.object(team.app_bridge, 'settings', return_value={'sam-1': {**sam, 'mode': 'autopilot'}}), \
                patch.dict(self.STATUS, {'sam-1': 'busy'}):
            lines = self.check(roster={'sam': {**SAM, 'mode': 'interactive'}})[1]
        self.assertIn('  mode autopilot (want interactive)', lines)

    def test_reports_drift_missing_members_and_extra_sessions(self):
        self.assertEqual(self.check(), (1, [
            'alex  drift  alex-new  busy  gpt  high  long_context  auto-approve on  remote off  schedule every 5m  '
            'Infra Engineer',
            '  model gpt (want claude-opus-5.5)',
            '  remote control off (want on)',
            'sam  missing',  # a session named for her is not hers unless it runs her agent
            'extra  chat-1  idle  James chat',
            'extra  sam-named  idle  Researcher - Sam',
            'stale  alex-child  idle  Alex',
            'stale  alex-old  idle  Alex',
            'stale  alex-run  waiting  Infra Engineer - Alex']))
        self.archive.assert_not_called()

    def test_archive_stale_archives_only_members_idle_uncreated_extra_sessions(self):
        lines = self.check('--archive-stale')[1]
        self.assertIn('archived  alex-old  idle  Alex', lines)
        self.assertIn('stale  alex-child  idle  Alex', lines)
        self.assertIn('stale  alex-run  waiting  Infra Engineer - Alex', lines)
        self.archive.assert_called_once_with('github', 'alex-old')

    def test_a_session_with_an_active_automation_is_kept_and_preferred(self):
        scheduled = {**self.SETTINGS['alex-old'], 'schedules': ['every 5m']}
        with patch.dict(self.SETTINGS, {'alex-old': scheduled}):
            lines = self.check('--archive-stale')[1]
        self.assertIn('stale  alex-old  idle  Alex', lines)
        self.archive.assert_not_called()
        # Unknown automations or activity never allow an archive.
        settings = {key: value for key, value in self.SETTINGS.items() if key != 'alex-old'}
        with patch.object(team.app_bridge, 'settings', return_value=settings):
            self.check('--archive-stale')
        with patch.dict(self.STATUS, {'alex-old': 'unknown'}):
            self.check('--archive-stale')
        self.archive.assert_not_called()
        # With no busy or waiting session, the one whose automation is active is hers, not the newest.
        unscheduled = {**self.SETTINGS['alex-new'], 'schedules': []}
        with patch.dict(self.SETTINGS, {'alex-old': scheduled, 'alex-new': unscheduled}), \
                patch.dict(self.STATUS, {'alex-new': 'idle', 'alex-run': 'idle'}):
            self.assertTrue(self.check()[1][0].startswith('alex  ok  alex-old  idle'))


class TestTeamStats(unittest.TestCase):
    TEAM = {'alex': {'agent': 'Infra Engineer - Alex', 'name': 'Alex'},
            'sam': {'agent': 'ES Researcher - Sam', 'name': 'Sam'}}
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
        self.session('a1', 'Infra Engineer - Alex', (0, 10), (30, 40))
        self.session('a2', 'Infra Engineer - Alex', (5, 15))
        self.session('s1', 'Researcher - Sam', (20, 25), open_at=50)  # retitled agent, turn still open
        self.session('x1', 'Someone Else', (0, 60))
        lines = self.lines()
        # The window starts at the team's first turn (10:00): Alex is busy 10:00-10:15 and 10:30-10:40.
        self.assertEqual(lines['Team'], 'Team stats 12-14 '
                         f"{(self.NOW - timedelta(hours=1)).astimezone():%H:%M}-{self.NOW.astimezone():%H:%M}"
                         ' (1h00m), from Copilot session turn events')
        self.assertEqual(lines['alex'], 'alex busy 25m idle 35m 42% longest idle 20m idle >10m 2 idle now 20m')
        # Sam's open turn ends at the file's last write (10:55): idle 20m before, 25m between, 5m now.
        self.assertEqual(lines['sam'], 'sam busy 10m idle 50m 17% longest idle 25m idle >10m 2 idle now 5m')
        self.assertEqual(lines['team'], 'team busy 35m idle 1h25m 29%')

    def test_owners_show_who_has_a_job_and_who_is_idle_without_one(self):
        self.session('a1', 'Infra Engineer - Alex', (0, 10))
        self.session('s1', 'ES Researcher - Sam', (0, 10))
        lines = self.lines({'sam': ['some-job']})
        self.assertTrue(lines['alex'].endswith('idle now 50m job no'))
        self.assertTrue(lines['sam'].endswith('job yes'))
        self.assertEqual(lines['idle'], 'idle in turn history with no job in flight '
                         '(confirm live with ai team check): alex')
        # A scheduled member, woken by her automation, or an on-call one, waiting for someone, is never flagged.
        for flag in ('scheduled', 'onCall'):
            exempt = {**self.TEAM, 'alex': {**self.TEAM['alex'], flag: True}}
            self.assertNotIn('idle', self.lines({'sam': ['some-job']}, exempt))
        # With a work list unread, a member without a known job may own one there: unknown, not flagged.
        lines = self.lines({'sam': ['some-job']}, unread=['ledger.txt'])
        self.assertTrue(lines['alex'].endswith('idle now 50m job ?'))
        self.assertTrue(lines['sam'].endswith('job yes'))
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

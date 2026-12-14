"""Tests for launching team members from the ai.team roster, with no terminals or Copilot sessions started."""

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

import ai
import team

ALEX = {'contextTier': 'long_context', 'kickoff': 'Hi Alex; say "hi" and continue.'}
SAM = {'contextTier': 'default', 'kickoff': 'Hi Sam.'}
ROSTER = {'alex': ALEX, 'sam': SAM}
AGENTS = {'alex': '---\nname: Infra Engineer - Alex\ndescription: >\n  Builds: tools.\nmodel: claude-opus-5.5\n'
                  'reasoning-effort: high\n---\nmodel: not front matter\n',
          'sam': '---\nname: Researcher - Sam\n---\n'}
PINNED = ['--agent', 'alex', '--context', 'long_context']


class TestTeam(unittest.TestCase):
    def setUp(self):
        self.dev = SimpleNamespace(__file__='/tool/dev.py')
        self.sessions = Mock(return_value=[])
        self.launch = Mock(return_value=0)
        self.agents = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for member, text in AGENTS.items():
            (self.agents / f'{member}.agent.md').write_text(text, encoding='utf-8')

    def main(self, *arguments, roster=None):
        with redirect_stdout(io.StringIO()) as out:
            status = team.main(roster or ROSTER, list(arguments), '/work', self.dev,
                               [self.agents / 'missing', self.agents], self.sessions, self.launch)
        return status, out.getvalue()

    def test_roster_needs_exactly_the_text_member_fields(self):
        for spec in ({'contextTier': 'default'}, {**ALEX, 'model': 'x'}, {**ALEX, 'kickoff': ''},
                     {**ALEX, 'kickoff': 5}, {**ALEX, 'scheduled': 'yes'}):
            with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, 'ai.team must map'):
                ai.provider_name({'ai': {'team': {'alex': spec}}})
        self.assertEqual(ai.provider_name({'ai': {'team': {**ROSTER, 'sam': {**SAM, 'scheduled': True}}}}),
                         'ghcopilot')

    def test_only_the_selected_members_need_an_agent_file(self):
        with self.assertRaisesRegex(ValueError, 'Team member zed needs an agent file'):
            self.main('specs', roster={**ROSTER, 'zed': SAM})
        self.assertEqual(self.main('start', 'alex', roster={**ROSTER, 'zed': SAM})[0], 0)

    def test_start_resume_picks_the_newest_session_named_for_the_member_or_her_agent(self):
        self.sessions.return_value = [
            {'resumeId': 'old', 'name': 'Alex', 'modifiedAt': '2026-12-10T00:00:00Z'},
            {'resumeId': 'new', 'name': 'infra engineer - alex', 'modifiedAt': '2026-12-11T00:00:00Z'},
            {'resumeId': 'titled', 'name': 'Infra Engineer', 'modifiedAt': '2026-12-11T12:00:00Z'},
            {'resumeId': 'other', 'name': 'Sam', 'modifiedAt': '2026-12-12T00:00:00Z'}]
        self.assertEqual(self.main('start', 'alex', '--resume'), (0, ''))
        self.launch.assert_called_once_with([*PINNED, '--resume=titled'])

    def test_start_sends_the_kickoff_without_reading_sessions(self):
        self.main('start', 'alex')
        self.launch.assert_called_once_with([*PINNED, '-i', ALEX['kickoff']])
        self.sessions.assert_not_called()
        status, out = self.main('start', 'alex', '--dry-run')
        self.assertEqual((status, self.launch.call_count), (0, 1))
        self.assertIn('--context long_context -i', out)

    def test_up_opens_one_tab_per_member_with_plain_tokens(self):
        with patch.object(team.shutil, 'which', return_value='wt'), \
                patch.object(team.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertEqual(self.main('up', '--resume')[0], 0)
        command = run.call_args.args[0]
        tool = str(team.Path('/tool/dev.py').resolve())
        tab = ['-d', '/work', team.sys.executable, tool, 'ai', '--', 'team', 'start']
        self.assertEqual(command, ['wt', '-w', 'team', 'new-tab', '--title', 'Alex', *tab, 'alex', '--resume',
                                   ';', 'new-tab', '--title', 'Sam', *tab, 'sam', '--resume'])
        self.sessions.assert_not_called()

    def test_unknown_member_fails_before_launching(self):
        with patch.object(team.subprocess, 'run') as run, self.assertRaisesRegex(ValueError, 'Unknown team member zed'):
            self.main('up', 'alex', 'zed')
        run.assert_not_called()

    def test_specs_take_name_model_and_effort_from_the_agent_front_matter(self):
        status, out = self.main('specs', '--json')
        self.assertEqual((status, json.loads(out)), (0, [
            {'id': 'alex', 'name': 'Alex', 'title': 'Infra Engineer', 'agent': 'Infra Engineer - Alex', 'model': 'claude-opus-5.5',
             'reasoningEffort': 'high', **ALEX},
            {'id': 'sam', 'name': 'Sam', 'title': 'Researcher', 'agent': 'Researcher - Sam', 'model': None, 'reasoningEffort': None, **SAM}]))
        self.assertEqual(self.main('specs')[1].splitlines()[1], 'sam  Researcher - Sam  -  -  default')


class TestTeamCheck(unittest.TestCase):
    ROWS = [{'id': 'alex-child', 'name': 'Alex', 'created_at': '0', 'path': '/work', 'creator_session_id': 'p'},
            {'id': 'alex-old', 'name': 'Alex', 'created_at': '1', 'path': '/work'},
            {'id': 'chat-1', 'title': 'James chat', 'created_at': '1'},
            {'id': 'alex-run', 'name': 'Infra Engineer - Alex', 'created_at': '2'},
            {'id': 'alex-new', 'name': 'Infra Engineer', 'created_at': '3'}]
    ALEX = {'agent': 'alex', 'model': 'claude-opus-5.5', 'reasoning_effort': 'high', 'context_tier': 'long_context',
            'auto_approve': 1, 'remote_control_enabled': 1, 'schedules': []}
    SETTINGS = {'alex-child': {**ALEX, 'is_running': 0}, 'alex-old': {**ALEX, 'is_running': 0},
                'alex-run': {**ALEX, 'is_running': 1},
                'alex-new': {**ALEX, 'model': 'gpt', 'remote_control_enabled': 0, 'is_running': 1,
                             'schedules': ['every 5m']},
                'chat-1': {'agent': None, 'is_running': 0}}

    def setUp(self):
        self.agents = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for member, text in AGENTS.items():
            (self.agents / f'{member}.agent.md').write_text(text, encoding='utf-8')
        for name, value in (('github_command', 'github'), ('list_sessions', [dict(row) for row in self.ROWS]),
                            ('settings', self.SETTINGS), ('session_status', {'activity': {'status': 'busy'}, 'session_type': 'folder'})):
            self.enterContext(patch.object(team.app_bridge, name, return_value=value))
        self.archive = self.enterContext(patch.object(team.app_bridge, 'archive',
                                                      return_value=subprocess.CompletedProcess([], 0)))

    def check(self, *flags, roster=ROSTER):
        with redirect_stdout(io.StringIO()) as out:
            status = team.main(roster, ['check', *flags], '/work', None, [self.agents], Mock(), Mock())
        return status, out.getvalue().splitlines()

    def test_auto_approve_active_schedules_and_a_title_label_are_required(self):
        sam = {'agent': 'sam', 'model': 'm', 'reasoning_effort': 'e', 'context_tier': 'default', 'auto_approve': 0,
               'remote_control_enabled': 1, 'is_running': 1, 'schedules': ['every 5m paused']}
        with patch.object(team.app_bridge, 'list_sessions', return_value=[{'id': 'sam-1', 'name': 'Sam'}]), \
                patch.object(team.app_bridge, 'settings', return_value={'sam-1': sam}):
            lines = self.check(roster={'sam': {**SAM, 'scheduled': True}})[1]
        self.assertEqual(lines[1:], ['  auto-approve off (want on)', '  no active schedule (want one)',
                                     "  title 'Sam' (want 'Researcher')"])

    def test_reports_drift_missing_members_and_extra_sessions(self):
        self.assertEqual(self.check(), (1, [
            'alex  drift  alex-new  busy  gpt  high  long_context  auto-approve on  remote off  schedule every 5m  '
            'Infra Engineer',
            '  model gpt (want claude-opus-5.5)',
            '  remote control off (want on)',
            'sam  missing',
            'extra  chat-1  stopped  James chat',
            'stale  alex-child  stopped  Alex',
            'stale  alex-old  stopped  Alex',
            'stale  alex-run  busy  Infra Engineer - Alex']))
        self.archive.assert_not_called()

    def test_archive_stale_archives_only_members_stopped_extra_sessions(self):
        lines = self.check('--archive-stale')[1]
        self.assertIn('archived  alex-old  stopped  Alex', lines)
        self.assertIn('stale  alex-child  stopped  Alex', lines)
        self.archive.assert_called_once_with('github', 'alex-old')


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

    def lines(self):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(team.stats(self.TEAM, self.root, None, self.NOW), 0)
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

    def test_since_takes_durations_and_iso_times(self):
        self.assertEqual(team._since('90m', self.NOW), self.NOW - timedelta(minutes=90))  # pylint: disable=protected-access
        self.assertEqual(team._since('2026-12-14T09:30:00Z', self.NOW),  # pylint: disable=protected-access
                         datetime(2026, 12, 14, 9, 30, tzinfo=timezone.utc))
        with self.assertRaisesRegex(ValueError, 'duration such as 90m, 2h, or 1d'):
            team._since('bogus', self.NOW)  # pylint: disable=protected-access


if __name__ == '__main__':
    unittest.main()

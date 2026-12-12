"""Tests for launching team members from the ai.team roster, with no terminals or Copilot sessions started."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import ai
import team

ALPHA = {'contextTier': 'long_context', 'kickoff': 'Hi Alpha; say "hi" and continue.'}
MIKE = {'contextTier': 'default', 'kickoff': 'Hi Mike.'}
ROSTER = {'alpha': ALPHA, 'mike': MIKE}
AGENTS = {'alpha': '---\nname: Infra Engineer - Alpha\ndescription: >\n  Builds: tools.\nmodel: claude-opus-5.5\n'
                  'reasoning-effort: high\n---\nmodel: not front matter\n',
          'mike': '---\nname: Researcher - Mike\n---\n'}
PINNED = ['--agent', 'alpha', '--context', 'long_context']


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
        for spec in ({'contextTier': 'default'}, {**ALPHA, 'model': 'x'}, {**ALPHA, 'kickoff': ''},
                     {**ALPHA, 'kickoff': 5}):
            with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, 'ai.team must map'):
                ai.provider_name({'ai': {'team': {'alpha': spec}}})
        self.assertEqual(ai.provider_name({'ai': {'team': ROSTER}}), 'ghcopilot')

    def test_only_the_selected_members_need_an_agent_file(self):
        with self.assertRaisesRegex(ValueError, 'Team member zed needs an agent file'):
            self.main('specs', roster={**ROSTER, 'zed': MIKE})
        self.assertEqual(self.main('start', 'alpha', roster={**ROSTER, 'zed': MIKE})[0], 0)

    def test_start_resume_picks_the_newest_session_named_for_the_member_or_her_agent(self):
        self.sessions.return_value = [
            {'resumeId': 'old', 'name': 'Alpha', 'modifiedAt': '2026-12-10T00:00:00Z'},
            {'resumeId': 'new', 'name': 'infra engineer - alpha', 'modifiedAt': '2026-12-11T00:00:00Z'},
            {'resumeId': 'other', 'name': 'Mike', 'modifiedAt': '2026-12-12T00:00:00Z'}]
        self.assertEqual(self.main('start', 'alpha', '--resume'), (0, ''))
        self.launch.assert_called_once_with([*PINNED, '--resume=new'])

    def test_start_sends_the_kickoff_without_reading_sessions(self):
        self.main('start', 'alpha')
        self.launch.assert_called_once_with([*PINNED, '-i', ALPHA['kickoff']])
        self.sessions.assert_not_called()
        status, out = self.main('start', 'alpha', '--dry-run')
        self.assertEqual((status, self.launch.call_count), (0, 1))
        self.assertIn('--context long_context -i', out)

    def test_up_opens_one_tab_per_member_with_plain_tokens(self):
        with patch.object(team.shutil, 'which', return_value='wt'), \
                patch.object(team.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertEqual(self.main('up', '--resume')[0], 0)
        command = run.call_args.args[0]
        tool = str(team.Path('/tool/dev.py').resolve())
        tab = ['-d', '/work', team.sys.executable, tool, 'ai', '--', 'team', 'start']
        self.assertEqual(command, ['wt', '-w', 'team', 'new-tab', '--title', 'Alpha', *tab, 'alpha', '--resume',
                                   ';', 'new-tab', '--title', 'Mike', *tab, 'mike', '--resume'])
        self.sessions.assert_not_called()

    def test_unknown_member_fails_before_launching(self):
        with patch.object(team.subprocess, 'run') as run, self.assertRaisesRegex(ValueError, 'Unknown team member zed'):
            self.main('up', 'alpha', 'zed')
        run.assert_not_called()

    def test_specs_take_name_model_and_effort_from_the_agent_front_matter(self):
        status, out = self.main('specs', '--json')
        self.assertEqual((status, json.loads(out)), (0, [
            {'id': 'alpha', 'name': 'Alpha', 'agent': 'Infra Engineer - Alpha', 'model': 'claude-opus-5.5',
             'reasoningEffort': 'high', **ALPHA},
            {'id': 'mike', 'name': 'Mike', 'agent': 'Researcher - Mike', 'model': None, 'reasoningEffort': None, **MIKE}]))
        self.assertEqual(self.main('specs')[1].splitlines()[1], 'mike  Researcher - Mike  -  -  default')


if __name__ == '__main__':
    unittest.main()

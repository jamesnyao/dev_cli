"""Tests for the user's configured name in the team's formats."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from dev_cli.ai import cli
import dev
from dev_cli.ai import blocked
from dev_cli.ai import pop
from dev_cli.core import user
from dev_cli.dev import work
from tests import ROOT
from dev_cli.core import dev_config
from dev_cli.core import config as core_config


class TestUserName(unittest.TestCase):
    def tearDown(self):
        user.configure({})

    def test_the_name_comes_from_ai_user_and_defaults_when_unset(self):
        self.assertEqual((user.name(), user.key()), ('User', 'user'))
        user.configure({'ai': {'user': 'Alice Agent'}})
        self.assertEqual((user.name(), user.key()), ('Alice Agent', 'alice-agent'))
        user.configure({'ai': {'user': '  '}})
        self.assertEqual(user.name(), 'User')

    def test_patterns_follow_the_configured_name(self):
        ready = r'Ready for {user}: head (\w+)'
        self.assertEqual(user.pattern(ready).search('Ready for User: head abc')[1], 'abc')
        user.configure({'ai': {'user': 'Bob (B)'}})
        self.assertIsNone(user.pattern(ready).search('Ready for User: head abc'))
        self.assertEqual(user.pattern(ready).search('Ready for Bob (B): head def')[1], 'def')

    def test_ai_user_must_be_a_name(self):
        self.assertEqual(cli.provider_name({'ai': {'user': 'Alice'}}), cli.DEFAULT_PROVIDER)
        for value in ('  ', 3, ['Alice']):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'ai.user must be the name'):
                cli.provider_name({'ai': {'user': value}})

    def test_loading_the_config_sets_the_name(self):
        with patch.object(core_config, 'load_config', return_value={'ai': {'user': 'Alice'}}):
            dev_config.load_config()
        self.assertEqual(user.name(), 'Alice')

    def test_the_formats_and_the_decision_gate_take_the_configured_name(self):
        user.configure({'ai': {'user': 'Alice'}})
        header = {'State': 'active', 'Alice waits': '17809434 since 2026-12-18 09:00'}
        self.assertEqual(work.user_waits(header), ['17809434'])
        self.assertEqual(blocked.done_line(), 'Done by Alice:')
        self.assertIn('(gate: alice-decision: only she can say', blocked.gated(
            'Pick a name', 'alice-decision', why='only she can say', authority='rule'))
        with self.assertRaisesRegex(ValueError, 'alice-decision'):
            blocked.gated('Pick a name', 'user-decision')


    def test_a_module_run_as_its_own_script_reads_the_name_from_the_config(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = home / 'dev_config.json'
        config.write_text(json.dumps({'ai': {'user': 'Alice'}}), encoding='utf-8')
        source = home / '7-push.md'
        source.write_text('- [ ] Alice approves: push to PR 7\n\n# Push review\n', encoding='utf-8', newline='\n')
        user.configure({'ai': {'user': 'Alice'}})
        state = home / '.dev_temp' / 'dev_cli'
        state.mkdir(parents=True)
        _, copy = pop.arm(source, home / 'files', state / 'approval-boxes.json', home / '.copilot' / 'session-state')
        copy.write_text('- [x] Alice approves: push to PR 7\n\n# Push review\n', encoding='utf-8', newline='\n')
        env = {**os.environ, 'HOME': str(home), 'USERPROFILE': str(home), 'DEV_CONFIG_OVERRIDE': str(config)}
        # The way arm starts its watcher: as a module, from the checkout.
        result = subprocess.run([sys.executable, '-X', 'utf8', '-m', 'dev_cli.ai.pop', 'check'], capture_output=True,
                                cwd=pop.CHECKOUT, text=True, encoding='utf-8', env=env, timeout=120,
                                check=False)
        self.assertIn('box 1 APPROVED by Alice: push to PR 7', result.stdout, result.stderr)

    def test_every_module_run_as_a_script_gets_the_name(self):
        # A module run as its own script never passes through dev_config.load_config, so each must configure the name
        # itself or hand off to dev.py; a new script entry point fails here until it does one or the other.
        root = ROOT
        scripts = {path.relative_to(root).as_posix() for path in [*root.glob('*.py'), *root.glob('dev_cli/**/*.py')]
                   if not path.name.startswith('test_')
                   and re.search(r"^if __name__ == '__main__':", path.read_text(encoding='utf-8'), re.MULTILINE)}
        self.assertEqual(scripts, {'dev.py', 'dev_cli/ai/pop.py', 'team_watchdog.py', 'runtime.py',
                                   'dev_cli/dev/test.py'})
        self.assertIn('user.configure_from_files()', (root / 'dev_cli/ai/pop.py').read_text(encoding='utf-8'))
        self.assertIn("runpy.run_path(dev, run_name='__main__')", (root / 'dev_cli' / 'ai' / '_session_runtime.py').read_text(encoding='utf-8'))
        for name in ('runtime.py', 'dev_cli/dev/test.py'):
            self.assertNotIn('dev_cli.core import user', (root / name).read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()

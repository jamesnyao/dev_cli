"""Tests for `dev md`: offline Markdown lint and the markdownlint it finds or caches."""

import argparse
from io import StringIO
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import dev
from dev_cli.dev import init
from dev_cli.dev import md
from dev_cli.core import terminal


class TestCmdMd(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.tmp / 'a.md').write_text('# A\n')
        (self.tmp / 'b.md').write_text('# B\n')
        self.config = self.tmp / '.markdownlint.json'
        self.config.write_text('{}')
        self.load = self.enterContext(patch('dev_cli.core.dev_config.load_config', return_value={
            'markdown': {'lintConfig': str(self.config)}}))
        self.linter = self.enterContext(patch('dev_cli.core.terminal.markdownlint_command', return_value=['markdownlint']))
        self.run = self.enterContext(patch('subprocess.run', return_value=Mock(returncode=1)))
        self.enterContext(patch('sys.stderr', new_callable=StringIO))

    def lint(self, *paths, config=None):
        return md.cmd_md(argparse.Namespace(paths=list(paths), config=config))

    def test_expands_globs_and_passes_the_configured_config_and_lint_result(self):
        self.assertEqual(self.lint(str(self.tmp / '*.md')), 1)
        self.run.assert_called_once_with(
            ['markdownlint', '--config', str(self.config), str(self.tmp / 'a.md'), str(self.tmp / 'b.md')])

    def test_unlintable_input_is_not_a_pass(self):
        # markdownlint itself exits 0 for these, so each must fail before it runs.
        for label, paths, config in (
                ('missing-file', [str(self.tmp / 'missing.md')], None),
                ('unmatched-glob', [str(self.tmp / '*.txt')], None),
                ('missing-config', [str(self.tmp / 'a.md')], str(self.tmp / 'none.json'))):
            with self.subTest(case=label):
                self.assertEqual(self.lint(*paths, config=config), 2)
        self.linter.return_value = None
        self.assertEqual(self.lint(str(self.tmp / 'a.md')), 2)
        self.run.assert_not_called()

    def test_runs_without_config_when_none_is_set(self):
        self.load.return_value = {}
        self.lint(str(self.tmp / 'a.md'))
        self.run.assert_called_once_with(['markdownlint', str(self.tmp / 'a.md')])

    def test_linter_crash_is_not_linted(self):
        for code in (4, -9):
            with self.subTest(code=code):
                self.run.return_value = Mock(returncode=code)
                self.assertEqual(self.lint(str(self.tmp / 'a.md')), 2)

    def test_linter_falls_back_to_npm_offline_and_reports_none_available(self):
        probes = []

        def probe(command, **_kwargs):
            probes.append(command)
            return Mock(returncode=0 if command[0] == 'npm' else 1)

        with patch('shutil.which', side_effect=lambda name: name), patch('subprocess.run', side_effect=probe):
            self.assertEqual(self._real_command(), ['npm', *terminal.MARKDOWNLINT_OFFLINE])
        self.assertEqual(probes, [['markdownlint', '--version'], ['npm', *terminal.MARKDOWNLINT_OFFLINE, '--version']])
        with patch('shutil.which', return_value=None):
            self.assertIsNone(self._real_command())

    def test_wsl_ignores_windows_tools_that_misread_linux_paths(self):
        with patch('dev_cli.core.terminal.get_os_type', return_value='linux'), \
                patch('shutil.which', return_value='/mnt/c/nvm4w/nodejs/npm'):
            self.assertIsNone(terminal.native_tool('npm'))
        with patch('dev_cli.core.terminal.get_os_type', return_value='linux'), patch('shutil.which', return_value='/usr/bin/npm'):
            self.assertEqual(terminal.native_tool('npm'), '/usr/bin/npm')

    _real_command = staticmethod(terminal.markdownlint_command)

    def test_init_cache_failure_only_warns(self):
        with patch('dev_cli.core.terminal.markdownlint_command', return_value=None), patch('shutil.which', return_value='npm'), \
                patch('subprocess.run', side_effect=subprocess.CalledProcessError(1, 'npm')) as fetch, \
                patch('dev_cli.core.terminal.emit_warn') as warn:
            self.assertIsNone(init._init_markdownlint())
        self.assertIn('--yes', fetch.call_args.args[0])
        self.assertNotIn('--offline', fetch.call_args.args[0])
        warn.assert_called_once()


if __name__ == '__main__':
    unittest.main()

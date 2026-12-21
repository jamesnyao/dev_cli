"""Tests for `dev set` named shell environments."""

import argparse
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from dev_cli.dev import set as set_command


class TestCmdSet(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / 'dev_config.json'
        for patcher in (patch('dev_cli.core.dev_config.SAMPLE_CONFIG_FILE', self.root / 'missing.json'),
                        patch('dev_cli.core.dev_config.OVERRIDE_CONFIG_FILE', self.config),
                        patch.dict(os.environ, {'DEVCONFIG': 'box'})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.write({'one': {'description': 'First', 'path': ['$DEV/bin']}, 'two': {}})

    def write(self, envs):
        self.config.write_text(json.dumps({
            'workspaceRoots': {'box': str(self.root)}, 'environments': envs}))

    def run_set(self, name=None, shell=None, quiet=False):
        out, err = StringIO(), StringIO()
        with patch('sys.stdout', out), patch('sys.stderr', err):
            code = set_command.run(argparse.Namespace(name=name, shell=shell, quiet=quiet))
        return code, out.getvalue(), err.getvalue()

    def test_lists_and_marks_active(self):
        with patch.dict(os.environ, {'DEV_ENV': 'two'}):
            code, out, _ = self.run_set()
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), ['  one              First', '* two'])

    def test_empty_list_explains_config(self):
        self.write({})
        code, out, _ = self.run_set()
        self.assertEqual(code, 0)
        self.assertIn('"environments"', out)

    def test_unknown_name_fails(self):
        code, out, err = self.run_set('three', 'pwsh')
        self.assertEqual((code, out), (1, ''))
        self.assertIn('one, two', err)

    def test_requires_shell_function(self):
        code, out, err = self.run_set('one')
        self.assertEqual((code, out), (1, ''))
        self.assertIn('shell function', err)

    def test_warns_about_missing_path_and_confirms(self):
        code, out, err = self.run_set('one', 'bash')
        self.assertEqual(code, 0)
        self.assertIn('PATH entry does not exist', err)
        self.assertIn("'[OK] one: First'", out)
        code, out, _ = self.run_set('one', 'bash', quiet=True)
        self.assertNotIn('[OK]', out)

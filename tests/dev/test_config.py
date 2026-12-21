"""Tests for reading config values and checkout context."""

import argparse
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import dev
from dev_cli.dev import config
from tests.core.test_checkouts import CheckoutTestCase
from dev_cli.core import dev_config


class TestConfigGet(unittest.TestCase):
    """Test `dev config get <dotted.key>` reading from the singleton config file."""

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(
            dev_config, OVERRIDE_CONFIG_FILE=root / 'dev_config.json', SAMPLE_CONFIG_FILE=root / 'missing.json'))

    def _args(self, key):
        return argparse.Namespace(config_command='get', key=key)

    def test_missing_config_file_returns_1(self):
        self.assertEqual(config.run(self._args('identity.gitEmail')), 1)

    def test_top_level_string_value(self):
        dev_config.OVERRIDE_CONFIG_FILE.write_text(json.dumps({'description': 'hello'}))
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = config.run(self._args('description'))
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), 'hello')

    def test_nested_dotted_key(self):
        dev_config.OVERRIDE_CONFIG_FILE.write_text(json.dumps({'identity': {'gitEmail': 'you@example.com'}}))
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = config.run(self._args('identity.gitEmail'))
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), 'you@example.com')

    def test_missing_key_returns_1(self):
        dev_config.OVERRIDE_CONFIG_FILE.write_text(json.dumps({'identity': {}}))
        out, err = StringIO(), StringIO()
        with patch('sys.stdout', out), patch('sys.stderr', err):
            self.assertEqual(config.run(self._args('identity.gitEmail')), 1)
        # Callers fall back to a default on this quiet exit, so it stays silent.
        self.assertEqual((out.getvalue(), err.getvalue()), ('', ''))

    def test_malformed_json_returns_1_and_names_the_file_without_its_content(self):
        dev_config.OVERRIDE_CONFIG_FILE.write_text('{not valid')
        out, err = StringIO(), StringIO()
        with patch('sys.stdout', out), patch('sys.stderr', err):
            self.assertEqual(config.run(self._args('identity.gitEmail')), 1)
        self.assertEqual(out.getvalue(), '')
        self.assertIn(str(dev_config.OVERRIDE_CONFIG_FILE), err.getvalue())
        self.assertIn('line 1 column 2', err.getvalue())
        self.assertNotIn('not valid', err.getvalue())

    def test_unreadable_config_returns_1_and_names_the_file(self):
        denied = PermissionError(13, 'Permission denied', str(dev_config.OVERRIDE_CONFIG_FILE))
        out, err = StringIO(), StringIO()
        with patch('dev_cli.core.dev_config.load_config', side_effect=denied), patch('sys.stdout', out), patch('sys.stderr', err):
            self.assertEqual(config.run(self._args('identity.gitEmail')), 1)
        self.assertEqual(out.getvalue(), '')
        self.assertIn(str(dev_config.OVERRIDE_CONFIG_FILE), err.getvalue())


class TestCheckoutConfigCommand(CheckoutTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.checkout.copy_modules(cls.checkout.primary)
        cls.checkout.copy_modules(cls.checkout.paired)

    def context(self, *arguments, environment=None):
        return self.checkout.python(
            [str(self.checkout.primary / 'dev.py'), 'config', 'context', *arguments],
            cwd=self.checkout.private, environment=environment)

    def test_context_fields_print_only_the_requested_derived_path(self):
        expected = {
            'toolRoot': self.checkout.paired, 'primaryRoot': self.checkout.primary,
            'privateRoot': self.checkout.private, 'configFile': self.checkout.private / 'dev_config.json',
            'stateDir': self.checkout.home / '.dev_temp',
        }
        for field, path in expected.items():
            with self.subTest(field=field):
                result = self.context('--field', field)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), str(path))

    def test_context_json_contains_paths_not_configuration_values(self):
        result = self.context()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            'toolRoot': str(self.checkout.paired), 'primaryRoot': str(self.checkout.primary),
            'privateRoot': str(self.checkout.private),
            'configFile': str(self.checkout.private / 'dev_config.json'),
            'stateDir': str(self.checkout.home / '.dev_temp'),
        })

    def test_context_explicit_override_does_not_change_private_root(self):
        override = self.checkout.root / 'explicit settings.json'
        environment = {'DEV_CONFIG_OVERRIDE': str(override)}
        for field, expected in (('configFile', override), ('privateRoot', self.checkout.private)):
            with self.subTest(field=field):
                result = self.context('--field', field, environment=environment)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), str(expected))

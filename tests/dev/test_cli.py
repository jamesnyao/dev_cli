#!/usr/bin/env python3
"""
Lightweight unit tests for dev.py

Run with: dev test
"""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import argparse
from datetime import datetime, timezone
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from dev_cli.core import checkouts
import dev
from tests.core.test_checkouts import CheckoutTestCase
from tests import ROOT


def _sanitize_environment():
    """Drop env vars that cannot survive a patch.dict round-trip on Windows.

    unittest.mock.patch.dict always restores by clearing the dict and re-adding
    the saved items, even without clear=True. On Windows an empty-valued var is
    written back into os.environ but removed from the native environment block,
    so every subprocess started after the first patch.dict loses it. Some git
    wrappers export GIT_CONFIG_VALUE_2='' (core.fsmonitor), which leaves
    GIT_CONFIG_COUNT pointing at a missing value and makes every later git
    call fail with "missing config value GIT_CONFIG_VALUE_2".

    The GIT_CONFIG_* injection is dropped as a set so the count stays consistent.
    """
    if any(os.environ.get(f'GIT_CONFIG_VALUE_{i}', None) == ''
           for i in range(int(os.environ.get('GIT_CONFIG_COUNT') or 0))):
        for key in [k for k in os.environ if k.startswith('GIT_CONFIG_')]:
            del os.environ[key]

    for key in [k for k, v in os.environ.items() if v == '']:
        del os.environ[key]


_sanitize_environment()
_PROFILES = tempfile.TemporaryDirectory()
_PROFILES_PATCH = patch.object(dev.ai, 'profiles_root', return_value=Path(_PROFILES.name))


def setUpModule():
    """Keep repo sync's plugin update away from the real ~/dev_ai."""
    _PROFILES_PATCH.start()


def tearDownModule():
    _PROFILES_PATCH.stop()
    _PROFILES.cleanup()


def _isolate_config(test, sample_name):
    temp_dir = test.enterContext(tempfile.TemporaryDirectory())
    config_dir = Path(temp_dir) / 'repoconfig'
    test.enterContext(patch.multiple(
        dev, CONFIG_DIR=config_dir, OVERRIDE_CONFIG_FILE=config_dir / 'dev_config.json',
        SAMPLE_CONFIG_FILE=Path(temp_dir) / sample_name))
    return temp_dir


class TestConfig(unittest.TestCase):
    """Test config loading and saving"""
    
    def setUp(self):
        self.temp_dir = _isolate_config(self, 'no-sample-here.json')

    def test_load_config_defaults_to_empty(self):
        """load_config should return {} when neither sample nor override exists"""
        self.assertEqual(dev.load_config(), {})
    
    def test_save_and_load_config(self):
        """Config should round-trip correctly"""
        config = {
            'repos': [{'path': 'test-repo', 'remoteUrl': 'https://example.com/test.git'}]
        }
        dev.save_config(config)
        loaded = dev.load_config()
        self.assertEqual(loaded['repos'][0]['path'], 'test-repo')

    def test_save_never_writes_sample_file(self):
        """save_config only ever writes OVERRIDE_CONFIG_FILE, never the sample."""
        dev.SAMPLE_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        dev.SAMPLE_CONFIG_FILE.write_text(json.dumps({'identity': {'gitEmail': 'sample@example.com'}}))
        dev.save_config({'repos': []})
        sample = json.loads(dev.SAMPLE_CONFIG_FILE.read_text())
        self.assertEqual(sample, {'identity': {'gitEmail': 'sample@example.com'}})

    def test_saved_config_has_stable_line_endings(self):
        dev.save_config({'repos': [{'path': 'home', 'pathLinksTo': '~'}]})
        contents = dev.OVERRIDE_CONFIG_FILE.read_bytes()
        self.assertIn(b'\n', contents)
        self.assertNotIn(b'\r', contents)
        dev.save_config(dev.load_config())
        self.assertEqual(dev.OVERRIDE_CONFIG_FILE.read_bytes(), contents)

    def test_override_wins_on_shared_dict_key(self):
        """Override values win per-key within a shared dict (e.g. identity)."""
        dev.SAMPLE_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        dev.SAMPLE_CONFIG_FILE.write_text(json.dumps({
            'identity': {'gitEmail': 'sample@example.com', 'branchPrefix': 'user/sample/'},
            'repos': [{'path': 'sample-repo'}],
        }))
        dev.OVERRIDE_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        dev.OVERRIDE_CONFIG_FILE.write_text(json.dumps({
            'identity': {'gitEmail': 'real@example.com'},
            'repos': [{'path': 'real-repo'}],
        }))
        config = dev.load_config()
        self.assertEqual(config['identity']['gitEmail'], 'real@example.com')
        self.assertEqual(config['identity']['branchPrefix'], 'user/sample/')
        self.assertEqual(config['repos'], [{'path': 'real-repo'}])

    def test_override_absent_falls_back_to_sample(self):
        dev.SAMPLE_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        dev.SAMPLE_CONFIG_FILE.write_text(json.dumps({'identity': {'gitEmail': 'sample@example.com'}}))
        config = dev.load_config()
        self.assertEqual(config['identity']['gitEmail'], 'sample@example.com')

    def test_load_jsonc_preserves_comment_like_strings(self):
        dev.SAMPLE_CONFIG_FILE.write_text(
            '// Leading comment\n'
            '{"remoteUrl": "https://example.com//repo", '
            '"note": "/* literal */", /* block\ncomment */ "value": true}')
        self.assertEqual(dev.load_config(), {
            'remoteUrl': 'https://example.com//repo',
            'note': '/* literal */',
            'value': True,
        })

    def test_load_jsonc_rejects_unterminated_comment(self):
        dev.SAMPLE_CONFIG_FILE.write_text('{"value": /* unfinished')
        with self.assertRaises(json.JSONDecodeError):
            dev.load_config()

    @patch('dev._sync_repo_dir')
    @patch('dev.get_base_path')
    def test_bootstrap_path_uses_linked_sync_repository(self, mock_base, mock_sync_root):
        tool = Path(self.temp_dir) / 'dev_cli'
        tool.mkdir()
        (tool / '.git').mkdir()
        mock_base.return_value = self.temp_dir
        mock_sync_root.return_value = tool
        config = {'repos': [{
            'path': 'dev_cli',
            'pathLinksTo': str(tool),
            'bootstrap': True,
        }]}
        self.assertEqual(dev._bootstrap_repo_path(config), tool)

    @patch('dev._sync_repo_dir')
    @patch('dev.get_base_path')
    def test_duplicate_bootstrap_entries_fail_before_sync(self, mock_base, mock_sync_root):
        mock_base.return_value = self.temp_dir
        mock_sync_root.return_value = Path(self.temp_dir)
        config = {'repos': [
            {'path': 'one', 'bootstrap': True},
            {'path': 'two', 'bootstrap': True},
        ]}
        with patch('sys.stderr', new_callable=StringIO) as errors:
            self.assertFalse(dev._bootstrap_repo_path(config))
        mock_sync_root.assert_not_called()
        self.assertIn('Only one repository', errors.getvalue())

    @patch.dict(os.environ, {'DEVCONFIG': 'skip-machine'})
    def test_skipped_bootstrap_is_not_updated(self):
        config = {'repos': [{
            'path': 'dev_cli',
            'bootstrap': True,
            'skipOn': ['skip-machine'],
        }]}
        self.assertIsNone(dev._bootstrap_repo_path(config))

    def test_repo_add_rejects_files_and_non_git_directories(self):
        file = Path(self.temp_dir) / 'note.txt'
        file.write_text('keep this file')
        directory = Path(self.temp_dir) / 'not-a-repo'
        directory.mkdir()
        for target in (file, directory):
            with self.subTest(target=target), patch('sys.stderr', new_callable=StringIO) as errors:
                self.assertEqual(dev.cmd_repo_add(argparse.Namespace(path=str(target))), 1)
                self.assertIn('Not a Git repository', errors.getvalue())
        self.assertFalse(dev.OVERRIDE_CONFIG_FILE.exists())
        self.assertEqual(file.read_text(), 'keep this file')

    def test_repo_tracking_preserves_checkout(self):
        repo = Path(self.temp_dir) / 'project'
        subprocess.run(['git', 'init', str(repo)], check=True, capture_output=True)
        url = 'https://example.com/project.git'
        subprocess.run(['git', '-C', str(repo), 'remote', 'add', 'origin', url],
                       check=True, capture_output=True)
        marker = repo / 'note.txt'
        marker.write_text('keep this file')
        dev.save_config({'repos': []})
        with patch('dev.get_base_path', return_value=self.temp_dir):
            self.assertEqual(dev.cmd_repo_add(argparse.Namespace(path=str(repo))), 0)
        self.assertEqual(dev.load_config(), {
            'repos': [{'path': 'project', 'remoteUrl': url}]})
        self.assertEqual(dev.cmd_repo_remove(argparse.Namespace(name='project')), 0)
        self.assertEqual(dev.load_config(), {'repos': []})
        self.assertEqual(marker.read_text(), 'keep this file')

    @unittest.skipUnless(os.name == 'nt', 'requires Windows link metadata')
    def test_repo_add_keeps_link_target_when_metadata_read_fails(self):
        home = Path(self.temp_dir).resolve()
        repo = home / 'target'
        link = home / 'project'
        subprocess.run(['git', 'init', str(repo)], check=True, capture_output=True)
        dev._ensure_link(link, repo)
        dev.save_config({'repos': []})
        with patch('dev.get_base_path', return_value=str(home)), \
             patch('dev.Path.home', return_value=home), \
             patch.object(Path, 'lstat', side_effect=PermissionError('fixture access denied')), \
             patch.object(dev, 'emit_warn') as warn:
            self.assertEqual(dev.cmd_repo_add(argparse.Namespace(path=str(link))), 0)
        self.assertEqual(dev.load_config()['repos'][0]['pathLinksTo'], '$HOME/target')
        self.assertTrue(any('fixture access denied' in call.args[0] for call in warn.call_args_list))

    def test_registering_home_link_preserves_destination_and_bootstrap(self):
        home = Path(self.temp_dir) / 'real-home'
        workspace = Path(self.temp_dir) / 'workspace'
        link = workspace / 'home'
        subprocess.run(['git', 'init', str(home)], check=True, capture_output=True)
        url = 'https://example.com/dotfiles.git'
        subprocess.run(['git', '-C', str(home), 'remote', 'add', 'origin', url],
                       check=True, capture_output=True)
        dev._ensure_link(link, home)
        (workspace / '.gclient').touch()
        for existing in ([], [{'path': 'home', 'bootstrap': True, 'skipOn': ['other-machine']}]):
            with self.subTest(existing=bool(existing)):
                dev.save_config({'repos': existing})
                with patch('dev.get_base_path', return_value=str(workspace)), \
                     patch('dev.Path.home', return_value=home):
                    self.assertEqual(dev.cmd_repo_add(argparse.Namespace(path=str(link))), 0)
                expected = dict(existing[0]) if existing else {}
                expected.update(path='home', remoteUrl=url, pathLinksTo='~')
                self.assertEqual(dev.load_config()['repos'], [expected])
        self.assertEqual(link.resolve(), home.resolve())


class TestComputeRepoName(unittest.TestCase):
    """Test repo name computation"""
    
    def test_simple_repo_name(self):
        """Simple repo should use folder name"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'my-repo'
            repo.mkdir()
            name = dev.compute_repo_name(repo)
            self.assertEqual(name, 'my-repo')

    def test_workspace_gclient_does_not_prefix_top_level_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / '.gclient').touch()
            self.assertEqual(dev.compute_repo_name(workspace / 'home', workspace), 'home')
    
    def test_nested_gclient_repo(self):
        """Repo under gclient enlistment should use parent/name format"""
        with tempfile.TemporaryDirectory() as tmp:
            # Create structure: team/.gclient, team/src
            team = Path(tmp) / 'team'
            team.mkdir()
            (team / '.gclient').touch()
            src = team / 'src'
            src.mkdir()
            
            name = dev.compute_repo_name(src)
            self.assertEqual(name, 'team/src')


class TestGetBasePath(unittest.TestCase):
    """Test base path resolution"""

    # Patch only the keys get_base_path reads. Clearing the whole environment
    # drops empty-valued vars from the native process env on Windows (they are
    # restored into os.environ but not into the real environment block), which
    # breaks every later subprocess -- notably git, whose wrapper scripts
    # set GIT_CONFIG_VALUE_2 to an empty string.
    @patch.dict(os.environ, {'DEVCONFIG': ''})
    def test_missing_devconfig_raises(self):
        with self.assertRaises(ValueError):
            dev.get_base_path(config={})

    @patch.dict(os.environ, {'DEVCONFIG': 'unknown-machine'})
    def test_unknown_devconfig_raises(self):
        config = {'workspaceRoots': {'mac-box': '/Users/test'}}
        with self.assertRaises(ValueError):
            dev.get_base_path(config=config)

    @patch.dict(os.environ, {'DEVCONFIG': 'mac-box'})
    def test_uses_workspace_root_from_config(self):
        config = {'workspaceRoots': {'mac-box': '/Users/test'}}
        self.assertEqual(dev.get_base_path(config=config), '/Users/test')

    @patch.dict(os.environ, {'DEVCONFIG': 'mac-box', 'DEV': '/fallback'})
    def test_config_takes_priority_over_dev_env(self):
        config = {'workspaceRoots': {'mac-box': '/from-config'}}
        self.assertEqual(dev.get_base_path(config=config), '/from-config')


class TestResolveOverrideConfigFile(unittest.TestCase):
    """Test override config file resolution: DEV_CONFIG_OVERRIDE env var,
    else one level up from dev_cli (regardless of whether it exists yet --
    it's the private write target, not just a read lookup)."""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp()).resolve()
        self.orig_script_dir = dev.SCRIPT_DIR
        dev.SCRIPT_DIR = self.temp_dir / 'dev_cli'
        dev.SCRIPT_DIR.mkdir()

    def tearDown(self):
        dev.SCRIPT_DIR = self.orig_script_dir
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @patch.dict(os.environ, {'DEV_CONFIG_OVERRIDE': '/explicit/override.json'})
    def test_env_override_wins(self):
        self.assertEqual(dev._resolve_override_config_file(), Path('/explicit/override.json').resolve())

    @patch.dict(os.environ, {}, clear=False)
    def test_defaults_to_parent_of_dev_cli(self):
        os.environ.pop('DEV_CONFIG_OVERRIDE', None)
        self.assertEqual(dev._resolve_override_config_file(), self.temp_dir / 'dev_config.json')


class TestExpandConfigPath(unittest.TestCase):

    @patch('dev.Path.home', return_value=Path('/home/tester'))
    def test_home_without_home_environment_variable(self, mock_home):
        with patch.dict(os.environ):
            os.environ.pop('HOME', None)
            expected = str(Path('/home/tester')) + '/projects'
            self.assertEqual(dev.expand_config_path('$HOME/projects'), expected)
            self.assertEqual(dev.expand_config_path('${HOME}/projects'), expected)

    @patch('dev.Path.home', return_value=Path('/home/tester'))
    @patch.dict(os.environ, {'HOME_ARCHIVE': '/archive'})
    def test_does_not_replace_other_variable_names(self, mock_home):
        self.assertEqual(dev.expand_config_path('$HOME_ARCHIVE/projects'), '/archive/projects')

    @patch('dev.Path.home', return_value=Path('/home/tester'))
    @patch.dict(os.environ, {'DEVCONFIG': 'example-machine'})
    def test_sample_workspace_uses_real_home(self, mock_home):
        with patch.dict(os.environ):
            os.environ.pop('HOME', None)
            self.assertEqual(dev.get_base_path({
                'workspaceRoots': {'example-machine': '$HOME'}}), str(Path('/home/tester')))

    @patch('dev.Path.home', return_value=Path('/home/tester'))
    @patch.dict(os.environ, {'DEV_CONFIG_OVERRIDE': '$HOME/config/settings.json'})
    def test_override_path_expands_home(self, mock_home):
        self.assertEqual(dev._resolve_override_config_file(), Path('/home/tester/config/settings.json').resolve())


class TestConfigGet(unittest.TestCase):
    """Test `dev config get <dotted.key>` reading from the singleton config file."""

    def setUp(self):
        self.temp_dir = _isolate_config(self, 'no-sample-here.json')
        dev.CONFIG_DIR.mkdir(parents=True)

    def _args(self, key):
        return argparse.Namespace(key=key)

    def test_missing_config_file_returns_1(self):
        self.assertEqual(dev.cmd_config_get(self._args('identity.gitEmail')), 1)

    def test_top_level_string_value(self):
        dev.OVERRIDE_CONFIG_FILE.write_text(json.dumps({'description': 'hello'}))
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev.cmd_config_get(self._args('description'))
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), 'hello')

    def test_nested_dotted_key(self):
        dev.OVERRIDE_CONFIG_FILE.write_text(json.dumps({'identity': {'gitEmail': 'you@example.com'}}))
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev.cmd_config_get(self._args('identity.gitEmail'))
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), 'you@example.com')

    def test_missing_key_returns_1(self):
        dev.OVERRIDE_CONFIG_FILE.write_text(json.dumps({'identity': {}}))
        out, err = StringIO(), StringIO()
        with patch('sys.stdout', out), patch('sys.stderr', err):
            self.assertEqual(dev.cmd_config_get(self._args('identity.gitEmail')), 1)
        # Callers fall back to a default on this quiet exit, so it stays silent.
        self.assertEqual((out.getvalue(), err.getvalue()), ('', ''))

    def test_malformed_json_returns_1_and_names_the_file_without_its_content(self):
        dev.OVERRIDE_CONFIG_FILE.write_text('{not valid')
        out, err = StringIO(), StringIO()
        with patch('sys.stdout', out), patch('sys.stderr', err):
            self.assertEqual(dev.cmd_config_get(self._args('identity.gitEmail')), 1)
        self.assertEqual(out.getvalue(), '')
        self.assertIn(str(dev.OVERRIDE_CONFIG_FILE), err.getvalue())
        self.assertIn('line 1 column 2', err.getvalue())
        self.assertNotIn('not valid', err.getvalue())

    def test_unreadable_config_returns_1_and_names_the_file(self):
        denied = PermissionError(13, 'Permission denied', str(dev.OVERRIDE_CONFIG_FILE))
        out, err = StringIO(), StringIO()
        with patch('dev.load_config', side_effect=denied), patch('sys.stdout', out), patch('sys.stderr', err):
            self.assertEqual(dev.cmd_config_get(self._args('identity.gitEmail')), 1)
        self.assertEqual(out.getvalue(), '')
        self.assertIn(str(dev.OVERRIDE_CONFIG_FILE), err.getvalue())


class TestRepoStatusConfig(unittest.TestCase):
    """A command without a workspace root for DEVCONFIG is a setup error, not a traceback."""

    def setUp(self):
        _isolate_config(self, 'no-sample-here.json')
        dev.CONFIG_DIR.mkdir(parents=True)

    def test_a_missing_workspace_root_names_the_setting_and_the_file_for_any_command(self):
        dev.OVERRIDE_CONFIG_FILE.write_text(json.dumps({
            'workspaceRoots': {'elsewhere': '/x'},
            'repos': [{'name': 'tool', 'path': 'tool', 'url': 'https://example.invalid/tool.git'}]}))
        for command in (['repo', 'status'], ['repo', 'list']):
            out, err = StringIO(), StringIO()
            with self.subTest(command=command), patch.dict(os.environ, {'DEVCONFIG': 'nowhere'}), \
                    patch('sys.argv', ['dev', *command]), patch('sys.stdout', out), patch('sys.stderr', err):
                self.assertEqual(dev.main(), 1)
                self.assertIn("No workspaceRoot found for DEVCONFIG='nowhere'", err.getvalue())
                self.assertIn(str(dev.OVERRIDE_CONFIG_FILE), err.getvalue())
                self.assertNotIn('Traceback', out.getvalue() + err.getvalue())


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

    def test_credentials_and_comment_history_stay_in_actual_home(self):
        result = self.checkout.module_python(
            'import dev\n'
            'ctx = ("https://example.invalid", "project", "repo", "branch", 17)\n'
            'print(json.dumps([str(dev.DEV_TEMP_DIR), str(dev.ADO_PAT_FILE), '
            'str(dev.ADO_TOKEN_CACHE_FILE), str(dev._pr_comment_history_path(ctx).parent)]))\n',
            cwd=self.checkout.private,
            environment={'DEV_CONFIG_OVERRIDE': str(self.checkout.private / 'dev_config.json')})
        self.assertEqual(result.returncode, 0, result.stderr)
        state = self.checkout.home / '.dev_temp'
        self.assertEqual(json.loads(result.stdout), [
            str(state), str(state / 'ado_pat.txt'), str(state / 'ado_token_cache.json'),
            str(state / 'pr-comment-history')])

    def test_credential_helper_uses_stable_primary_not_linked_launcher(self):
        result = self.checkout.module_python(
            'import dev\nprint(dev._ado_credential_helper_value())\n',
            tool=self.checkout.paired, cwd=self.checkout.private)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(shlex.split(result.stdout.strip()[1:]), [
            sys.executable, str(self.checkout.primary / 'dev.py'), 'ado', 'credential-helper'])

    def test_init_creates_private_hook_in_worktree_not_home(self):
        result = self.checkout.module_python(
            'import dev\n'
            'dev._init_env_stub()\n'
            'print(json.dumps(str(dev._env_path())))\n', cwd=self.checkout.private)
        self.assertEqual(result.returncode, 0, result.stderr)
        hook = Path(json.loads(result.stdout.splitlines()[-1]))
        self.assertEqual(hook.parent, self.checkout.private / 'dev_env')
        self.assertTrue(hook.is_file())
        self.assertFalse((self.checkout.home / 'dev_env').exists())

    def test_standalone_credential_helper_uses_its_own_stable_primary(self):
        primary, linked = self.checkout.standalone_pair()
        self.checkout.copy_modules(linked)
        standalone_home = self.checkout.root / 'standalone user home'
        standalone_home.mkdir()
        result = self.checkout.module_python(
            'import dev\nprint(dev._ado_credential_helper_value())\n', tool=linked, cwd=linked,
            environment={'HOME': str(standalone_home), 'USERPROFILE': str(standalone_home)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(shlex.split(result.stdout.strip()[1:]), [
            sys.executable, str(primary / 'dev.py'), 'ado', 'credential-helper'])


class TestCmdRepoOldIdentity(unittest.TestCase):
    """Test cmd_repo_old's config/git-derived identity resolution (no hardcoded user)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.repo_path = Path(self.temp_dir) / 'repo'
        (self.repo_path / '.git').mkdir(parents=True)
        env = patch.dict(os.environ, {'USERNAME': 'windows-user', 'USER': 'unix-user'})
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _args(self, prefix=None, days=30, delete=False):
        return argparse.Namespace(path=str(self.repo_path), prefix=prefix, days=days, delete=delete)

    @patch('dev.get_remote_url', return_value='')
    @patch('dev._scan_old_branches_git', return_value=[])
    @patch('dev._git_config_value', return_value='')
    @patch('dev.load_config', return_value={})
    def test_no_email_anywhere_errors(self, mock_load, mock_git_cfg, mock_scan, mock_remote):
        rc = dev.cmd_repo_old(self._args())
        self.assertEqual(rc, 1)
        mock_scan.assert_not_called()

    @patch('dev.get_remote_url', return_value='')
    @patch('dev._scan_old_branches_git', return_value=[])
    @patch('dev._git_config_value', return_value='someone@example.com')
    @patch('dev.load_config', return_value={})
    def test_falls_back_to_environment_and_git_email(self, mock_load, mock_git_cfg, mock_scan, mock_remote):
        rc = dev.cmd_repo_old(self._args())
        self.assertEqual(rc, 0)
        _, prefix_arg, email_arg, _cutoff = mock_scan.call_args[0]
        self.assertEqual(email_arg, 'someone@example.com')
        self.assertEqual(prefix_arg, 'user/windows-user/')

    @patch('dev.get_remote_url', return_value='')
    @patch('dev._scan_old_branches_git', return_value=[])
    @patch('dev._git_config_value', return_value='someone@example.com')
    @patch('dev.load_config', return_value={})
    def test_unix_username_fallback(self, mock_load, mock_git_cfg, mock_scan, mock_remote):
        os.environ.pop('USERNAME', None)
        self.assertEqual(dev.cmd_repo_old(self._args()), 0)
        self.assertEqual(mock_scan.call_args.args[1], 'user/unix-user/')

    @patch('dev.get_remote_url', return_value='')
    @patch('dev._scan_old_branches_git', return_value=[])
    @patch('dev._git_config_value', return_value='someone@example.com')
    @patch('dev.load_config', return_value={'identity': {'username': 'configured-user'}})
    def test_configured_username_overrides_environment(self, mock_load, mock_git_cfg, mock_scan, mock_remote):
        self.assertEqual(dev.cmd_repo_old(self._args()), 0)
        self.assertEqual(mock_scan.call_args.args[1], 'user/configured-user/')

    @patch('dev.getpass.getuser', return_value='login-user')
    @patch('dev.get_remote_url', return_value='')
    @patch('dev._scan_old_branches_git', return_value=[])
    @patch('dev._git_config_value', return_value='someone@example.com')
    @patch('dev.load_config', return_value={})
    def test_login_fallback_without_environment(self, mock_load, mock_git_cfg, mock_scan, mock_remote, mock_user):
        os.environ.pop('USERNAME', None)
        os.environ.pop('USER', None)
        self.assertEqual(dev.cmd_repo_old(self._args()), 0)
        self.assertEqual(mock_scan.call_args.args[1], 'user/login-user/')

    @patch('dev.get_remote_url', return_value='')
    @patch('dev._scan_old_branches_git', return_value=[])
    @patch('dev._git_config_value', return_value='')
    @patch('dev.load_config', return_value={'identity': {'branchPrefix': 'user/alice/',
                                                          'creatorEmail': 'alice@example.com'}})
    def test_identity_config_used_when_present(self, mock_load, mock_git_cfg, mock_scan, mock_remote):
        rc = dev.cmd_repo_old(self._args())
        self.assertEqual(rc, 0)
        _, prefix_arg, email_arg, _cutoff = mock_scan.call_args[0]
        self.assertEqual(prefix_arg, 'user/alice/')
        self.assertEqual(email_arg, 'alice@example.com')

    @patch('dev.get_remote_url', return_value='')
    @patch('dev._scan_old_branches_git', return_value=[])
    @patch('dev._git_config_value', return_value='')
    @patch('dev.load_config', return_value={'identity': {'creatorEmail': 'alice@example.com'}})
    def test_explicit_prefix_flag_overrides_identity(self, mock_load, mock_git_cfg, mock_scan, mock_remote):
        rc = dev.cmd_repo_old(self._args(prefix='user/explicit/'))
        self.assertEqual(rc, 0)
        _, prefix_arg, _email_arg, _cutoff = mock_scan.call_args[0]
        self.assertEqual(prefix_arg, 'user/explicit/')

    @patch('builtins.input', return_value='yes')
    @patch('dev._delete_ado_branch', return_value=(True, ''))
    @patch('dev._ado_get_json', return_value=None)
    @patch('dev.get_ado_token', return_value='tok')
    @patch('dev.get_remote_url', return_value='https://dev.azure.com/org/proj/_git/repo')
    @patch('dev._scan_old_branches_ado', return_value=[('origin/user/alice/x', datetime(2026, 1, 1), 300)])
    @patch('dev.load_config', return_value={'identity': {'creatorEmail': 'alice@example.com'}})
    def test_delete_stops_before_confirming_when_a_pr_lookup_fails(self, *mocks):
        confirm, delete = mocks[-1], mocks[-2]
        with patch('sys.stdout', new_callable=StringIO) as out, patch('dev.emit_error') as error:
            self.assertEqual(dev.cmd_repo_old(self._args(delete=True)), 1)
        self.assertIn('PR lookup failed', out.getvalue())
        self.assertIn('nothing was deleted', error.call_args.args[0])
        confirm.assert_not_called()
        delete.assert_not_called()


class TestCmdRepoPublish(unittest.TestCase):
    """dev repo publish rebases, checks, and pushes, retrying once when the push races."""

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.origin = self.tmp / 'origin.git'
        self.git(self.tmp, 'init', '-q', '--bare', '-b', 'main', str(self.origin))
        self.work, self.other = self.clone('work'), self.clone('other')
        self.commit(self.work, 'a.txt', 'one\n', 'initial')
        self.git(self.work, 'push', '-q', 'origin', 'HEAD:main')
        self.git(self.other, 'pull', '-q', 'origin', 'main')
        self.stderr = self.enterContext(patch('sys.stderr', new_callable=StringIO))
        self.enterContext(patch('sys.stdout', new_callable=StringIO))

    @staticmethod
    def git(repo, *command):
        return subprocess.run(['git', '-C', str(repo), *command], check=True, capture_output=True,
                              text=True).stdout.strip()

    def clone(self, name):
        self.git(self.tmp, 'clone', '-q', str(self.origin), name)
        self.git(self.tmp / name, 'config', 'user.email', 'dev@example.com')
        self.git(self.tmp / name, 'config', 'user.name', 'Dev')
        return self.tmp / name

    def commit(self, repo, name, text, message):
        (repo / name).write_text(text)
        self.git(repo, 'add', name)
        self.git(repo, 'commit', '-q', '-m', message)

    def published(self):
        return subprocess.run(['git', '--git-dir', str(self.origin), 'log', '--format=%s', 'main'], check=True,
                              capture_output=True, text=True).stdout.splitlines()

    @staticmethod
    def command(*arguments):
        arguments = [sys.executable, *arguments]
        return subprocess.list2cmdline(arguments) if os.name == 'nt' else shlex.join(arguments)

    def publish(self, *checks):
        return dev.cmd_repo_publish(argparse.Namespace(path=str(self.work), target='main', check=list(checks)))

    def test_rebases_onto_a_moved_origin_then_pushes(self):
        self.commit(self.other, 'b.txt', 'b\n', 'theirs')
        self.git(self.other, 'push', '-q', 'origin', 'HEAD:main')
        self.commit(self.work, 'c.txt', 'c\n', 'mine')
        self.assertEqual(self.publish(self.command('-c', 'pass')), 0)
        self.assertEqual(self.published(), ['mine', 'theirs', 'initial'])

    def test_a_failing_check_publishes_nothing_and_names_its_exit_code(self):
        self.commit(self.work, 'c.txt', 'c\n', 'mine')
        self.assertEqual(self.publish(self.command('-c', 'raise SystemExit(4)')), 1)
        self.assertEqual(self.published(), ['initial'])
        self.assertIn('check exited 4', self.stderr.getvalue())

    def test_a_conflict_is_aborted_and_nothing_is_published(self):
        self.commit(self.other, 'a.txt', 'theirs\n', 'theirs')
        self.git(self.other, 'push', '-q', 'origin', 'HEAD:main')
        self.commit(self.work, 'a.txt', 'mine\n', 'mine')
        head = self.git(self.work, 'rev-parse', 'HEAD')
        self.assertEqual(self.publish(), 1)
        self.assertEqual(self.git(self.work, 'rev-parse', 'HEAD'), head)
        self.assertFalse((self.work / '.git' / 'rebase-merge').exists())
        self.assertEqual(self.published(), ['theirs', 'initial'])

    def test_a_push_race_rebases_and_checks_again_once(self):
        runs = self.tmp / 'runs.txt'
        race = self.tmp / 'race.py'
        race.write_text(
            'import pathlib, subprocess, sys\n'
            f'runs, other = pathlib.Path({str(runs)!r}), {str(self.other)!r}\n'
            'first = not runs.exists()\n'
            'runs.open("a").write("run\\n")\n'
            'if first:\n'
            '    pathlib.Path(other, "b.txt").write_text("b\\n")\n'
            '    for command in (["add", "b.txt"], ["commit", "-q", "-m", "raced"], ["push", "-q", "origin", "HEAD:main"]):\n'
            '        subprocess.run(["git", "-C", other, *command], check=True)\n')
        self.commit(self.work, 'c.txt', 'c\n', 'mine')
        self.assertEqual(self.publish(self.command(str(race))), 0)
        self.assertEqual(runs.read_text().splitlines(), ['run', 'run'])
        self.assertEqual(self.published(), ['mine', 'raced', 'initial'])

    def test_tracked_changes_or_nothing_new_publish_nothing(self):
        (self.work / 'a.txt').write_text('edited\n')
        self.assertEqual(self.publish(), 1)
        self.git(self.work, 'checkout', '--', 'a.txt')
        self.assertEqual(self.publish(), 0)
        self.assertEqual(self.published(), ['initial'])

    def test_a_dev_cli_checkout_defaults_to_its_own_dev_test(self):
        (self.work / 'dev.py').write_text('')
        self.assertEqual(dev._publish_checks(self.work, None), [dev._check_markdown])
        # Either layout's test runner marks a dev_cli checkout: the package, or the root path older installs check.
        for runner in ('dev_cli/dev/test.py', 'parallel_tests.py'):
            with self.subTest(runner=runner), patch('dev.get_os_type', return_value='windows'):
                (self.work / runner).parent.mkdir(parents=True, exist_ok=True)
                (self.work / runner).write_text('')
                self.assertEqual(dev._publish_checks(self.work, None),
                                 [dev._check_markdown, [sys.executable, 'dev.py', 'test', '--wsl']])
                (self.work / runner).unlink()
        self.assertEqual(dev._publish_checks(self.work, ['make']), [dev._check_markdown, 'make'])

    def test_changed_markdown_may_keep_older_lint_findings_but_never_gains_one(self):
        lint = self.tmp / 'lint.py'
        lint.write_text('import pathlib, sys\nfound = 0\nfor name in sys.argv[1:]:\n'
                        '    for number, line in enumerate(pathlib.Path(name).read_text().splitlines(), 1):\n'
                        '        if "BAD" in line:\n'
                        '            print(f"{name}:{number}:1 error MD999/bad", file=sys.stderr)\n'
                        '            found += 1\n'
                        'sys.exit(1 if found else 0)\n')
        self.enterContext(patch('dev.load_config', return_value={}))
        self.enterContext(patch('dev._markdownlint_command', return_value=[sys.executable, str(lint)]))
        self.commit(self.work, 'notes.md', 'BAD old\n', 'old finding')
        self.git(self.work, 'push', '-q', 'origin', 'HEAD:main')
        self.commit(self.work, 'notes.md', 'BAD old\nfine\n', 'keeps the old finding')
        self.assertEqual(self.publish(), 0)
        self.git(self.work, 'mv', 'notes.md', 'moved.md')
        self.git(self.work, 'commit', '-q', '-m', 'renamed with its old finding')
        self.assertEqual(self.publish(), 0)
        self.commit(self.work, 'moved.md', 'BAD old\nfine\nBAD new\n', 'adds a finding')
        (self.work / 'docs').mkdir()
        self.commit(self.work, 'docs/new.md', 'BAD\n', 'a new file')
        self.assertEqual(self.publish(), 1)
        self.assertIn('docs/new.md has 1, 0 at origin; moved.md has 2, 1 at origin', self.stderr.getvalue())
        self.assertIn('moved.md:3:1 error MD999/bad', self.stderr.getvalue())
        self.assertEqual(self.published()[0], 'renamed with its old finding')
        with patch('dev._markdownlint_command', return_value=None):
            self.assertEqual(self.publish(), 1)
        self.assertIn("Markdown lint can't run: no installed markdownlint", self.stderr.getvalue())
        self.assertEqual(self.published()[0], 'renamed with its old finding')

    def test_a_configuration_checkout_must_load_with_the_dev_cli_it_pins(self):
        tool_origin = self.tmp / 'tool.git'
        self.git(self.tmp, 'init', '-q', '--bare', '-b', 'main', str(tool_origin))
        self.git(self.tmp, 'clone', '-q', str(tool_origin), 'tool')
        tool = self.tmp / 'tool'
        self.git(tool, 'config', 'user.email', 'dev@example.com')
        self.git(tool, 'config', 'user.name', 'Dev')
        (tool / 'dev_cli' / 'core').mkdir(parents=True)
        for package in ('dev_cli', 'dev_cli/core'):
            (tool / package / '__init__.py').write_text('')
        (tool / 'dev_cli' / 'core' / 'config.py').write_text(
            'import json\ndef load_config(sample, override):\n    return json.loads(override.read_text())\n')
        self.git(tool, 'add', 'dev_cli')
        self.commit(tool, 'ai.py', 'def provider_name(config):\n'
                    '    if set(config["ai"]) - {"team"}:\n        raise ValueError("unknown ai key")\n', 'tool')
        pin = self.git(tool, 'rev-parse', 'HEAD')
        self.git(tool, 'push', '-q', 'origin', 'HEAD:main')
        (self.work / 'dev_config.json').write_text('{"ai": {"team": {}, "newKey": 1}}')
        self.git(self.work, 'update-index', '--add', '--cacheinfo', f'160000,{pin},dev_cli')
        self.git(self.work, 'add', 'dev_config.json')
        self.git(self.work, 'commit', '-q', '-m', 'config ahead of its tool')
        self.assertEqual(dev._publish_checks(self.work, ['make'])[1], dev._check_pinned_config)
        (self.work / 'checks.py').write_text('import sys\nsys.exit(3 if sys.argv[1:] == ["abc123"] else 4)\n')
        self.assertEqual(dev._publish_checks(self.work, ['make'])[1:3], [dev._check_pinned_config, dev._check_private])
        self.assertEqual(dev._check_private(self.work, 'abc123'), 3)
        (self.work / 'checks.py').unlink()
        with patch('dev.SCRIPT_DIR', tool):
            self.assertEqual(self.publish(self.command('-c', 'pass')), 1)
            self.assertIn(f'fails with the dev_cli it pins ({pin[:12]}): ValueError: unknown ai key',
                          self.stderr.getvalue())
            self.assertEqual(self.published(), ['initial'])
            (self.work / 'dev_config.json').write_text('{"ai": {"team": {}}}')
            self.git(self.work, 'add', 'dev_config.json')
            self.git(self.work, 'commit', '-q', '-m', 'config matches')
            self.assertEqual(self.publish(), 0)
            self.assertEqual(self.published()[0], 'config matches')
            self.assertIn(pin, self.git(self.work, 'ls-tree', 'origin/main', 'dev_cli'))
            self.commit(tool, 'ai.py', 'def provider_name(config):\n    pass\n', 'unpushed tool')
            unpushed = self.git(tool, 'rev-parse', 'HEAD')
            self.git(self.work, 'update-index', '--cacheinfo', f'160000,{unpushed},dev_cli')
            self.git(self.work, 'commit', '-q', '-m', 'pin an unpushed tool')
            self.assertEqual(self.publish(), 1)
            self.assertIn(f'dev_cli {unpushed[:12]} is not on its origin/main', self.stderr.getvalue())
        self.assertEqual(self.published()[0], 'config matches')


class TestTrustClaudeWorkspace(unittest.TestCase):
    """Test auto-trusting the workspace root in ~/.claude.json"""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.workspace = str(Path(self.temp_dir) / 'workspace')
        self.orig_claude_config_file = dev.CLAUDE_CONFIG_FILE
        dev.CLAUDE_CONFIG_FILE = Path(self.temp_dir) / '.claude.json'

    def tearDown(self):
        dev.CLAUDE_CONFIG_FILE = self.orig_claude_config_file
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_noop_when_claude_config_missing(self):
        dev.trust_claude_workspace(self.workspace)
        self.assertFalse(dev.CLAUDE_CONFIG_FILE.exists())

    def test_marks_new_project_trusted(self):
        dev.CLAUDE_CONFIG_FILE.write_text(json.dumps({'projects': {}}))
        dev.trust_claude_workspace(self.workspace)
        config = json.loads(dev.CLAUDE_CONFIG_FILE.read_text())
        self.assertTrue(config['projects'][self.workspace]['hasTrustDialogAccepted'])

    def test_preserves_other_project_fields(self):
        dev.CLAUDE_CONFIG_FILE.write_text(json.dumps({
            'projects': {self.workspace: {'hasTrustDialogAccepted': False, 'allowedTools': ['Bash']}}
        }))
        dev.trust_claude_workspace(self.workspace)
        config = json.loads(dev.CLAUDE_CONFIG_FILE.read_text())
        self.assertTrue(config['projects'][self.workspace]['hasTrustDialogAccepted'])
        self.assertEqual(config['projects'][self.workspace]['allowedTools'], ['Bash'])

    def test_preserves_unrelated_top_level_keys(self):
        dev.CLAUDE_CONFIG_FILE.write_text(json.dumps({'oauthAccount': {'id': 'abc'}, 'projects': {}}))
        dev.trust_claude_workspace(self.workspace)
        config = json.loads(dev.CLAUDE_CONFIG_FILE.read_text())
        self.assertEqual(config['oauthAccount'], {'id': 'abc'})

    def test_already_trusted_is_noop(self):
        dev.CLAUDE_CONFIG_FILE.write_text(json.dumps({
            'projects': {self.workspace: {'hasTrustDialogAccepted': True}}
        }))
        mtime_before = dev.CLAUDE_CONFIG_FILE.stat().st_mtime_ns
        dev.trust_claude_workspace(self.workspace)
        self.assertEqual(dev.CLAUDE_CONFIG_FILE.stat().st_mtime_ns, mtime_before)

    def test_malformed_json_is_ignored(self):
        dev.CLAUDE_CONFIG_FILE.write_text('{not valid json')
        dev.trust_claude_workspace(self.workspace)
        self.assertEqual(dev.CLAUDE_CONFIG_FILE.read_text(), '{not valid json')


class TestNormalizeGithubUrl(unittest.TestCase):
    """Test GitHub URL normalization to SSH with correct host aliases"""

    ALIASES = {'exampleuser': 'github.com-exampleuser', 'acme-corp': 'github.com-acme'}

    def test_https_personal_account(self):
        """HTTPS URL for an aliased personal account should use its alias"""
        url = 'https://github.com/exampleuser/dotfiles.git'
        self.assertEqual(dev.normalize_github_url(url, self.ALIASES),
                          'git@github.com-exampleuser:exampleuser/dotfiles.git')

    def test_https_second_org(self):
        """HTTPS URL for a second aliased org should use its own alias"""
        url = 'https://github.com/acme-corp/acme-tools.git'
        self.assertEqual(dev.normalize_github_url(url, self.ALIASES),
                          'git@github.com-acme:acme-corp/acme-tools.git')

    def test_https_without_git_suffix(self):
        """HTTPS URL without .git suffix should still work"""
        url = 'https://github.com/exampleuser/dotfiles'
        self.assertEqual(dev.normalize_github_url(url, self.ALIASES),
                          'git@github.com-exampleuser:exampleuser/dotfiles.git')

    def test_ssh_personal_account(self):
        """SSH URL with github.com should be converted to its aliased host"""
        url = 'git@github.com:exampleuser/dotfiles.git'
        self.assertEqual(dev.normalize_github_url(url, self.ALIASES),
                          'git@github.com-exampleuser:exampleuser/dotfiles.git')

    def test_ssh_second_org(self):
        """SSH URL with github.com should be converted to the second org's alias"""
        url = 'git@github.com:acme-corp/acme-tools.git'
        self.assertEqual(dev.normalize_github_url(url, self.ALIASES),
                          'git@github.com-acme:acme-corp/acme-tools.git')

    def test_unknown_org_uses_default_host(self):
        """Org with no configured alias should use plain github.com"""
        url = 'https://github.com/unknown-org/some-repo.git'
        self.assertEqual(dev.normalize_github_url(url, self.ALIASES),
                          'git@github.com:unknown-org/some-repo.git')

    def test_no_aliases_configured_uses_default_host(self):
        """With no alias map at all, every org falls back to plain github.com"""
        url = 'https://github.com/exampleuser/dotfiles.git'
        self.assertEqual(dev.normalize_github_url(url), 'git@github.com:exampleuser/dotfiles.git')

    def test_non_github_url_unchanged(self):
        """Non-GitHub URLs should be returned unchanged"""
        url = 'https://dev.azure.com/contoso/Platform/_git/internal.service'
        self.assertEqual(dev.normalize_github_url(url), url)


class TestRunGit(unittest.TestCase):
    
    def test_run_git_on_invalid_path(self):
        success, output = dev.run_git('/nonexistent_path_for_test', 'status')
        self.assertFalse(success)


class TestBuildCommitMessage(unittest.TestCase):
    """Test commit message building from staged changes"""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.orig_script_dir = dev.SCRIPT_DIR
        dev.SCRIPT_DIR = Path(self.temp_dir)
        subprocess.run(['git', 'init'], cwd=self.temp_dir, capture_output=True)
        subprocess.run(['git', 'config', 'user.email', 'test@test.com'], cwd=self.temp_dir, capture_output=True)
        subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=self.temp_dir, capture_output=True)

    def tearDown(self):
        dev.SCRIPT_DIR = self.orig_script_dir
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_mixed_changes(self):
        """Mixed changes should show all types"""
        Path(self.temp_dir, 'existing.txt').write_text('v1')
        Path(self.temp_dir, 'to_delete.txt').write_text('bye')
        subprocess.run(['git', 'add', '.'], cwd=self.temp_dir, capture_output=True)
        subprocess.run(['git', 'commit', '-m', 'init'], cwd=self.temp_dir, capture_output=True)
        Path(self.temp_dir, 'new.txt').write_text('new')
        Path(self.temp_dir, 'existing.txt').write_text('v2')
        os.remove(Path(self.temp_dir, 'to_delete.txt'))
        subprocess.run(['git', 'add', '.'], cwd=self.temp_dir, capture_output=True)
        msg = dev._build_commit_message()
        self.assertIn('A: new.txt', msg)
        self.assertIn('M: existing.txt', msg)
        self.assertIn('D: to_delete.txt', msg)

    def test_long_message_truncated(self):
        """Long messages should fall back to summary"""
        for i in range(30):
            Path(self.temp_dir, f'file_{i:02d}_with_long_name.txt').write_text(f'content{i}')
        subprocess.run(['git', 'add', '.'], cwd=self.temp_dir, capture_output=True)
        msg = dev._build_commit_message()
        self.assertIn('30 files', msg)
        self.assertIn('30 added', msg)
        self.assertLessEqual(len(msg), 200)


class TestAdoTokenCache(unittest.TestCase):
    """Tests for the ADO token cache helpers — especially the JWT-aware expiry."""

    @staticmethod
    def _make_jwt(exp):
        """Build a minimal JWT (header.payload.sig) with the given exp claim."""
        import base64 as _b64

        def b64url(d):
            return _b64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b'=').decode()

        header = b64url({'alg': 'none', 'typ': 'JWT'})
        payload = b64url({'exp': exp, 'aud': 'test'})
        return f'{header}.{payload}.sig'

    def test_decode_jwt_exp_returns_claim(self):
        token = self._make_jwt(1234567890)
        self.assertEqual(dev._decode_jwt_exp(token), 1234567890.0)

    def test_decode_jwt_exp_handles_garbage(self):
        self.assertIsNone(dev._decode_jwt_exp(''))
        self.assertIsNone(dev._decode_jwt_exp(None))
        self.assertIsNone(dev._decode_jwt_exp('not-a-jwt'))
        self.assertIsNone(dev._decode_jwt_exp('only.two'))
        self.assertIsNone(dev._decode_jwt_exp('a.@@notbase64@@.c'))

    def test_cache_uses_jwt_exp_when_available(self):
        now = datetime.now(timezone.utc).timestamp()
        token_exp = now + 300  # token expires in 5 minutes
        token = self._make_jwt(token_exp)
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / 'ado_token_cache.json'
            with patch('dev.ADO_TOKEN_CACHE_FILE', cache_file), \
                 patch('dev.CONFIG_DIR', Path(tmp)):
                dev._cache_ado_token(token)
                cache = json.loads(cache_file.read_text())
            self.assertAlmostEqual(cache['expires'], token_exp - dev.ADO_TOKEN_EXPIRY_BUFFER, places=2)

    def test_cache_falls_back_to_heuristic_for_opaque_token(self):
        now = datetime.now(timezone.utc).timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / 'ado_token_cache.json'
            with patch('dev.ADO_TOKEN_CACHE_FILE', cache_file), \
                 patch('dev.CONFIG_DIR', Path(tmp)):
                dev._cache_ado_token('not-a-jwt')
                cache = json.loads(cache_file.read_text())
            # Should be ~now + ADO_TOKEN_CACHE_SECONDS, allow some scheduling slack.
            self.assertGreaterEqual(cache['expires'], now + dev.ADO_TOKEN_CACHE_SECONDS - 5)
            self.assertLessEqual(cache['expires'], now + dev.ADO_TOKEN_CACHE_SECONDS + 5)

    def test_get_cached_rejects_expired_jwt_even_when_cache_says_valid(self):
        """Regression: az can hand us a token already past its exp; trust the JWT."""
        now = datetime.now(timezone.utc).timestamp()
        token = self._make_jwt(now - 60)  # already expired
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / 'ado_token_cache.json'
            cache_file.write_text(json.dumps({
                'token': token,
                'expires': now + 600,  # cache thinks it's still good
            }))
            with patch('dev.ADO_TOKEN_CACHE_FILE', cache_file):
                self.assertIsNone(dev._get_cached_ado_token())

    def test_get_cached_returns_valid_token(self):
        now = datetime.now(timezone.utc).timestamp()
        token = self._make_jwt(now + 600)
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / 'ado_token_cache.json'
            cache_file.write_text(json.dumps({
                'token': token,
                'expires': now + 500,
            }))
            with patch('dev.ADO_TOKEN_CACHE_FILE', cache_file):
                self.assertEqual(dev._get_cached_ado_token(), token)

    def test_get_cached_returns_none_when_cache_expiry_passed(self):
        now = datetime.now(timezone.utc).timestamp()
        token = self._make_jwt(now + 600)
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / 'ado_token_cache.json'
            cache_file.write_text(json.dumps({
                'token': token,
                'expires': now - 1,
            }))
            with patch('dev.ADO_TOKEN_CACHE_FILE', cache_file):
                self.assertIsNone(dev._get_cached_ado_token())


class TestAdoGit(unittest.TestCase):

    @patch('dev.get_ado_token', return_value=None)
    def test_no_token_returns_error(self, mock_token):
        args = argparse.Namespace(git_args=['pull'])
        result = dev.cmd_ado_git(args)
        self.assertEqual(result, 1)

    @patch('dev.get_ado_token', return_value='test-token')
    def test_no_git_args_returns_error(self, mock_token):
        args = argparse.Namespace(git_args=[])
        result = dev.cmd_ado_git(args)
        self.assertEqual(result, 1)

    @patch('dev.get_ado_token', return_value='test-token')
    def test_strips_leading_doubledash(self, mock_token):
        args = argparse.Namespace(git_args=['--'])
        result = dev.cmd_ado_git(args)
        self.assertEqual(result, 1)

    @patch('subprocess.run')
    @patch('dev.get_ado_token', return_value='test-bearer-token')
    def test_runs_git_with_bearer_token(self, mock_token, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout='', stderr='')
        args = argparse.Namespace(git_args=['pull'])
        result = dev.cmd_ado_git(args)
        self.assertEqual(result, 0)
        call_args = mock_run.call_args[0][0]
        self.assertEqual(call_args[0], 'git')
        header_arg = [a for a in call_args if 'Authorization: Bearer' in a]
        self.assertEqual(len(header_arg), 1)
        self.assertIn('test-bearer-token', header_arg[0])
        self.assertIn('pull', call_args)

    @patch('subprocess.run')
    @patch('dev.get_ado_token', return_value='test-bearer-token')
    def test_passes_extra_git_args(self, mock_token, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout='', stderr='')
        args = argparse.Namespace(git_args=['pull', '--rebase'])
        result = dev.cmd_ado_git(args)
        self.assertEqual(result, 0)
        call_args = mock_run.call_args[0][0]
        self.assertIn('pull', call_args)
        self.assertIn('--rebase', call_args)

    @patch('subprocess.run')
    @patch('dev.get_ado_token', return_value='test-bearer-token')
    def test_clone_with_url(self, mock_token, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout='', stderr='')
        args = argparse.Namespace(git_args=['clone', 'https://dev.azure.com/org/proj/_git/repo'])
        result = dev.cmd_ado_git(args)
        self.assertEqual(result, 0)
        call_args = mock_run.call_args[0][0]
        self.assertIn('clone', call_args)
        self.assertIn('https://dev.azure.com/org/proj/_git/repo', call_args)


class TestAdoGitCli(unittest.TestCase):

    def setUp(self):
        self.token = self.enterContext(patch('dev.get_ado_token', return_value='parser-test-token'))
        self.enterContext(patch('dev._heal_ado_auth', return_value=None))
        self.enterContext(patch('dev.trust_claude_workspace'))
        self.enterContext(patch('dev.get_base_path', return_value='.'))
        self.colors = self.enterContext(patch('dev.Colors.configure'))
        self.run = self.enterContext(patch(
            'dev.subprocess.run', return_value=subprocess.CompletedProcess([], 19)))

    def test_cli_forwards_git_arguments_unchanged(self):
        cases = (
            ('subcommand', [], ['status', '--short'], ['status', '--short']),
            ('directory', [], ['-C', 'repo with spaces', 'status'],
             ['-C', 'repo with spaces', 'status']),
            ('ordered-global-options', [],
             ['--no-pager', '-Couter', '-C', 'inner', '-c', 'example.value=',
              '-c', 'example.other=a "quoted" value', 'log'],
             ['--no-pager', '-Couter', '-C', 'inner', '-c', 'example.value=',
              '-c', 'example.other=a "quoted" value', 'log']),
            ('flag-only', [], ['--version'], ['--version']),
            ('wrapper-color-option', ['--no-color'], ['-C', 'repo', 'status'],
             ['-C', 'repo', 'status']),
            ('git-color-option', [], ['--no-color', 'status'], ['--no-color', 'status']),
            ('wrapper-separator', [], ['--', '-C', 'repo', 'status'], ['-C', 'repo', 'status']),
            ('git-separator', [], ['log', '--', '--help', 'file with spaces'],
             ['log', '--', '--help', 'file with spaces']),
            ('new-git-option', [], ['--future-git-option', 'log'], ['--future-git-option', 'log']),
            ('git-help-after-options', [], ['-C', 'repo', '--help'], ['-C', 'repo', '--help']),
            ('explicit-git-help', [], ['--', '--help'], ['--help']),
        )
        for case, wrapper, arguments, expected in cases:
            with self.subTest(case=case), patch('sys.argv', ['dev', *wrapper, 'ado', 'git', *arguments]):
                self.run.reset_mock()
                self.colors.reset_mock()
                self.assertEqual(dev.main(), 19)
                self.run.assert_called_once_with([
                    'git', '-c', 'http.extraheader=Authorization: Bearer parser-test-token', *expected])
                if wrapper:
                    self.colors.assert_called_once_with(False)
                else:
                    self.colors.assert_not_called()

    def test_cli_rejects_unknown_wrapper_options(self):
        for case, arguments in (
                ('root', ['--unknown-wrapper-option', 'ado', 'git', 'status']),
                ('ado', ['ado', '--unknown-wrapper-option', 'git', 'status']),
                ('other-command', ['repo', 'status', '--unknown-wrapper-option'])):
            with self.subTest(case=case), patch('sys.argv', ['dev', *arguments]), \
                    patch('sys.stderr', new_callable=StringIO) as error:
                with self.assertRaises(SystemExit) as raised:
                    dev.main()
                self.assertEqual(raised.exception.code, 2)
                self.assertIn('unrecognized arguments', error.getvalue())
        self.token.assert_not_called()
        self.run.assert_not_called()

    def test_cli_help_does_not_authenticate(self):
        for option in ('-h', '--help'):
            with self.subTest(option=option), patch('sys.argv', ['dev', 'ado', 'git', option]), \
                    patch('sys.stdout', new_callable=StringIO) as output:
                with self.assertRaises(SystemExit) as raised:
                    dev.main()
                self.assertEqual(raised.exception.code, 0)
                self.assertIn('usage: dev ado git', output.getvalue())
        self.token.assert_not_called()
        self.run.assert_not_called()

    def test_cli_empty_arguments_do_not_authenticate(self):
        for case, arguments in (('empty', []), ('separator-only', ['--'])):
            with self.subTest(case=case), patch('sys.argv', ['dev', 'ado', 'git', *arguments]), \
                    patch('sys.stdout', new_callable=StringIO) as output:
                self.assertEqual(dev.main(), 1)
                self.assertIn('Usage: dev ado git', output.getvalue())
        self.token.assert_not_called()
        self.run.assert_not_called()


class TestParseAdoRemote(unittest.TestCase):

    def test_devazure_with_user_prefix(self):
        result = dev._parse_ado_remote('https://contoso@dev.azure.com/contoso/Platform/_git/internal.service')
        self.assertEqual(result, ('contoso', 'Platform', 'internal.service'))

    def test_devazure_without_user_prefix(self):
        result = dev._parse_ado_remote('https://dev.azure.com/contoso/Platform/_git/internal.service.ui')
        self.assertEqual(result, ('contoso', 'Platform', 'internal.service.ui'))

    def test_visualstudio_format(self):
        result = dev._parse_ado_remote('https://contoso.visualstudio.com/DefaultCollection/Platform/_git/bigrepo.tools')
        self.assertEqual(result, ('contoso', 'Platform', 'bigrepo.tools'))

    def test_github_url_returns_none(self):
        result = dev._parse_ado_remote('git@github.com-acme:acme-corp/acme-tools.git')
        self.assertIsNone(result)

    def test_with_dot_git_suffix(self):
        result = dev._parse_ado_remote('https://dev.azure.com/org/proj/_git/repo.git')
        self.assertEqual(result, ('org', 'proj', 'repo'))


@unittest.skipUnless(shutil.which('zsh'), 'zsh is not installed')
class TestShellWorkspace(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        tool = self.home / 'dev_cli'
        (tool / 'shell').mkdir(parents=True)
        for name in ('dev', 'dev.py', 'diff_view.py', 'team_commands.py', 'team_dispatch.py',
                     'team.py', 'team_watchdog.py', 'app_bridge.py', 'dev_config.json',
                     'shell/zsh.sh', 'shell/context.sh'):
            shutil.copy2(ROOT / name, tool / name)
        shutil.copytree(ROOT / 'dev_cli', tool / 'dev_cli', ignore=shutil.ignore_patterns('__pycache__'))
        (tool / 'dev').write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{tool / "dev.py"}" "$@"\n')
        (tool / 'dev_cli' / 'core' / 'runtime.py').write_text(
            'from pathlib import Path\nimport sys\n'
            'def ensure_python(): return Path(sys.executable)\n'
            'def python_bin(): return Path(sys.executable).parent\n')
        (tool / 'ai.py').write_text(
            "PROVIDERS = {'ghcopilot': None, 'claude': None, 'none': None}\n"
            "def provider_name(config): return config.get('ai', {}).get('provider', 'ghcopilot')\n"
            'def setup_ai(config, reporter): return 0\n')
        tools = self.home / 'bin'
        tools.mkdir()
        uname = tools / 'uname'
        uname.write_text('#!/bin/sh\nprintf "Darwin\\n"\n')
        uname.chmod(0o755)
        jq = tools / 'jq'
        jq.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = "--version" ]; then\n'
            '    printf "jq-1.7.1\\n"\n'
            'else\n'
            '    printf "true\\n"\n'
            'fi\n')
        jq.chmod(0o755)
        (tools / 'python3').symlink_to(sys.executable)
        self.env = dict(os.environ, HOME=str(self.home), DEVCONFIG='',
                        DEV_PROMPT_USER='',
                        DEV_CONFIG_OVERRIDE=str(self.home / 'dev_config.json'),
                        PATH=f'{tools}:/usr/bin:/bin:/usr/sbin:/sbin')

    def shell(self):
        return subprocess.run(
            [shutil.which('zsh'), '-f', '-c',
             'source "$HOME/dev_cli/shell/zsh.sh" || exit $?; '
             'printf "%s\\n" "$DEVCONFIG" "$DEV" "$PWD" "${PRIVATE_HOOK:-no}"'],
            env=self.env, text=True, capture_output=True)

    def test_explicit_machine_uses_private_override(self):
        workspace = self.home / 'custom workspace'
        workspace.mkdir()
        self.env['DEVCONFIG'] = 'my-machine'
        (self.home / 'dev_config.json').write_text(json.dumps({
            'workspaceRoots': {'my-machine': str(workspace)}, 'repos': []}))
        result = self.shell()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(),
                         ['my-machine', str(workspace), str(workspace), 'no'])

    def test_private_hook_runs_after_generic_setup(self):
        hooks = self.home / 'dev_env'
        hooks.mkdir()
        (hooks / 'env_mac.sh').write_text(
            '[[ "$DEVCONFIG" == "example-machine" ]] || return 1\n'
            'export DEVCONFIG=private-machine\nexport PRIVATE_HOOK=yes\n')
        result = self.shell()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(),
                         ['private-machine', str(self.home), str(self.home), 'yes'])

    def test_unknown_machine_reports_configuration_error(self):
        self.env['DEVCONFIG'] = 'missing'
        result = self.shell()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('No workspaceRoot found', result.stderr)

    def test_configured_username_reaches_shell(self):
        (self.home / 'dev_config.json').write_text(json.dumps({
            'identity': {'username': 'configured-user'}}))
        hooks = self.home / 'dev_env'
        hooks.mkdir()
        (hooks / 'env_mac.sh').write_text(
            '[[ "$DEV_PROMPT_USER" == "configured-user" ]] || return 1\n')
        result = self.shell()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_default_ai_profile_reaches_shell_when_present(self):
        hooks = self.home / 'dev_env'
        hooks.mkdir()
        default = self.home / 'dev_ai' / 'default'
        for name in ('COPILOT_SKILLS_DIRS', 'COPILOT_CUSTOM_INSTRUCTIONS_DIRS'):
            self.env.pop(name, None)
        for present, skills, instructions in ((False, '', ''), (True, default / 'skills', default)):
            with self.subTest(present=present):
                if present:
                    default.mkdir(parents=True)
                (hooks / 'env_mac.sh').write_text(
                    f'[[ "${{COPILOT_SKILLS_DIRS:-}}" == "{skills}" ]] || return 1\n'
                    f'[[ "${{COPILOT_CUSTOM_INSTRUCTIONS_DIRS:-}}" == "{instructions}" ]] || return 1\n')
                result = self.shell()
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_copy_config_and_initialize_profile(self):
        tool = self.home / 'dev_cli'
        blesh = self.home / '.local' / 'share' / 'blesh'
        blesh.mkdir(parents=True)
        (blesh / 'ble.sh').write_text('# existing fixture installation\n')
        subprocess.run(['git', 'init', str(tool)], check=True, capture_output=True)
        subprocess.run(['git', '-C', str(tool), 'remote', 'add', 'origin',
                        'https://example.com/dev_cli.git'], check=True, capture_output=True)
        sample_bytes = (tool / 'dev_config.json').read_bytes()
        shutil.copy2(tool / 'dev_config.json', self.home / 'dev_config.json')
        config = dev.load_jsonc(tool / 'dev_config.json')
        self.assertEqual(config['workspaceRoots']['example-machine'], '$HOME')
        self.assertEqual(config['repos'], [
            {'path': 'dev_cli', 'pathLinksTo': '$HOME/dev_cli', 'bootstrap': True}])
        self.assertEqual(config['identity']['username'], '')
        result = subprocess.run(
            [sys.executable, str(tool / 'dev.py'), 'init'],
            env=dict(self.env, SHELL='/bin/zsh'), text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = subprocess.run(
            [shutil.which('zsh'), '-f', '-c',
             'source "$HOME/.zshrc" || exit $?; dev repo root; dev repo list'],
            env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(str(self.home), result.stdout)
        self.assertIn('dev_cli', result.stdout)
        self.assertIn('https://example.com/dev_cli.git', result.stdout)
        self.assertEqual((tool / 'dev_config.json').read_bytes(), sample_bytes)


class TestCmdInit(unittest.TestCase):

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.home = self.tmpdir / 'home'
        self.home.mkdir()
        home_patch = patch('dev.Path.home', return_value=self.home)
        home_patch.start()
        self.addCleanup(home_patch.stop)
        shell_patch = patch('dev.shutil.which', return_value='shell')
        shell_patch.start()
        self.addCleanup(shell_patch.stop)

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def test_user_path_entry_is_appended_once(self):
        link = r'C:\Users\me\.dev_cli'
        with patch.dict(os.environ, {'USERPROFILE': r'C:\Users\me'}):
            for current, expected in (
                    ('', link),
                    (r'C:\tools;', rf'C:\tools;{link}'),
                    (r'C:\tools;C:\py', rf'C:\tools;C:\py;{link}'),
                    (r'C:\tools;c:\users\ME\.DEV_CLI\ ', None),
                    (r'%USERPROFILE%\.dev_cli;C:\tools', None)):
                with self.subTest(current=current):
                    self.assertEqual(dev._path_with_entry(current, link), expected)

    @patch.dict(os.environ, {'SHELL': '/bin/zsh'})
    def test_unix_zsh_already_default(self):
        self.assertEqual(dev._init_unix(), 0)
        self.assertIn(dev.ZSHRC_SOURCE_LINE, (self.home / '.zshrc').read_text())

    @patch.dict(os.environ, {'SHELL': '/bin/zsh'})
    def test_unix_preserves_existing_zshrc(self):
        profile = self.home / '.zshrc'
        profile.write_text('export MY_SETTING=1\n')
        self.assertEqual(dev._init_unix(), 0)
        self.assertEqual(dev._init_unix(), 0)
        self.assertTrue(profile.read_text().startswith('export MY_SETTING=1\n'))
        self.assertEqual(profile.read_text().count(dev.ZSHRC_SOURCE_LINE), 1)

    @patch.dict(os.environ, {'SHELL': '/bin/bash'})
    def test_unix_creates_bashrc(self):
        bashrc = self.home / '.bashrc'
        self.assertEqual(dev._init_unix(), 0)
        self.assertIn('shell/bash.sh', bashrc.read_text())

    @patch.dict(os.environ, {'SHELL': '/bin/bash'})
    def test_unix_appends_to_bashrc(self):
        bashrc = self.home / '.bashrc'
        bashrc.write_text('# existing\n')
        self.assertEqual(dev._init_unix(), 0)
        content = bashrc.read_text()
        self.assertIn('# existing', content)
        self.assertIn('shell/bash.sh', content)

    @patch.dict(os.environ, {'SHELL': '/bin/bash'})
    def test_unix_bashrc_idempotent(self):
        bashrc = self.home / '.bashrc'
        original = f'{dev.BASHRC_SOURCE_LINE}\n'
        bashrc.write_text(original)
        self.assertEqual(dev._init_unix(), 0)
        self.assertEqual(bashrc.read_text(), original)

    def test_existing_legacy_redirects_are_not_duplicated(self):
        for source, redirects in dev.LEGACY_PROFILE_SOURCES.items():
            for legacy in redirects:
                with self.subTest(source=source, legacy=legacy):
                    profile = self.home / 'legacy-profile'
                    original = f'# keep custom settings\n{legacy}\n'
                    profile.write_text(original, encoding='utf-8')
                    dev._ensure_profile_source(profile, source)
                    updated = profile.read_text(encoding='utf-8')
                    self.assertNotIn(legacy, updated)
                    self.assertIn(source, updated)
                    self.assertTrue(updated.startswith('# keep custom settings\n'))

    def test_windows_preserves_guarded_profile_source(self):
        profile = self.home / '.psrc.ps1'
        original = (
            '$DevCliRoot = "$HOME\\.dev_cli"\n'
            'if ($Host.Name -ne "ServerRemoteHost") {\n'
            '  . "$DevCliRoot\\shell\\profile.ps1"\n'
            '}\n')
        profile.write_text(original, encoding='utf-8')
        dev._ensure_profile_source(profile, dev.PSRC_SOURCE_LINE)
        self.assertEqual(profile.read_text(encoding='utf-8'), original)

    def test_windows_registers_source_when_only_commented(self):
        profile = self.home / '.psrc.ps1'
        profile.write_text('# . "$DevCliRoot\\shell\\profile.ps1"\n', encoding='utf-8')
        dev._ensure_profile_source(profile, dev.PSRC_SOURCE_LINE)
        self.assertIn(dev.PSRC_SOURCE_LINE, profile.read_text(encoding='utf-8'))

    def test_tool_link_targets_selected_primary_checkout(self):
        self.assertEqual(dev._init_tool_link(), 0)
        link = self.home / '.dev_cli'
        self.assertTrue(dev._is_dir_link(link))
        expected = checkouts.resolve_context(dev.SCRIPT_DIR).primary_root.resolve()
        self.assertEqual(link.resolve(), expected)
        self.assertEqual(dev._init_tool_link(), 0)

    def test_tool_link_refuses_unmanaged_directory(self):
        (self.home / '.dev_cli').mkdir()
        with patch('dev.emit_error') as error:
            self.assertEqual(dev._init_tool_link(), 1)
            error.assert_called_once()

    def _managed_tool_link(self, target):
        # Exercise the same junction fallback as installation on unprivileged Windows.
        with patch('dev.checkouts.resolve_context', return_value=Mock(primary_root=target)):
            self.assertEqual(dev._init_tool_link(), 0)
        self.assertEqual((self.home / '.dev_cli').resolve(), target.resolve())

    def test_tool_link_retargets_managed_home_dev_cli_link(self):
        old_target = self.home / 'dev_cli'
        old_target.mkdir()
        self._managed_tool_link(old_target)
        self.assertEqual(dev._init_tool_link(), 0)
        expected = checkouts.resolve_context(dev.SCRIPT_DIR).primary_root.resolve()
        self.assertEqual((self.home / '.dev_cli').resolve(), expected)

    def test_tool_link_repairs_broken_managed_link(self):
        old_target = self.home / 'missing-old-tool'
        old_target.mkdir()
        self._managed_tool_link(old_target)
        old_target.rmdir()
        self.assertFalse((self.home / '.dev_cli').exists())
        self.assertEqual(dev._init_tool_link(), 0)
        self.assertEqual(
            (self.home / '.dev_cli').resolve(),
            checkouts.resolve_context(dev.SCRIPT_DIR).primary_root.resolve())

    @patch.dict(os.environ, {'SHELL': '/bin/bash'})
    @patch('subprocess.run')
    @patch('shutil.which', return_value=None)
    def test_unix_does_not_require_or_install_zsh(self, mock_which, mock_run):
        self.assertEqual(dev._init_unix(), 0)
        mock_which.assert_not_called()
        mock_run.assert_not_called()
        self.assertIn(dev.BASHRC_SOURCE_LINE, (self.home / '.bashrc').read_text())

    @patch('subprocess.run')
    def test_windows_profile_already_set(self, mock_run):
        profile = self.tmpdir / 'profile.ps1'
        profile.write_text('$profile = "$HOME\\.psrc.ps1"\n. $profile\n')
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=str(profile) + '\n', stderr='')
        self.assertEqual(dev._init_windows(), 0)

    @patch('subprocess.run')
    def test_windows_creates_profile(self, mock_run):
        profile = self.tmpdir / 'Documents' / 'PowerShell' / 'Microsoft.PowerShell_profile.ps1'
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=str(profile) + '\n', stderr='')
        self.assertEqual(dev._init_windows(), 0)
        self.assertTrue(profile.exists())
        self.assertIn('.psrc.ps1', profile.read_text())
        self.assertIn(dev.PSRC_SOURCE_LINE, (self.home / '.psrc.ps1').read_text())

    @patch('subprocess.run')
    def test_windows_preserves_existing_profile(self, mock_run):
        profile = self.tmpdir / 'profile.ps1'
        profile.write_text('$env:MY_SETTING = "value"\n')
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=str(profile) + '\n', stderr='')
        self.assertEqual(dev._init_windows(), 0)
        self.assertTrue(profile.read_text().startswith('$env:MY_SETTING = "value"\n'))
        self.assertIn('.psrc.ps1', profile.read_text())

    @patch('subprocess.run')
    def test_windows_registers_both_editions_without_duplicate_redirects(self, mock_run):
        profiles = {
            'pwsh': self.tmpdir / 'PowerShell' / 'profile.ps1',
            'powershell': self.tmpdir / 'WindowsPowerShell' / 'profile.ps1',
        }
        mock_run.side_effect = lambda command, **_kwargs: subprocess.CompletedProcess(
            command, 0, stdout=str(profiles[command[0]]) + '\n', stderr='')
        self.assertEqual(dev._init_windows(), 0)
        self.assertEqual(dev._init_windows(), 0)
        for profile in profiles.values():
            self.assertEqual(profile.read_text().count('.psrc.ps1'), 1)
        self.assertEqual(
            (self.home / '.psrc.ps1').read_text().count(dev.PSRC_SOURCE_LINE), 1)

    @patch('subprocess.run')
    def test_windows_profile_discovery_failure_is_reported(self, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(
            [], 1, stdout='', stderr='profile discovery failed')
        with patch('dev.emit_error') as error:
            self.assertEqual(dev._init_windows(), 1)
        self.assertIn('profile discovery failed', error.call_args.args[0])

    @unittest.skipUnless(os.name == 'nt', 'requires native Windows PowerShell')
    def test_windows_preserves_unicode_profile_paths_from_both_shells(self):
        profile = self.tmpdir / 'Jos\u00e9' / 'profile.ps1'
        original_run = subprocess.run

        def discover(command, **kwargs):
            quoted = str(profile).replace("'", "''")
            command = [*command[:-1], command[-1].replace(
                '$PROFILE.CurrentUserCurrentHost', f"'{quoted}'")]
            return original_run(command, **kwargs)

        with patch('dev.subprocess.run', side_effect=discover):
            self.assertEqual(dev._init_windows(), 0)
        self.assertTrue(profile.exists())
        self.assertEqual(profile.read_text().count('.psrc.ps1'), 1)

    def test_unix_preserves_login_profile_and_does_not_change_shell(self):
        login = self.home / '.bash_login'
        login.write_text('export KEEP=1\n', encoding='utf-8')
        self.assertEqual(dev._init_unix(), 0)
        self.assertEqual(dev._init_unix(), 0)
        self.assertTrue(login.read_text().startswith('export KEEP=1\n'))
        self.assertEqual(login.read_text().count('. "$HOME/.bashrc"'), 1)
        self.assertFalse((self.home / '.bash_profile').exists())
        self.assertNotIn('exec zsh', (self.home / '.bashrc').read_text())

    def test_bash_keeps_existing_login_source_of_bashrc(self):
        login = self.home / '.bash_profile'
        original = 'test -f ~/.bashrc && . ~/.bashrc\n'
        login.write_text(original, encoding='utf-8')
        dev._init_bash()
        self.assertEqual(login.read_text(), original)

    @patch('dev.subprocess.run')
    def test_bash_tools_preserve_existing_installation(self, run):
        installed = self.home / '.local' / 'share' / 'blesh' / 'ble.sh'
        installed.parent.mkdir(parents=True)
        installed.write_text('# customized installation\n')
        self.assertEqual(dev._init_bash_tools(), 0)
        run.assert_not_called()
        self.assertEqual(installed.read_text(), '# customized installation\n')

    @patch('dev.subprocess.run')
    @patch('dev.terminal._git_bash', return_value=Path('native-git-bash'))
    @patch('dev.get_os_type', return_value='windows')
    def test_bash_tools_use_native_git_bash_without_profiles(self, _system, _bash, run):
        self.assertEqual(dev._init_bash_tools(), 0)
        command = run.call_args.args[0]
        self.assertEqual(command[:3], ['native-git-bash', '--noprofile', '--norc'])
        self.assertEqual(command[3], (dev.SCRIPT_DIR / 'setup' / 'install_blesh.sh').as_posix())
        self.assertEqual(run.call_args.kwargs['env']['HOME'], self.home.as_posix())
        self.assertTrue(run.call_args.kwargs['check'])
        self.assertEqual(run.call_args.kwargs['timeout'], 180)

    @patch('dev.get_os_type', return_value='linux')
    @patch('dev.emit_error')
    @patch('dev.subprocess.run')
    def test_bash_tools_report_missing_shell_and_installer_failures(self, run, error, _system):
        with patch('dev.shutil.which', return_value=None):
            self.assertEqual(dev._init_bash_tools(), 1)
        self.assertIn('Bash was not found', error.call_args.args[0])
        run.assert_not_called()
        for failure in (OSError('unavailable'), subprocess.CalledProcessError(7, 'bash'),
                        subprocess.TimeoutExpired('bash', 180)):
            with self.subTest(failure=failure):
                run.side_effect = failure
                self.assertEqual(dev._init_bash_tools(), 1)
                self.assertIn('setup failed', error.call_args.args[0])


class TestInitJq(unittest.TestCase):

    def setUp(self):
        self.which = self.enterContext(patch('dev.shutil.which', return_value='existing-jq'))
        self.run = self.enterContext(patch('dev.subprocess.run', side_effect=self.run_command))
        self.error = self.enterContext(patch('dev.emit_error'))
        self.enterContext(patch('dev.emit_ok'))

    @staticmethod
    def run_command(command, **_kwargs):
        output = 'jq-1.8.2\n' if command[-1] == '--version' else 'true\n'
        return subprocess.CompletedProcess(command, 0, stdout=output, stderr='')

    def test_existing_jq_is_verified_without_installing(self):
        self.assertEqual(dev._init_jq(), 0)
        self.assertEqual([entry.args[0] for entry in self.run.call_args_list], [
            ['existing-jq', '--version'], ['existing-jq', '-e', '.value == 42']])
        self.assertEqual(json.loads(self.run.call_args.kwargs['input']), {'value': 42})
        self.assertTrue(self.run.call_args.kwargs['check'])
        self.error.assert_not_called()

    def test_missing_jq_is_installed_with_the_native_package_manager(self):
        cases = (
            ('windows', 'winget', 1, [
                ['winget', 'install', '--id', 'jqlang.jq', '--exact', '--source', 'winget',
                 '--scope', 'user', '--accept-package-agreements', '--accept-source-agreements',
                 '--disable-interactivity']]),
            ('darwin', 'brew', 1, [['brew', 'install', 'jq']]),
            ('linux', 'apt-get', 0, [
                ['apt-get', 'update'], ['apt-get', 'install', '-y', 'jq']]),
            ('linux', 'apt-get', 1, [
                ['sudo', 'apt-get', 'update'], ['sudo', 'apt-get', 'install', '-y', 'jq']]),
            ('linux', 'dnf', 1, [['sudo', 'dnf', 'install', '-y', 'jq']]),
        )
        for system, manager, uid, commands in cases:
            with self.subTest(system=system, manager=manager, uid=uid), \
                    patch('dev.get_os_type', return_value=system), \
                    patch('dev.os.geteuid', return_value=uid, create=True):
                installations = iter((None, 'installed-jq'))
                self.which.side_effect = lambda name, **_kwargs: (
                    next(installations) if name == 'jq' else name if name == manager else None)
                self.run.reset_mock()
                self.assertEqual(dev._init_jq(), 0)
                self.assertEqual([entry.args[0] for entry in self.run.call_args_list], [
                    *commands, ['installed-jq', '--version'],
                    ['installed-jq', '-e', '.value == 42']])
        self.error.assert_not_called()

    @patch('dev.get_os_type', return_value='windows')
    def test_windows_finds_winget_links_before_installing(self, _system):
        local = str(Path(tempfile.gettempdir()) / 'jq-local-app-data')
        links = str(Path(local) / 'Microsoft' / 'WinGet' / 'Links')
        with patch.dict(os.environ, {'LOCALAPPDATA': local}):
            self.which.side_effect = lambda _name, path: (
                'linked-jq' if links in path.split(os.pathsep) else None)
            self.assertEqual(dev._init_jq(), 0)
        self.assertEqual(self.run.call_args_list[0].args[0], ['linked-jq', '--version'])
        self.assertEqual(self.run.call_count, 2)

    def test_missing_package_manager_fails_without_installing_other_tools(self):
        self.which.return_value = None
        for system in ('windows', 'darwin', 'linux'):
            with self.subTest(system=system), patch('dev.get_os_type', return_value=system):
                self.assertEqual(dev._init_jq(), 1)
                self.assertIn('package manager', self.error.call_args.args[0])
        self.run.assert_not_called()

    @patch('dev.get_os_type', return_value='darwin')
    def test_successful_installer_must_make_jq_available(self, _system):
        self.which.side_effect = (None, 'brew', None)
        self.assertEqual(dev._init_jq(), 1)
        self.assertIn('not available', self.error.call_args.args[0])
        self.assertEqual([entry.args[0] for entry in self.run.call_args_list], [
            ['brew', 'install', 'jq']])

    @patch('dev.get_os_type', return_value='darwin')
    def test_installation_and_verification_failures_are_reported(self, _system):
        version = self.run_command(['jq', '--version'])
        cases = (
            ('install', (None, 'brew'), [subprocess.CalledProcessError(7, 'brew')]),
            ('version', ('jq',), [OSError('cannot execute jq')]),
            ('query', ('jq',), [version, subprocess.CalledProcessError(1, 'jq')]),
            ('timeout', ('jq',), [subprocess.TimeoutExpired('jq', 10)]),
            ('wrong-version', ('jq',), [subprocess.CompletedProcess([], 0, stdout='')]),
            ('wrong-query', ('jq',), [
                version, subprocess.CompletedProcess([], 0, stdout='false\n')]),
        )
        for case, paths, results in cases:
            with self.subTest(case=case):
                self.which.side_effect = iter(paths)
                self.run.side_effect = results
                self.assertEqual(dev._init_jq(), 1)
                self.assertIn('jq', self.error.call_args.args[0])


class TestInitConfig(unittest.TestCase):

    def setUp(self):
        self.temp_dir = _isolate_config(self, 'dev_config.json')

    def test_errors_when_sample_missing(self):
        self.assertEqual(dev._init_config(), 1)
        self.assertFalse(dev.OVERRIDE_CONFIG_FILE.exists())

    def test_creates_override_from_sample(self):
        dev.SAMPLE_CONFIG_FILE.write_text(json.dumps({
            'workspaceRoots': {'example-machine': '$HOME'},
            'identity': {'username': ''}}))
        with patch('sys.stdin.isatty', return_value=False):
            self.assertEqual(dev._init_config(), 0)
        saved = json.loads(dev.OVERRIDE_CONFIG_FILE.read_text())
        self.assertEqual(saved['workspaceRoots']['example-machine'], '$HOME')

    def test_skips_when_override_already_exists(self):
        dev.SAMPLE_CONFIG_FILE.write_text(json.dumps({'identity': {'username': ''}}))
        dev.OVERRIDE_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        dev.OVERRIDE_CONFIG_FILE.write_text(json.dumps({'identity': {'username': 'kept'}}))
        with patch('sys.stdin.isatty', return_value=True):
            self.assertEqual(dev._init_config(), 0)
        saved = json.loads(dev.OVERRIDE_CONFIG_FILE.read_text())
        self.assertEqual(saved['identity']['username'], 'kept')

    def test_prompts_for_blank_username_when_interactive(self):
        dev.SAMPLE_CONFIG_FILE.write_text(json.dumps({'identity': {'username': ''}}))
        with patch('sys.stdin.isatty', return_value=True), \
             patch('builtins.input', return_value='alice'):
            self.assertEqual(dev._init_config(), 0)
        saved = json.loads(dev.OVERRIDE_CONFIG_FILE.read_text())
        self.assertEqual(saved['identity']['username'], 'alice')

    def test_does_not_prompt_when_username_already_set(self):
        dev.SAMPLE_CONFIG_FILE.write_text(json.dumps({'identity': {'username': 'bob'}}))
        with patch('sys.stdin.isatty', return_value=True), \
             patch('builtins.input', side_effect=AssertionError('should not prompt')):
            self.assertEqual(dev._init_config(), 0)
        saved = json.loads(dev.OVERRIDE_CONFIG_FILE.read_text())
        self.assertEqual(saved['identity']['username'], 'bob')


class TestInitAI(unittest.TestCase):
    def setUp(self):
        self.config = {'ai': {'provider': 'ghcopilot', 'skills': True}, 'repos': []}
        self.enterContext(patch('dev.load_config', side_effect=lambda: self.config))
        self.enterContext(patch('dev.OVERRIDE_CONFIG_FILE'))
        self.enterContext(patch('dev.load_jsonc', side_effect=lambda _: dict(self.config)))
        self.save = self.enterContext(patch('dev.save_config'))
        self.setup = self.enterContext(patch('dev.ai.setup_ai', return_value=0))
        self.interactive = self.enterContext(patch('sys.stdin.isatty', return_value=True))
        self.answer = self.enterContext(patch('builtins.input', return_value=''))
        self.error = self.enterContext(patch('dev.emit_error'))

    def test_enter_accepts_suggested_copilot(self):
        self.assertEqual(dev._init_ai(), 0)
        self.assertIn('[ghcopilot]', self.answer.call_args.args[0])
        self.assertEqual(self.setup.call_args.args[0], self.config)
        self.save.assert_not_called()

    def test_claude_choice_is_saved_and_dispatched(self):
        self.answer.return_value = 'claude'
        self.setup.return_value = 1
        self.assertEqual(dev._init_ai(), 1)
        selected = self.save.call_args.args[0]
        self.assertEqual(selected['ai'], {'provider': 'claude', 'skills': True})
        self.assertEqual(self.setup.call_args.args[0], selected)
        self.assertEqual(self.config['ai']['provider'], 'ghcopilot')

    def test_none_choice_disables_setup_and_is_saved(self):
        self.answer.return_value = 'none'
        self.assertEqual(dev._init_ai(), 0)
        self.assertEqual(self.save.call_args.args[0]['ai']['provider'], 'none')
        self.assertEqual(self.setup.call_args.args[0]['ai']['provider'], 'none')

    def test_existing_choice_is_suggested_without_overwriting_it(self):
        self.config['ai']['provider'] = 'none'
        self.assertEqual(dev._init_ai(), 0)
        self.assertIn('[none]', self.answer.call_args.args[0])
        self.assertEqual(self.setup.call_args.args[0]['ai']['provider'], 'none')
        self.save.assert_not_called()

    def test_noninteractive_uses_default_without_prompt(self):
        self.config = {}
        self.interactive.return_value = False
        self.assertEqual(dev._init_ai(), 0)
        self.answer.assert_not_called()
        self.assertEqual(self.save.call_args.args[0]['ai']['provider'], 'ghcopilot')

    def test_noninteractive_preserves_saved_opt_out(self):
        self.config['ai']['provider'] = 'none'
        self.interactive.return_value = False
        self.assertEqual(dev._init_ai(), 0)
        self.answer.assert_not_called()
        self.save.assert_not_called()
        self.assertEqual(self.setup.call_args.args[0]['ai']['provider'], 'none')

    def test_invalid_choice_does_not_save_or_install(self):
        self.answer.return_value = 'unknown'
        self.assertEqual(dev._init_ai(), 1)
        self.save.assert_not_called()
        self.setup.assert_not_called()
        self.error.assert_called_once()

    def test_closed_prompt_uses_suggested_provider(self):
        self.answer.side_effect = EOFError
        self.assertEqual(dev._init_ai(), 0)
        self.save.assert_not_called()
        self.assertEqual(self.setup.call_args.args[0], self.config)
        self.error.assert_not_called()


class TestCmdInitSelfHealing(unittest.TestCase):
    """dev init is idempotent: re-running it restores anything deleted,
    without touching content the user has since customized."""

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp()).resolve()
        self.home = self.tmpdir / 'home'
        self.home.mkdir()
        home_patch = patch('dev.Path.home', return_value=self.home)
        home_patch.start()
        self.addCleanup(home_patch.stop)
        runtime_patch = patch('dev.runtime.ensure_python', return_value=Path(sys.executable))
        runtime_patch.start()
        self.addCleanup(runtime_patch.stop)
        ai_patch = patch('dev.ai.setup_ai', return_value=0)
        ai_patch.start()
        self.addCleanup(ai_patch.stop)
        tools_patch = patch('dev._init_bash_tools', return_value=0)
        self.bash_tools = tools_patch.start()
        self.addCleanup(tools_patch.stop)
        self.jq_setup = self.enterContext(patch('dev._init_jq', return_value=0))
        self.user_path = self.enterContext(patch('dev._init_user_path', return_value=0))
        self.markdownlint = self.enterContext(patch('dev._init_markdownlint'))

        self.orig_script_dir = dev.SCRIPT_DIR
        self.orig_config_dir = dev.CONFIG_DIR
        self.orig_override_config_file = dev.OVERRIDE_CONFIG_FILE
        self.orig_sample_config_file = dev.SAMPLE_CONFIG_FILE
        dev.SCRIPT_DIR = self.tmpdir / 'dev_cli'  # no real python3 shim here
        dev.CONFIG_DIR = self.home
        dev.OVERRIDE_CONFIG_FILE = self.home / 'dev_config.json'
        dev.SAMPLE_CONFIG_FILE = self.tmpdir / 'dev_cli' / 'dev_config.json'
        dev.SAMPLE_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        dev.SAMPLE_CONFIG_FILE.write_text(json.dumps({
            'workspaceRoots': {'example-machine': '$HOME'}, 'identity': {'username': ''}}))

    def tearDown(self):
        dev.SCRIPT_DIR = self.orig_script_dir
        dev.CONFIG_DIR = self.orig_config_dir
        dev.OVERRIDE_CONFIG_FILE = self.orig_override_config_file
        dev.SAMPLE_CONFIG_FILE = self.orig_sample_config_file
        shutil.rmtree(self.tmpdir)

    @patch.dict(os.environ, {'SHELL': '/bin/zsh'})
    @patch('dev.get_os_type', return_value='linux')
    @patch('sys.stdin')
    def test_restores_deleted_artifacts(self, mock_stdin, _mock_os):
        mock_stdin.isatty.return_value = False
        self.assertEqual(dev.cmd_init(None), 0)
        zshrc = self.home / '.zshrc'
        env_path = dev._env_path()
        self.assertTrue(zshrc.is_file())
        self.assertTrue(dev.OVERRIDE_CONFIG_FILE.is_file())
        self.assertTrue(env_path.is_file())

        # Simulate loss of each artifact independently of the others.
        zshrc.unlink()
        dev.OVERRIDE_CONFIG_FILE.unlink()
        env_path.unlink()

        self.assertEqual(dev.cmd_init(None), 0)
        self.assertIn(dev.ZSHRC_SOURCE_LINE, zshrc.read_text())
        self.assertTrue(dev.OVERRIDE_CONFIG_FILE.is_file())
        self.assertTrue(env_path.is_file())

    @patch.dict(os.environ, {'SHELL': '/bin/zsh'})
    @patch('dev.get_os_type', return_value='linux')
    @patch('sys.stdin')
    def test_does_not_clobber_customizations(self, mock_stdin, _mock_os):
        mock_stdin.isatty.return_value = False
        self.assertEqual(dev.cmd_init(None), 0)
        dev.OVERRIDE_CONFIG_FILE.write_text(json.dumps({'identity': {'username': 'kept'}}))
        env_path = dev._env_path()
        env_path.write_text('export CUSTOM=1\n')
        (self.home / '.zshrc').write_text(
            f'export CUSTOM_RC=1\n{dev.ZSHRC_SOURCE_LINE}\n')

        self.assertEqual(dev.cmd_init(None), 0)
        self.assertEqual(json.loads(dev.OVERRIDE_CONFIG_FILE.read_text()),
                         {'identity': {'username': 'kept'}, 'ai': {'provider': 'ghcopilot'}, 'repos': []})
        self.assertEqual(env_path.read_text(), 'export CUSTOM=1\n')
        self.assertIn('export CUSTOM_RC=1', (self.home / '.zshrc').read_text())

    def test_python_failure_does_not_register_broken_profiles(self):
        with patch('dev.runtime.ensure_python', side_effect=RuntimeError('download failed')):
            with self.assertRaisesRegex(RuntimeError, 'download failed'):
                dev.cmd_init(None)
        self.assertFalse((self.home / '.zshrc').exists())
        self.assertFalse((self.home / '.psrc.ps1').exists())
        self.assertFalse(dev.OVERRIDE_CONFIG_FILE.exists())

    @patch('dev._init_ai', return_value=0)
    @patch('dev._init_windows', return_value=0)
    @patch('dev.terminal.setup_windows_terminal', return_value=0)
    @patch('sys.stdin')
    def test_bash_tools_are_provisioned_only_for_registered_platforms(
            self, stdin, _terminal, _windows, _ai):
        stdin.isatty.return_value = False
        for system, shell, expected in (
                ('windows', 'system', 0), ('windows', 'bash', 1),
                ('linux', 'system', 1), ('darwin', 'system', 1)):
            with self.subTest(system=system, shell=shell), \
                    patch('dev.get_os_type', return_value=system), \
                    patch('dev.load_config', return_value={'defaultShell': shell}):
                self.bash_tools.reset_mock()
                self.user_path.reset_mock()
                self.assertEqual(dev.cmd_init(None), 0)
                self.assertEqual(self.bash_tools.call_count, expected)
                self.assertEqual(self.user_path.call_count, int(system == 'windows'))

    @patch('dev._init_ai')
    @patch('dev.get_os_type', return_value='linux')
    @patch('sys.stdin')
    def test_bash_install_failure_stops_init(self, stdin, _system, ai_setup):
        stdin.isatty.return_value = False
        self.bash_tools.return_value = 1
        self.assertEqual(dev.cmd_init(None), 1)
        ai_setup.assert_not_called()

    @patch('dev._init_ai')
    @patch('sys.stdin.isatty', return_value=False)
    def test_jq_failure_stops_init_before_registering_profiles(self, _stdin, ai_setup):
        self.jq_setup.return_value = 1
        self.assertEqual(dev.cmd_init(None), 1)
        self.assertFalse((self.home / '.psrc.ps1').exists())
        self.assertFalse((self.home / '.bashrc').exists())
        self.assertFalse((self.home / '.zshrc').exists())
        self.bash_tools.assert_not_called()
        ai_setup.assert_not_called()

    def test_platform_hooks_do_not_adopt_legacy_files(self):
        for system, name, legacy in (
                ('windows', 'env_windows.ps1', 'env.ps1'),
                ('darwin', 'env_mac.sh', 'env.sh'),
                ('linux', 'env_linux.sh', 'env.sh')):
            with self.subTest(system=system), patch('dev.get_os_type', return_value=system):
                hooks = self.home / 'dev_env'
                hooks.mkdir(exist_ok=True)
                original = hooks / legacy
                original.write_text('# custom settings\n', encoding='utf-8')
                self.assertEqual(dev._init_env_stub(), 0)
                hook = hooks / name
                self.assertEqual(dev._env_path(), hook)
                self.assertNotIn(legacy, hook.read_text())
                self.assertNotIn('exec zsh', hook.read_text())
                self.assertNotIn('# custom settings', hook.read_text())
                self.assertEqual(original.read_text(), '# custom settings\n')
                hook.write_text('# customized platform hook\n', encoding='utf-8')
                self.assertEqual(dev._init_env_stub(), 0)
                self.assertEqual(hook.read_text(), '# customized platform hook\n')


class TestSelfUpdate(unittest.TestCase):

    def setUp(self):
        self.repo_path = dev.SCRIPT_DIR
        for target, value in (('_sync_submodules', True),
                              ('_sync_upstream', 'origin/main')):
            patcher = patch(f'dev.{target}', return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @patch('dev.run_git')
    def test_no_update_when_hash_unchanged(self, mock_git):
        def side_effect(path, *args):
            if args[0] == 'rev-parse':
                return (True, 'abc123')
            if args[0] == 'rev-list':
                return (True, '0\t0')
            return (True, '')
        mock_git.side_effect = side_effect
        self.assertTrue(dev._self_update(self.repo_path))
        calls = [c[0][1:] for c in mock_git.call_args_list]
        self.assertIn(('rev-parse', 'HEAD'), calls)
        self.assertNotIn('rebase', str(calls))

    @patch('dev.run_git')
    def test_skips_when_fetch_fails(self, mock_git):
        def side_effect(path, *args):
            if args[0] == 'fetch':
                return (False, '')
            if args[0] == 'rev-parse':
                return (True, 'abc123')
            return (True, '')
        mock_git.side_effect = side_effect
        self.assertFalse(dev._self_update(self.repo_path))

    @patch('dev.emit_error')
    @patch('dev.run_git')
    def test_commit_failure_stops_both_callers(self, mock_git, mock_error):
        callers = {'_self_update': lambda: dev._self_update(self.repo_path),
                   'sync_rcfiles_push': dev.sync_rcfiles_push}
        for name, call in callers.items():
            for step, verb in (('add', 'stage'), ('status', 'inspect'), ('commit', 'commit')):
                with self.subTest(caller=name, step=step):
                    mock_git.reset_mock()
                    mock_error.reset_mock()
                    mock_git.side_effect = lambda path, *args, step=step: (
                        (False, 'boom') if args[0] == step
                        else (True, {'status': 'M dev.py', 'symbolic-ref': 'main'}.get(args[0], '')))
                    with patch('dev._sync_repo_dir', return_value=self.repo_path):
                        self.assertFalse(call())
                    mock_error.assert_called_once_with(f'Cannot {verb} rcfiles: boom')
                    self.assertNotIn('rev-list', [c.args[1] for c in mock_git.call_args_list])

    @patch('subprocess.run')
    @patch('dev.get_default_branch', return_value='main')
    @patch('dev.run_git')
    def test_sets_pulled_rcfiles_on_remote_rebase(self, mock_git, mock_branch, mock_subprocess):
        """_self_update sets _DEV_PULLED_RCFILES only when remote commits are pulled."""
        call_count = [0]
        def side_effect(path, *args):
            if args[0] == 'rev-parse':
                call_count[0] += 1
                if call_count[0] == 1:
                    return (True, 'oldhash')
                elif call_count[0] == 2:
                    return (True, 'oldhash')
                else:
                    return (True, 'newhash')
            if args[0] == 'rev-list':
                return (True, '0\t1')
            if args[0] == 'log':
                return (True, 'abc123 some commit')
            return (True, '')
        mock_git.side_effect = side_effect
        mock_subprocess.return_value = subprocess.CompletedProcess(args=[], returncode=0)
        os.environ.pop('_DEV_PULLED_RCFILES', None)
        with self.assertRaises(SystemExit) as ctx:
            dev._self_update(self.repo_path)
        self.assertEqual(ctx.exception.code, 0)
        mock_subprocess.assert_called_once()
        self.assertEqual(os.environ.pop('_DEV_PULLED_RCFILES'), 'abc123 some commit')

    @patch('subprocess.run')
    @patch('dev.get_default_branch', return_value='main')
    @patch('dev.run_git')
    def test_no_pulled_rcfiles_on_local_commit_only(self, mock_git, mock_branch, mock_subprocess):
        """_self_update does NOT set _DEV_PULLED_RCFILES for local-only commits."""
        call_count = [0]
        def side_effect(path, *args):
            if args[0] == 'rev-parse':
                call_count[0] += 1
                if call_count[0] == 1:
                    return (True, 'oldhash')
                else:
                    return (True, 'newhash')
            if args[0] == 'rev-list':
                return (True, '0\t0')
            if args[0] == 'status':
                return (True, 'M dev.py')
            return (True, '')
        mock_git.side_effect = side_effect
        mock_subprocess.return_value = subprocess.CompletedProcess(args=[], returncode=0)
        os.environ.pop('_DEV_PULLED_RCFILES', None)
        with self.assertRaises(SystemExit):
            dev._self_update(self.repo_path)
        self.assertNotIn('_DEV_PULLED_RCFILES', os.environ)


class TestSyncSubmodules(unittest.TestCase):
    """Submodule updates must not commit unrelated parent edits."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.base_path = Path(self.temp_dir)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @patch('dev.run_git')
    def test_noop_without_gitmodules(self, mock_git):
        self.assertTrue(dev._sync_submodules(self.base_path))
        mock_git.assert_not_called()

    @patch('dev.run_git')
    def test_update_failure_skips_commit(self, mock_git):
        (self.base_path / '.gitmodules').write_text('[submodule "dev_cli"]\n')

        def side_effect(repo, *args):
            if args[0] == 'config':
                return (True, 'submodule.dev_cli.path dev_cli')
            if args[:2] == ('submodule', 'update'):
                return (False, 'network error')
            self.fail(f"unexpected git call: {args}")
        mock_git.side_effect = side_effect

        self.assertFalse(dev._sync_submodules(self.base_path))
        calls = [c.args[1] for c in mock_git.call_args_list]
        self.assertNotIn('commit', calls)


class TestSplitRepositorySync(unittest.TestCase):
    """Exercise the split using real local parent and submodule remotes."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.parent = self.base / 'home'
        self.tool = self.base / 'tool'
        self.remote = self.base / 'tool.git'
        self.parent_remote = self.base / 'home.git'
        for repo in (self.parent, self.tool):
            self.git(self.base, 'init', '--initial-branch=main', str(repo))
            self.git(repo, 'config', 'user.name', 'Test')
            self.git(repo, 'config', 'user.email', 'test@example.com')
        (self.tool / 'dev.py').write_text('print("tool")\n')
        self.git(self.tool, 'add', 'dev.py')
        self.git(self.tool, 'commit', '-m', 'add tool')
        self.git(self.base, 'clone', '--bare', str(self.tool), str(self.remote))
        self.git(self.tool, 'remote', 'add', 'origin', str(self.remote))
        self.git(self.parent, '-c', 'protocol.file.allow=always', 'submodule', 'add',
                 '-b', 'main', str(self.remote), 'dev_cli')
        self.child = self.parent / 'dev_cli'
        self.git(self.child, 'config', 'user.name', 'Test')
        self.git(self.child, 'config', 'user.email', 'test@example.com')
        self.git(self.parent, 'commit', '-am', 'add submodule')
        self.git(self.base, 'clone', '--bare', str(self.parent), str(self.parent_remote))
        self.git(self.parent, 'remote', 'add', 'origin', str(self.parent_remote))
        self.git(self.parent, 'fetch', 'origin')
        self.git(self.parent, 'branch', '--set-upstream-to=origin/main')
        for patcher in (patch('dev.SCRIPT_DIR', self.child),
                        patch.dict(os.environ, {'GIT_ALLOW_PROTOCOL': 'file'})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def git(self, path, *args):
        location = '--git-dir' if path in (self.remote, self.parent_remote) else '-C'
        return subprocess.run(['git', location, str(path), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def test_sync_root_is_parent_not_workspace(self):
        self.assertEqual(dev._sync_repo_dir().resolve(), self.parent.resolve())
        with patch('dev.SCRIPT_DIR', self.tool):
            self.assertEqual(dev._sync_repo_dir().resolve(), self.tool.resolve())

    def test_updates_detached_submodule_without_committing_parent_edits(self):
        self.git(self.child, 'checkout', '--detach')
        parent_head = self.git(self.parent, 'rev-parse', 'HEAD')
        (self.parent / 'private.txt').write_text('keep this edit\n')
        (self.tool / 'dev.py').write_text('print("updated tool")\n')
        self.git(self.tool, 'commit', '-am', 'update tool')
        self.git(self.tool, 'push', 'origin', 'main')
        self.assertTrue(dev._sync_submodules(self.parent))
        self.assertEqual(self.git(self.child, 'rev-parse', 'HEAD'),
                         self.git(self.tool, 'rev-parse', 'HEAD'))
        self.assertEqual(self.git(self.parent, 'rev-parse', 'HEAD'), parent_head)
        self.assertEqual(self.git(self.parent, 'diff', '--cached'), '')
        self.assertEqual((self.parent / 'private.txt').read_text(), 'keep this edit\n')

    def test_dirty_child_blocks_parent_sync(self):
        (self.child / 'dev.py').write_text('uncommitted work\n')
        self.assertFalse(dev._self_update(self.parent))
        self.assertEqual((self.child / 'dev.py').read_text(), 'uncommitted work\n')
        self.assertEqual(self.git(self.parent, 'diff', '--cached'), '')

    def test_unpublished_child_commit_is_not_discarded(self):
        self.git(self.child, 'checkout', '--detach')
        (self.child / 'dev.py').write_text('local work\n')
        self.git(self.child, 'commit', '-am', 'change tool locally')
        before = self.git(self.child, 'rev-parse', 'HEAD')
        self.assertFalse(dev._sync_submodules(self.parent))
        self.assertEqual(self.git(self.child, 'rev-parse', 'HEAD'), before)

    def test_initializes_submodule_in_fresh_clone(self):
        clone = self.base / 'fresh-home'
        self.git(self.base, 'clone', str(self.parent_remote), str(clone))
        self.assertTrue(dev._sync_submodules(clone))
        self.assertTrue((clone / 'dev_cli' / 'dev.py').is_file())

    def test_push_updates_parent_feature_branch_only(self):
        branch = 'user/test/split'
        self.git(self.parent, 'switch', '-c', branch)
        self.git(self.parent, 'push', '-u', 'origin', branch)
        main_before = self.git(self.parent_remote, 'rev-parse', 'main')
        tool_before = self.git(self.remote, 'rev-parse', 'main')
        (self.parent / 'private.txt').write_text('private configuration\n')
        self.assertTrue(dev.sync_rcfiles_push())
        self.assertEqual(self.git(self.parent_remote, 'rev-parse', branch),
                         self.git(self.parent, 'rev-parse', 'HEAD'))
        self.assertEqual(self.git(self.parent_remote, 'rev-parse', 'main'), main_before)
        self.assertEqual(self.git(self.remote, 'rev-parse', 'main'), tool_before)
        self.assertEqual(dev._sync_upstream(self.parent), f'origin/{branch}')

    def test_bootstrap_entry_needs_no_url_or_second_sync(self):
        config = {'repos': [{
            'path': 'home',
            'pathLinksTo': str(self.parent),
            'bootstrap': True,
        }]}
        with patch('dev._self_update', return_value=True), \
             patch('dev.sync_rcfiles_push', return_value=True), \
             patch('dev.load_config', return_value=config), \
             patch('dev.get_base_path', return_value=str(self.parent)), \
             patch('dev._sync_repo_latest') as repo_sync, \
             patch('dev._ensure_link'), \
             patch('dev.emit_ok') as success:
            self.assertEqual(dev.cmd_repo_sync(argparse.Namespace()), 0)
        success.assert_called_once_with('home (updated during bootstrap)')
        repo_sync.assert_not_called()

    def test_home_bootstrap_uses_home_outside_workspace(self):
        workspace = self.base / 'workspace'
        config = {'repos': [{'path': 'home', 'pathLinksTo': '$HOME', 'bootstrap': True}]}
        with patch('dev.Path.home', return_value=self.parent), \
             patch('dev.load_config', return_value=config), \
             patch('dev.get_base_path', return_value=str(workspace)):
            self.assertEqual(dev.cmd_repo_sync(argparse.Namespace()), 0)
        self.assertEqual((workspace / 'home').resolve(), self.parent.resolve())
        self.assertEqual(dev._sync_repo_dir().resolve(), self.parent.resolve())

    def test_linked_clone_uses_home_not_workspace(self):
        workspace = self.base / 'workspace'
        home = self.base / 'new-home'
        home.mkdir()
        config = {'repos': [{
            'path': 'home', 'pathLinksTo': '$HOME', 'remoteUrl': str(self.parent_remote),
        }]}
        with patch('dev.Path.home', return_value=home), \
             patch('dev.load_config', return_value=config), \
             patch('dev.get_base_path', return_value=str(workspace)), \
             patch('dev.confirm', return_value=True):
            self.assertEqual(dev.cmd_repo_sync(argparse.Namespace()), 0)
        self.assertTrue((home / '.git').is_dir())
        self.assertEqual((workspace / 'home').resolve(), home.resolve())
        self.assertEqual(self.git(home, 'rev-parse', 'HEAD'),
                         self.git(self.parent_remote, 'rev-parse', 'main'))

    def test_linked_non_git_home_preserves_existing_files(self):
        workspace = self.base / 'workspace'
        home = self.base / 'new-home'
        home.mkdir()
        profile = home / '.profile'
        profile.write_text('keep my profile\n')
        for bootstrap in (False, True):
            config = {'repos': [{
                'path': 'home', 'pathLinksTo': '$HOME',
                'remoteUrl': str(self.parent_remote), 'bootstrap': bootstrap,
            }]}
            with self.subTest(bootstrap=bootstrap), \
                 patch('dev.Path.home', return_value=home), \
                 patch('dev.load_config', return_value=config), \
                 patch('dev.get_base_path', return_value=str(workspace)), \
                 patch('dev.confirm') as confirm, \
                 patch('sys.stderr', new_callable=StringIO) as errors:
                self.assertEqual(dev.cmd_repo_sync(argparse.Namespace()), 1)
                self.assertIn(str(home), errors.getvalue())
                confirm.assert_not_called()
            self.assertEqual(profile.read_text(), 'keep my profile\n')
            self.assertFalse((home / '.git').exists())
            self.assertFalse((workspace / 'home').exists())


class TestEnsureLink(unittest.TestCase):
    """Test _ensure_link symlink creation"""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.base = Path(self.temp_dir)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_creates_symlink(self):
        """pathLinksTo repo should get a symlink from workspace path"""
        repo_path = self.base / 'actual_repo'
        repo_path.mkdir()
        (repo_path / '.git').mkdir()

        link_path = self.base / 'workspace' / 'test'

        dev._ensure_link(link_path, repo_path)

        self.assertTrue(dev._is_dir_link(link_path))
        self.assertEqual(link_path.resolve(), repo_path.resolve())

    def test_no_symlink_when_same_path(self):
        """No symlink when link_path == repo_path"""
        repo_path = self.base / 'repo'
        repo_path.mkdir()

        dev._ensure_link(repo_path, repo_path)

        self.assertFalse(repo_path.is_symlink())

    def test_replaces_stale_symlink(self):
        """Stale symlink should be replaced"""
        old_target = self.base / 'old'
        old_target.mkdir()
        new_target = self.base / 'new'
        new_target.mkdir()

        link_path = self.base / 'link'
        dev._ensure_link(link_path, old_target)
        self.assertEqual(link_path.resolve(), old_target.resolve())

        dev._ensure_link(link_path, new_target)

        self.assertTrue(dev._is_dir_link(link_path))
        self.assertEqual(link_path.resolve(), new_target.resolve())

    def test_skips_when_real_dir_exists(self):
        """Should not replace a real directory with a symlink"""
        repo_path = self.base / 'actual'
        repo_path.mkdir()
        link_path = self.base / 'existing_dir'
        link_path.mkdir()
        (link_path / 'file.txt').write_text('data')

        dev._ensure_link(link_path, repo_path)

        self.assertFalse(link_path.is_symlink())
        self.assertTrue((link_path / 'file.txt').exists())

    def test_idempotent_when_correct(self):
        """Calling again with correct symlink should be a no-op"""
        repo_path = self.base / 'repo'
        repo_path.mkdir()
        link_path = self.base / 'link'
        dev._ensure_link(link_path, repo_path)

        dev._ensure_link(link_path, repo_path)

        self.assertTrue(dev._is_dir_link(link_path))
        self.assertEqual(link_path.resolve(), repo_path.resolve())


class TestNormalizeUrlForComparison(unittest.TestCase):

    def test_ado_with_credentials_matches_without(self):
        url1 = 'https://AzToken123@dev.azure.com/contoso/Platform/_git/bigrepo.infra'
        url2 = 'https://contoso@dev.azure.com/contoso/Platform/_git/bigrepo.infra'
        self.assertEqual(dev._normalize_url_for_comparison(url1),
                         dev._normalize_url_for_comparison(url2))

    def test_ado_without_credentials_matches_config(self):
        url1 = 'https://dev.azure.com/contoso/Platform/_git/internal.service'
        url2 = 'https://contoso@dev.azure.com/contoso/Platform/_git/internal.service'
        self.assertEqual(dev._normalize_url_for_comparison(url1),
                         dev._normalize_url_for_comparison(url2))

    def test_github_ssh_alias_matches_plain(self):
        url1 = 'git@github.com-exampleuser:exampleuser/dotfiles.git'
        url2 = 'git@github.com:exampleuser/dotfiles.git'
        self.assertEqual(dev._normalize_url_for_comparison(url1),
                         dev._normalize_url_for_comparison(url2))

    def test_github_work_alias_matches_plain(self):
        url1 = 'git@github.com-acme:acme-corp/acme-tools.git'
        url2 = 'git@github.com:acme-corp/acme-tools.git'
        self.assertEqual(dev._normalize_url_for_comparison(url1),
                         dev._normalize_url_for_comparison(url2))

    def test_trailing_dot_git_ignored(self):
        url1 = 'https://dev.azure.com/contoso/Platform/_git/repo.git'
        url2 = 'https://dev.azure.com/contoso/Platform/_git/repo'
        self.assertEqual(dev._normalize_url_for_comparison(url1),
                         dev._normalize_url_for_comparison(url2))

    def test_different_repos_do_not_match(self):
        url1 = 'https://dev.azure.com/contoso/Platform/_git/repo-a'
        url2 = 'https://dev.azure.com/contoso/Platform/_git/repo-b'
        self.assertNotEqual(dev._normalize_url_for_comparison(url1),
                            dev._normalize_url_for_comparison(url2))

    def test_sync_skips_non_ado_repos(self):
        """_parse_ado_remote returns None for non-ADO URLs, so sync won't fix them."""
        github_url = 'git@github.com-exampleuser:exampleuser/dotfiles.git'
        self.assertIsNone(dev._parse_ado_remote(github_url))


class TestResolvePrContextById(unittest.TestCase):

    CONFIG = {'repos': [
        {'remoteUrl': 'https://dev.azure.com/contoso/Platform/_git/listed'},
        {'remoteUrl': 'https://dev.azure.com/contoso/Platform/_git/other'},
        {'remoteUrl': 'https://dev.azure.com/contoso/Tools/_git/tools'},
    ]}

    @patch('dev.get_ado_token', return_value='fake-token')
    @patch('dev.load_config', return_value=CONFIG)
    def test_finds_pr_in_unlisted_repo_of_known_project(self, _config, _token):
        pr = {'repository': {'name': 'unlisted'}, 'sourceRefName': 'refs/heads/user/me/fix'}
        args = argparse.Namespace(id=42)
        with patch('dev._ado_get_json', side_effect=[None, pr]) as get:
            context = dev._resolve_pr_context(args)
        self.assertEqual(context[:5], ('contoso', 'Tools', 'unlisted', 'user/me/fix', 42))
        self.assertIs(args.resolved_pr, pr)
        self.assertEqual([call.args[0].split('/_apis/')[0] for call in get.call_args_list],
                         ['https://dev.azure.com/contoso/Platform', 'https://dev.azure.com/contoso/Tools'])

    @patch('dev.get_ado_token', return_value='fake-token')
    @patch('dev.load_config', return_value=CONFIG)
    def test_reports_pr_missing_from_known_projects(self, _config, _token):
        with patch('dev._ado_get_json', return_value=None), patch('dev.emit_error') as error:
            self.assertIsNone(dev._resolve_pr_context(argparse.Namespace(id=42)))
        error.assert_called_once_with('PR !42 not found in known projects')


class TestRequirePr(unittest.TestCase):

    def require(self, context):
        with patch('dev._resolve_pr_context', return_value=context), patch('dev.emit_error') as error:
            return dev._require_pr(argparse.Namespace()), error

    def test_a_failed_lookup_adds_no_second_error(self):
        target, error = self.require(None)
        self.assertIsNone(target)
        error.assert_not_called()

    def test_a_branch_without_a_pr_reports_it(self):
        target, error = self.require(('contoso', 'Platform', 'repo', 'main', None, 'az', None))
        self.assertIsNone(target)
        error.assert_called_once_with('No active PR found for this branch')

    def test_a_resolved_pr_returns_its_location_and_id(self):
        target, error = self.require(('contoso', 'Platform', 'repo', 'main', 42, 'az', None))
        self.assertEqual(target, ('contoso', 'Platform', 'repo', 42))
        error.assert_not_called()


class TestAdoPrMentions(unittest.TestCase):

    URL = 'https://dev.azure.com/contoso/Platform/_git/repo/pullrequest/123'

    def mention(self, text, org='contoso', project='Platform'):
        return dev._ado_pr_mentions(text, org, project)

    def test_same_project_pr_links_become_mentions(self):
        for label, text, expected in (
                ('bare', f'Follows {self.URL}.', 'Follows !123.'),
                ('trailing-slash', f'{self.URL}/', '!123'),
                ('autolink', f'<{self.URL}>', '!123'),
                ('labelled-with-id', f'[PR 123]({self.URL})', '!123'),
                ('labelled', f'Stacked on [the base]({self.URL})', 'Stacked on the base (!123)'),
                ('case-and-user', 'https://me@dev.azure.com/CONTOSO/platform/_git/repo/pullrequest/123', '!123'),
                ('visualstudio', 'https://contoso.visualstudio.com/DefaultCollection/Platform/_git/repo/pullrequest/123',
                 '!123'),
                ('encoded-project', 'https://dev.azure.com/contoso/My%20Project/_git/r/pullrequest/7', '!7')):
            with self.subTest(case=label):
                project = 'My Project' if label == 'encoded-project' else 'Platform'
                self.assertEqual(self.mention(text, project=project), (expected, 1))

    def test_deep_links_other_projects_and_code_are_kept(self):
        for label, text in (
                ('files-deep-link', f'{self.URL}?_a=files&path=/dev.py'),
                ('fragment', f'{self.URL}#discussion'),
                ('deeper-path', f'{self.URL}/files'),
                ('other-project', 'https://dev.azure.com/contoso/Tools/_git/repo/pullrequest/123'),
                ('other-org', 'https://dev.azure.com/fabrikam/Platform/_git/repo/pullrequest/123'),
                ('inline-code', f'`{self.URL}`'),
                ('code-block', f'```\n{self.URL}\n```'),
                ('html-attribute', f'<a href="{self.URL}">x</a>'),
                ('not-a-pr', 'https://dev.azure.com/contoso/Platform/_git/repo/commit/abc')):
            with self.subTest(case=label):
                self.assertEqual(self.mention(text), (text, 0))


class TestPrHistory(unittest.TestCase):
    def thread(self, kind, time, text, deleted=False):
        return {'properties': {'CodeReviewThreadType': {'$value': kind}}, 'publishedDate': time, 'isDeleted': deleted,
                'comments': [{'content': text}]}

    def test_history_keeps_state_changes_oldest_first_and_skips_the_rest(self):
        threads = [self.thread('StatusUpdate', '2026-12-16T21:50:13Z', 'Ada updated the pull request status to Abandoned'),
                   self.thread('IsDraftUpdate', '2026-12-16T18:45:39Z', 'Ada published the pull request.'),
                   self.thread('RefUpdate', '2026-12-16T18:00:00Z', 'The reference was updated.'),
                   self.thread('AutoCompleteUpdate', '2026-12-16T18:46:30Z', 'Ada set auto-complete', deleted=True),
                   {'comments': [{'content': 'A review comment'}]}]
        self.assertEqual([item['text'] for item in dev._pr_history(threads)],
                         ['Ada published the pull request.', 'Ada updated the pull request status to Abandoned'])

    def test_unreadable_threads_print_unknown_not_an_empty_history(self):
        entry = {'id': 1, 'draft': False, 'status': 'active', 'mergeStatus': None, 'mergeCommit': None, 'title': 't',
                 'repository': 'r', 'source': 's', 'sourceCommit': None, 'target': 'm', 'targetCommit': None,
                 'autoComplete': False, 'labels': [], 'workItems': [], 'reviewers': [], 'url': 'u', 'history': None}
        with patch('builtins.print') as printed:
            dev._print_pr_show(entry)
        self.assertIn('  history: unknown (could not read the PR threads)', [call.args[0] for call in printed.call_args_list])


class TestCmdPrLink(unittest.TestCase):

    def test_links_use_each_prs_resolved_repository_and_report_missing_ones(self):
        def resolve(args):
            if args.id == 99:
                return None
            args.resolved_pr = {'title': 'Fix [it]'}
            return ('contoso', 'My Project', {1: 'tools.infra', 2: 'tools'}[args.id], 'b', args.id, 'az', None)

        with patch('dev._resolve_pr_context', side_effect=resolve), \
                patch('sys.stdout', new_callable=StringIO) as out:
            rc = dev.cmd_pr_link(argparse.Namespace(id=1, ids=[2, 1, 99]))
        self.assertEqual(rc, 1)
        self.assertEqual(out.getvalue().splitlines(), [
            r'[PR 1 Fix \[it\]](https://dev.azure.com/contoso/My%20Project/_git/tools.infra/pullrequest/1)',
            r'[PR 2 Fix \[it\]](https://dev.azure.com/contoso/My%20Project/_git/tools/pullrequest/2)'])


class TestCmdPrDesc(unittest.TestCase):

    def setUp(self):
        self.remember = self.enterContext(patch('dev._remember_description'))
        self.pending = self.enterContext(patch('dev._remember_pending'))

    def _make_args(self, **kwargs):
        defaults = dict(description=None, repo=None, branch=None, id=None)
        defaults.update(kwargs)
        return argparse.Namespace(**defaults)

    @patch('dev.get_ado_token', return_value='fake-token')
    @patch('dev._resolve_pr_context')
    def test_no_input_reads_description(self, mock_ctx, mock_token):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        pr_json = json.dumps({'description': 'existing desc'}).encode()
        mock_resp = type('R', (), {'read': lambda self: pr_json, '__enter__': lambda self: self, '__exit__': lambda *a: None})()
        with patch('urllib.request.urlopen', return_value=mock_resp):
            rc = dev.cmd_pr_desc(self._make_args())
        self.assertEqual(rc, 0)

    @patch('dev._resolve_pr_context')
    def test_no_pr_found_returns_error(self, mock_ctx):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', None, 'az', None)
        rc = dev.cmd_pr_desc(self._make_args())
        self.assertEqual(rc, 1)

    @patch('dev._resolve_pr_context')
    def test_empty_description_reads_current(self, mock_ctx):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        pr_json = json.dumps({'description': 'existing desc'}).encode()
        mock_resp = type('R', (), {
            'read': lambda self: pr_json,
            '__enter__': lambda self: self,
            '__exit__': lambda *a: None,
        })()
        with patch('dev.get_ado_token', return_value='fake-token'), \
             patch('urllib.request.urlopen', return_value=mock_resp):
            rc = dev.cmd_pr_desc(self._make_args(description=[]))
        self.assertEqual(rc, 0)

    @patch('dev._print_pr_description', return_value=0)
    @patch('subprocess.run')
    @patch('dev._resolve_pr_context')
    def test_description_updates(self, mock_ctx, mock_run, mock_print):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        mock_run.return_value = type('R', (), {'returncode': 0})()
        rc = dev.cmd_pr_desc(self._make_args(description=['new desc']))
        self.assertEqual(rc, 0)
        mock_print.assert_called_once()

    @patch('dev._print_pr_description', return_value=0)
    @patch('subprocess.run')
    @patch('dev._resolve_pr_context')
    def test_multiline_description_updates(self, mock_ctx, mock_run, mock_print):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        mock_run.return_value = type('R', (), {'returncode': 0})()
        rc = dev.cmd_pr_desc(self._make_args(description=['# Title', 'Body', '', '- item']))
        self.assertEqual(rc, 0)
        mock_print.assert_called_once()

    @patch('dev._print_pr_description', return_value=0)
    @patch('dev._resolve_pr_context')
    def test_description_pr_links_are_sent_as_mentions(self, mock_ctx, _print):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        sent = []

        def run(cmd, **_kwargs):
            with open(cmd[cmd.index('--description') + 1][1:], encoding='utf-8') as f:
                sent.append(f.read())
            return type('R', (), {'returncode': 0})()

        with patch('subprocess.run', side_effect=run), patch('sys.stdout', new_callable=StringIO):
            dev.cmd_pr_desc(self._make_args(
                description=['Base: https://dev.azure.com/contoso/Platform/_git/repo/pullrequest/41']))
        self.assertEqual(sent, ['Base: !41'])
        self.pending.assert_called_once_with('contoso', 42, 'Base: !41', None)
        self.remember.assert_called_once_with('contoso', 'Platform', 'repo', 42, 'Base: !41', None)

    @patch('dev._resolve_pr_context', return_value=('contoso', 'Platform', 'repo', 'main', 42, 'az', None))
    def test_a_title_alone_is_set_recorded_with_the_live_description_and_warned(self, _ctx):
        live = {'pullRequestId': 42, 'description': 'Body.'}
        with patch('subprocess.run', return_value=type('R', (), {'returncode': 0})()) as run, \
                patch('dev._fetch_pr', return_value=live), patch('dev._print_pr_description', return_value=0), \
                patch('sys.stdout', new_callable=StringIO) as out:
            self.assertEqual(dev.cmd_pr_desc(self._make_args(title='[A] Fix x, add y')), 0)
        command = run.call_args.args[0]
        self.assertEqual(command[command.index('--title') + 1], '[A] Fix x, add y')
        self.assertNotIn('--description', command)
        self.pending.assert_called_once_with('contoso', 42, 'Body.', '[A] Fix x, add y')
        self.remember.assert_called_once_with('contoso', 'Platform', 'repo', 42, 'Body.', '[A] Fix x, add y')
        self.assertIn('Title: the title joins changes (",")', out.getvalue())

    @patch('dev._resolve_pr_context', return_value=('contoso', 'Platform', 'repo', 'main', 42, 'az', None))
    def test_a_description_breaking_an_exact_rule_is_not_sent_and_check_reads_the_live_one(self, _ctx):
        own = {'pullRequestId': 42, 'repository': {'project': {'id': 'pid'}}, 'description': 'Fix it.\n\n'
               'Test run: https://dev.azure.com/contoso/Platform/_build/results?buildId=9'}
        with patch('subprocess.run') as run, patch('sys.stderr', new_callable=StringIO) as err, \
                patch('dev._fetch_pr', return_value=own), \
                patch('dev._fetch_pr_policy_evaluations', return_value=[{'context': {'buildId': 9}}]):
            self.assertEqual(dev.cmd_pr_desc(self._make_args(description=['Fix it \u2014 now.'])), 1)
            run.assert_not_called()
            self.assertIn('an em or en dash', err.getvalue())
            self.assertEqual(dev.cmd_pr_desc(self._make_args(check=True)), 1)
            self.assertIn("test run 9 is one of the PR's own policy runs", err.getvalue())
            with patch('sys.stdout', new_callable=StringIO):
                self.assertEqual(dev.cmd_pr_desc(self._make_args(description=['Fix it.'], check=True)), 0)
        self.remember.assert_not_called()


class TestRememberDescription(unittest.TestCase):
    def test_what_the_tooling_wrote_is_recorded_as_ado_stored_it(self):
        import pr_descriptions  # pylint: disable=import-outside-toplevel
        record = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'record.json'
        with patch.object(pr_descriptions, 'RECORD', record), \
                patch('dev._fetch_pr', return_value={'description': 'Fix it.\r\n'}):
            dev._remember_description('contoso', 'Platform', 'repo', 42, 'Fix it.')
        self.assertEqual(pr_descriptions.written('contoso', 42, record), {pr_descriptions.fingerprint('Fix it.')})

    @patch('dev._resolve_pr_context', return_value=('contoso', 'Platform', 'repo', 'main', 42, 'az', None))
    def test_reviewed_records_the_named_live_text_and_refuses_one_that_changed_since(self, _ctx):
        import pr_descriptions  # pylint: disable=import-outside-toplevel
        record = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'record.json'
        pr_descriptions.remember('contoso', 42, 'Ours.', record, title='[A] Ours')
        live = {'pullRequestId': 42, 'description': 'His.', 'title': '[A] Ours'}
        his = pr_descriptions.fingerprint('His.')
        args = argparse.Namespace(description=None, repo=None, branch=None, id=42)
        with patch.object(pr_descriptions, 'RECORD', record), patch('dev._fetch_pr', return_value=live), \
                patch('sys.stdout', new_callable=StringIO), patch('sys.stderr', new_callable=StringIO) as err:
            for stale in (pr_descriptions.fingerprint('An older edit.')[:12], his[:7]):
                self.assertEqual(dev.cmd_pr_desc(argparse.Namespace(**vars(args), reviewed=[stale])), 1)
            self.assertIn('changed after the review', err.getvalue())
            self.assertEqual(pr_descriptions.written('contoso', 42, record), {pr_descriptions.fingerprint('Ours.')})
            self.assertEqual(dev.cmd_pr_desc(argparse.Namespace(**vars(args), reviewed=[his[:12].upper()])), 0)
        self.assertEqual(pr_descriptions.written('contoso', 42, record), {his})
        self.assertEqual(pr_descriptions.titles('contoso', 42, record), {pr_descriptions.fingerprint('[A] Ours')})


class TestTeammateNameGuard(unittest.TestCase):
    """Public text never names a member of the private `ai.team` roster."""

    def setUp(self):
        self.enterContext(patch('dev.load_config', return_value={'ai': {
            'team': {'Avery': {}, 'blake': {}, 'harbor': {}}, 'publicNameExempt': ['Harbor']}}))
        self.stderr = self.enterContext(patch('sys.stderr', new_callable=StringIO))
        self.run = self.enterContext(patch('subprocess.run', return_value=Mock(returncode=0)))

    def test_roster_names_are_casefolded_whole_words_minus_exemptions(self):
        self.assertEqual(dev._teammate_names(), ['avery', 'blake'])
        self.assertEqual(dev._named_teammates('Thanks AVERY; blakely and harbor', ['avery', 'blake']), ['avery'])
        self.assertEqual(dev._named_teammates(r"session = blake_id; log('\tavery\twake')", ['avery', 'blake']),
                         ['avery', 'blake'])

    @patch('dev._resolve_pr_context', return_value=('contoso', 'Platform', 'repo', 'main', 42, 'az', None))
    def test_description_naming_a_teammate_is_not_sent(self, _ctx):
        self.assertEqual(dev.cmd_pr_desc(argparse.Namespace(
            description=['Reviewed by Blake'], repo=None, branch=None, id=None)), 1)
        self.run.assert_not_called()
        self.assertIn('blake', self.stderr.getvalue())

    def test_pr_create_checks_the_commit_subject_it_would_use_as_the_title(self):
        git = Mock(return_value=(0, 'Fix the cache for Avery'))
        with patch('dev._resolve_pr_context', return_value=(
                'contoso', 'Platform', 'repo', 'feature', None, 'az', git)):
            self.assertEqual(dev.cmd_pr_create(argparse.Namespace(
                title=None, description_file=None, repo=None, branch=None, id=None, draft=True)), 1)
        self.run.assert_not_called()

    def test_pr_create_checks_the_source_branch_shown_on_the_pr(self):
        git = Mock(return_value=(0, 'Fix the cache'))
        with patch('dev._resolve_pr_context', return_value=(
                'contoso', 'Platform', 'repo', 'user/dev/blake-fix', None, 'az', git)):
            self.assertEqual(dev.cmd_pr_create(argparse.Namespace(
                title=None, description_file=None, repo=None, branch=None, id=None, draft=True)), 1)
        self.run.assert_not_called()

    def test_comment_naming_a_teammate_is_not_posted(self):
        with patch('dev._ado_post_json') as post:
            self.assertEqual(dev._post_pr_comment(
                'contoso', 'Platform', 'repo', 42, argparse.Namespace(), 'Over to avery'), 1)
        post.assert_not_called()


class TestPublicNameScan(unittest.TestCase):
    """`dev test` fails when tracked files, the branch or unpublished commit messages name a teammate."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def git(*command):
            subprocess.run(['git', '-C', str(self.root), *command], check=True, capture_output=True)

        git('init', '-q', '-b', 'main')
        git('config', 'user.email', 'dev@example.com')
        git('config', 'user.name', 'Dev')
        (self.root / 'clean.md').write_text('Nothing to see\n')
        git('add', '.')
        git('commit', '-q', '-m', 'Initial')
        git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        git('checkout', '-q', '-b', 'avery-fix')
        (self.root / 'notes.md').write_text('one\nask Blake\n')
        (self.root / 'untracked.md').write_text('avery\n')
        git('add', 'notes.md')
        git('commit', '-q', '-m', 'Thanks Avery')

    def test_reports_tracked_lines_branch_and_unpublished_messages_only(self):
        self.assertEqual(dev._public_name_findings(self.root, ['avery', 'blake']), [
            'notes.md:2: blake', 'branch: avery', 'unpublished commit messages: avery'])

    def test_check_fails_on_findings_and_skips_without_a_roster(self):
        with patch('dev.load_config', return_value={'ai': {'team': {'blake': {}}}}), \
             patch('sys.stdout', new_callable=StringIO), patch('sys.stderr', new_callable=StringIO):
            self.assertEqual(dev._check_public_names(self.root), 1)
        with patch('dev.load_config', return_value={}):
            self.assertEqual(dev._check_public_names(self.root), 0)


class TestCmdMd(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.tmp / 'a.md').write_text('# A\n')
        (self.tmp / 'b.md').write_text('# B\n')
        self.config = self.tmp / '.markdownlint.json'
        self.config.write_text('{}')
        self.load = self.enterContext(patch('dev.load_config', return_value={
            'markdown': {'lintConfig': str(self.config)}}))
        self.linter = self.enterContext(patch('dev._markdownlint_command', return_value=['markdownlint']))
        self.run = self.enterContext(patch('subprocess.run', return_value=Mock(returncode=1)))
        self.enterContext(patch('sys.stderr', new_callable=StringIO))

    def lint(self, *paths, config=None):
        return dev.cmd_md(argparse.Namespace(paths=list(paths), config=config))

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
            self.assertEqual(self._real_command(), ['npm', *dev.MARKDOWNLINT_OFFLINE])
        self.assertEqual(probes, [['markdownlint', '--version'], ['npm', *dev.MARKDOWNLINT_OFFLINE, '--version']])
        with patch('shutil.which', return_value=None):
            self.assertIsNone(self._real_command())

    def test_wsl_ignores_windows_tools_that_misread_linux_paths(self):
        with patch('dev.get_os_type', return_value='linux'), \
                patch('shutil.which', return_value='/mnt/c/nvm4w/nodejs/npm'):
            self.assertIsNone(dev._native_tool('npm'))
        with patch('dev.get_os_type', return_value='linux'), patch('shutil.which', return_value='/usr/bin/npm'):
            self.assertEqual(dev._native_tool('npm'), '/usr/bin/npm')

    _real_command = staticmethod(dev._markdownlint_command)

    def test_init_cache_failure_only_warns(self):
        with patch('dev._markdownlint_command', return_value=None), patch('shutil.which', return_value='npm'), \
                patch('subprocess.run', side_effect=subprocess.CalledProcessError(1, 'npm')) as fetch, \
                patch('dev.emit_warn') as warn:
            self.assertIsNone(dev._init_markdownlint())
        self.assertIn('--yes', fetch.call_args.args[0])
        self.assertNotIn('--offline', fetch.call_args.args[0])
        warn.assert_called_once()


class TestParseBoolArg(unittest.TestCase):

    def test_true_values(self):
        for v in ('true', 'True', 'TRUE', 't', 'yes', 'y', '1'):
            self.assertTrue(dev._parse_bool_arg(v), f"expected True for {v!r}")

    def test_false_values(self):
        for v in ('false', 'False', 'FALSE', 'f', 'no', 'n', '0'):
            self.assertFalse(dev._parse_bool_arg(v), f"expected False for {v!r}")

    def test_none_is_true(self):
        self.assertTrue(dev._parse_bool_arg(None))

    def test_passthrough_bool(self):
        self.assertTrue(dev._parse_bool_arg(True))
        self.assertFalse(dev._parse_bool_arg(False))

    def test_invalid_raises(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            dev._parse_bool_arg('maybe')


class TestCmdPrCreate(unittest.TestCase):

    def _make_args(self, **kwargs):
        defaults = dict(title=None, description_file=None, repo=None,
                        branch=None, id=None, draft=True)
        defaults.update(kwargs)
        return argparse.Namespace(**defaults)

    def _ctx(self):
        return ('contoso', 'Platform', 'repo', 'feature-branch', None,
                'az', lambda *a: (0, 'main'))

    @patch('subprocess.run')
    @patch('dev._resolve_pr_context')
    def test_default_is_draft_true(self, mock_ctx, mock_run):
        mock_ctx.return_value = self._ctx()
        mock_run.return_value = type('R', (), {'returncode': 0})()
        rc = dev.cmd_pr_create(self._make_args(title='T'))
        self.assertEqual(rc, 0)
        cmd = mock_run.call_args[0][0]
        self.assertIn('--draft', cmd)
        idx = cmd.index('--draft')
        self.assertEqual(cmd[idx + 1], 'true')

    @patch('subprocess.run')
    @patch('dev._resolve_pr_context')
    def test_draft_false_is_active(self, mock_ctx, mock_run):
        mock_ctx.return_value = self._ctx()
        mock_run.return_value = type('R', (), {'returncode': 0})()
        rc = dev.cmd_pr_create(self._make_args(title='T', draft=False))
        self.assertEqual(rc, 0)
        cmd = mock_run.call_args[0][0]
        self.assertIn('--draft', cmd)
        idx = cmd.index('--draft')
        self.assertEqual(cmd[idx + 1], 'false')

    @patch('subprocess.run')
    @patch('dev._resolve_pr_context')
    def test_existing_pr_short_circuits(self, mock_ctx, mock_run):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feature-branch', 99,
                                 'az', lambda *a: (0, 'main'))
        rc = dev.cmd_pr_create(self._make_args(title='T'))
        self.assertEqual(rc, 0)
        mock_run.assert_not_called()


class TestNativePrCreate(unittest.TestCase):

    def setUp(self):
        self.remember = self.enterContext(patch('dev._remember_description'))
        self.args = argparse.Namespace(title='Next layer', description_file=None, repo=None,
                                       branch=None, id=None, draft=True, base_pr=42)
        self.git = Mock(return_value=(0, 'Commit title'))
        self.context = self.enterContext(patch('dev._resolve_pr_context', return_value=(
            'contoso', 'Platform', 'repo', 'feature/child', None, 'az', self.git)))
        self.fetch = self.enterContext(patch('dev._fetch_pr'))
        self.post = self.enterContext(patch('dev._ado_post_json', return_value={'pullRequestId': 99}))
        self.patch = self.enterContext(patch('dev._ado_patch_json'))
        self.parent = {'pullRequestId': 42, 'status': 'active', 'targetRefName': 'refs/heads/release'}
        self.child = {
            'pullRequestId': 99, 'basePullRequestId': 42, 'sourceRefName': 'refs/heads/feature/child',
            'targetRefName': 'refs/heads/release', 'isDraft': True,
        }
        self.fetch.side_effect = [self.parent, self.child]

    def test_creates_native_draft_against_the_base_ultimate_target(self):
        self.args.description_file = '-'
        with patch('sys.stdin', StringIO('Layer details')), patch('sys.stdout', new_callable=StringIO) as out:
            self.assertEqual(dev.cmd_pr_create(self.args), 0)
        url, body = self.post.call_args.args
        self.assertIn('supportsIterations=true&api-version=7.2-preview.2', url)
        self.assertEqual(body, {
            'sourceRefName': 'refs/heads/feature/child', 'targetRefName': 'refs/heads/release',
            'basePullRequestId': 42, 'title': 'Next layer', 'description': 'Layer details', 'isDraft': True,
        })
        self.assertEqual(self.fetch.call_args.args[-1], 99)
        self.assertIn('/_git/repo/pullrequest/99', out.getvalue())
        self.patch.assert_not_called()

    def test_description_pr_links_are_created_as_mentions(self):
        self.args.description_file = '-'
        text = 'After https://dev.azure.com/contoso/Platform/_git/repo/pullrequest/42'
        with patch('sys.stdin', StringIO(text)), patch('sys.stdout', new_callable=StringIO):
            self.assertEqual(dev.cmd_pr_create(self.args), 0)
        self.assertEqual(self.post.call_args.args[1]['description'], 'After !42')

    def test_native_creation_respects_explicit_active_and_default_title(self):
        self.args.draft = False
        self.args.title = None
        self.parent['status'] = 'completed'
        self.child['isDraft'] = False
        self.assertEqual(dev.cmd_pr_create(self.args), 0)
        self.assertIs(self.post.call_args.args[1]['isDraft'], False)
        self.assertEqual(self.post.call_args.args[1]['title'], 'Commit title')
        self.git.assert_called_once_with('log', '-1', '--format=%s')

    def test_existing_matching_native_pr_is_idempotent(self):
        self.context.return_value = ('contoso', 'Platform', 'repo', 'feature/child', 99, 'az', None)
        self.assertEqual(dev.cmd_pr_create(self.args), 0)
        self.post.assert_not_called()
        self.patch.assert_not_called()

    def test_existing_ordinary_or_different_native_pr_is_not_relinked(self):
        self.context.return_value = ('contoso', 'Platform', 'repo', 'feature/child', 99, 'az', None)
        for label, base_id, target in (
                ('ordinary-pr', None, 'refs/heads/release'),
                ('different-base', 41, 'refs/heads/release'),
                ('different-target', 42, 'refs/heads/other')):
            with self.subTest(case=label):
                self.fetch.side_effect = [
                    self.parent, {'basePullRequestId': base_id, 'targetRefName': target},
                ]
                self.assertEqual(dev.cmd_pr_create(self.args), 1)
        self.post.assert_not_called()
        self.patch.assert_not_called()

    def test_unavailable_or_abandoned_parent_never_creates(self):
        for label, parent in (('unavailable', None), ('malformed', []),
                              ('abandoned', {**self.parent, 'status': 'abandoned'})):
            with self.subTest(case=label):
                self.fetch.side_effect = [parent]
                self.assertEqual(dev.cmd_pr_create(self.args), 1)
        self.post.assert_not_called()

    def test_invalid_base_id_never_reads_or_creates(self):
        for base_id in (0, -1):
            with self.subTest(base_id=base_id):
                self.args.base_pr = base_id
                self.assertEqual(dev.cmd_pr_create(self.args), 1)
        self.fetch.assert_not_called()
        self.post.assert_not_called()

    def test_failed_creation_is_not_reported_as_success(self):
        self.post.return_value = None
        self.assertEqual(dev.cmd_pr_create(self.args), 1)
        self.assertEqual(self.fetch.call_count, 1)
        self.assertEqual(self.post.call_count, 1)

    def test_failed_persisted_verification_reports_created_pr_without_replacing_it(self):
        for label, verified in (('unavailable', None), ('missing-base', {**self.child, 'basePullRequestId': None})):
            with self.subTest(case=label), patch('sys.stderr', new_callable=StringIO) as error:
                self.fetch.side_effect = [self.parent, verified]
                self.assertEqual(dev.cmd_pr_create(self.args), 1)
                self.assertIn('/pullrequest/99', error.getvalue())
        self.patch.assert_not_called()


class TestCmdPrStack(unittest.TestCase):

    def setUp(self):
        self.args = argparse.Namespace(id=99, repo=None, branch=None, json=False)
        self.context = self.enterContext(patch('dev._resolve_pr_context', return_value=(
            'contoso', 'Platform', 'repo', 'feature/child', 99, 'az', None)))
        self.stack = {
            'stackId': 7,
            'entries': [
                {'pullRequestId': 42, 'title': 'Parent', 'status': 'completed'},
                {'pullRequestId': 99, 'basePullRequestId': 42, 'title': 'Child',
                 'status': 'active', 'isDraft': True},
            ],
        }
        self.get = self.enterContext(patch('dev._ado_get_json', return_value=self.stack))
        self.post = self.enterContext(patch('dev._ado_post_json'))
        self.patch = self.enterContext(patch('dev._ado_patch_json'))

    def test_lists_native_members_in_server_order_with_full_urls(self):
        with patch('sys.stdout', new_callable=StringIO) as out:
            self.assertEqual(dev.cmd_pr_stack(self.args), 0)
        text = out.getvalue()
        self.assertIn('ADO PR stack 7', text)
        self.assertLess(text.index('Parent'), text.index('Child'))
        self.assertIn('Child (draft)', text)
        self.assertIn('https://dev.azure.com/contoso/Platform/_git/repo/pullrequest/99', text)
        self.assertTrue(self.get.call_args.args[0].endswith('/99/stack?api-version=7.2-preview.1'))
        self.post.assert_not_called()
        self.patch.assert_not_called()

    def test_json_preserves_native_stack_metadata(self):
        self.args.json = True
        with patch('sys.stdout', new_callable=StringIO) as out:
            self.assertEqual(dev.cmd_pr_stack(self.args), 0)
        self.assertEqual(json.loads(out.getvalue()), self.stack)

    def test_standalone_pr_is_explicit(self):
        self.get.return_value = {'entries': []}
        with patch('sys.stdout', new_callable=StringIO) as out:
            self.assertEqual(dev.cmd_pr_stack(self.args), 0)
        self.assertIn('not in a native ADO stack', out.getvalue())

    def test_failed_or_malformed_reads_are_not_standalone_success(self):
        for label, data in (
                ('unavailable', None), ('wrong-entries', {'entries': 'bad'}),
                ('missing-id', {'entries': [{}]}),
                ('missing-stack-id', {'entries': [{'pullRequestId': 99}]})):
            with self.subTest(case=label):
                self.get.return_value = data
                self.assertEqual(dev.cmd_pr_stack(self.args), 1)

    def test_missing_pr_selection_never_calls_api(self):
        self.context.return_value = ('contoso', 'Platform', 'repo', 'feature/child', None, 'az', None)
        self.assertEqual(dev.cmd_pr_stack(self.args), 1)
        self.get.assert_not_called()


class TestSyncStateHelpers(unittest.TestCase):

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix='dev_sync_state_'))
        self.patcher = patch.object(dev, 'SYNC_STATE_DIR', self.tmpdir)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_state_paths_safe_for_slashes(self):
        state_path, log_path = dev._sync_state_paths('team/src')
        self.assertEqual(state_path.name, 'team__src.json')
        self.assertEqual(log_path.name, 'team__src.log')

    def test_save_load_clear_roundtrip(self):
        dev._save_sync_state('team/src', {'pid': 1234, 'status': 'running'})
        loaded = dev._load_sync_state('team/src')
        self.assertEqual(loaded['pid'], 1234)
        self.assertEqual(loaded['status'], 'running')
        dev._clear_sync_state('team/src')
        self.assertIsNone(dev._load_sync_state('team/src'))

    def test_load_returns_none_when_missing(self):
        self.assertIsNone(dev._load_sync_state('nope'))

    def test_format_duration(self):
        self.assertEqual(dev._format_duration(5), '5s')
        self.assertEqual(dev._format_duration(125), '2m 5s')
        self.assertEqual(dev._format_duration(3725), '1h 2m')


class TestReportBackgroundSyncStatus(unittest.TestCase):

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix='dev_sync_state_'))
        self.patcher = patch.object(dev, 'SYNC_STATE_DIR', self.tmpdir)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_no_state_returns_false(self):
        self.assertFalse(dev._report_background_sync_status('team/src'))

    @patch('dev._is_pid_alive', return_value=True)
    def test_running_alive_returns_true(self, _mock_alive):
        dev._save_sync_state('team/src', {
            'pid': 1234, 'status': 'running', 'label': 'switching',
            'started_at': datetime.now(timezone.utc).isoformat(),
            'log_path': 'some/path.log',
        })
        self.assertTrue(dev._report_background_sync_status('team/src'))
        self.assertIsNotNone(dev._load_sync_state('team/src'))  # not cleared

    @patch('dev._is_pid_alive', return_value=False)
    def test_running_dead_clears_state(self, _mock_alive):
        dev._save_sync_state('team/src', {
            'pid': 1234, 'status': 'running', 'label': 'switching',
            'started_at': datetime.now(timezone.utc).isoformat(),
            'log_path': 'some/path.log',
        })
        self.assertFalse(dev._report_background_sync_status('team/src'))
        self.assertIsNone(dev._load_sync_state('team/src'))

    def test_succeeded_clears_state(self):
        dev._save_sync_state('team/src', {
            'pid': 1234, 'status': 'succeeded', 'label': 'switching',
            'log_path': 'some/path.log',
        })
        self.assertFalse(dev._report_background_sync_status('team/src'))
        self.assertIsNone(dev._load_sync_state('team/src'))

    def test_failed_clears_state(self):
        dev._save_sync_state('team/src', {
            'pid': 1234, 'status': 'failed', 'exit_code': 1,
            'label': 'switching', 'log_path': 'some/path.log',
        })
        self.assertFalse(dev._report_background_sync_status('team/src'))
        self.assertIsNone(dev._load_sync_state('team/src'))


class TestCmdBgSync(unittest.TestCase):

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix='dev_bg_sync_'))

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _payload(self, ops):
        return argparse.Namespace(payload=json.dumps({
            'name': 'test-repo',
            'ops': ops,
            'state_path': str(self.tmpdir / 'state.json'),
            'log_path': str(self.tmpdir / 'op.log'),
        }))

    @patch('subprocess.run')
    def test_success_writes_succeeded_state(self, mock_run):
        mock_run.return_value = type('R', (), {'returncode': 0})()
        rc = dev.cmd_bg_sync(self._payload([
            {'argv': ['git', 'fetch', 'origin'], 'cwd': str(self.tmpdir)},
        ]))
        self.assertEqual(rc, 0)
        state = json.loads((self.tmpdir / 'state.json').read_text())
        self.assertEqual(state['status'], 'succeeded')
        self.assertEqual(state['exit_code'], 0)
        self.assertIn('finished_at', state)

    @patch('subprocess.run')
    def test_failure_stops_and_writes_failed_state(self, mock_run):
        mock_run.side_effect = [
            type('R', (), {'returncode': 0})(),
            type('R', (), {'returncode': 1})(),
        ]
        rc = dev.cmd_bg_sync(self._payload([
            {'argv': ['git', 'fetch', 'origin'], 'cwd': str(self.tmpdir)},
            {'argv': ['git', 'checkout', '-f', 'main'], 'cwd': str(self.tmpdir)},
            {'argv': ['git', 'reset', '--hard', 'origin/main'], 'cwd': str(self.tmpdir)},
        ]))
        self.assertEqual(rc, 0)
        state = json.loads((self.tmpdir / 'state.json').read_text())
        self.assertEqual(state['status'], 'failed')
        self.assertEqual(state['exit_code'], 1)
        self.assertEqual(mock_run.call_count, 2)

    @patch('subprocess.run')
    def test_mixed_ops_uses_per_op_cwd(self, mock_run):
        mock_run.return_value = type('R', (), {'returncode': 0})()
        gclient_cwd = str(self.tmpdir / 'parent')
        rc = dev.cmd_bg_sync(self._payload([
            {'argv': ['git', 'fetch', 'origin'], 'cwd': str(self.tmpdir)},
            {'argv': ['gclient', 'sync', '-Df'], 'cwd': gclient_cwd},
        ]))
        self.assertEqual(rc, 0)
        # Verify second call used gclient cwd
        second_call = mock_run.call_args_list[1]
        self.assertEqual(second_call.kwargs.get('cwd'), gclient_cwd)
        self.assertEqual(second_call.args[0][0], 'gclient')


class TestCheckStaleBranchSlowSync(unittest.TestCase):
    """Op composition; the unblock helpers are covered by their own tests."""

    def setUp(self):
        for target, value in (('dev._clear_pinned_index_bits', []),
                              ('dev._stash_before_switch', None)):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @patch('dev._spawn_background_sync', return_value=99999)
    @patch('dev._sync_state_paths', return_value=(Path('s.json'), Path('s.log')))
    @patch('dev.get_default_branch', return_value='main')
    @patch('dev.get_branch_age_days', return_value=30)
    @patch('dev.get_current_branch', return_value='user/x/old')
    @patch('builtins.input', return_value='y')
    def test_slow_sync_spawns_bg_and_returns(self, _i, _c, _a, _d, _sp, mock_spawn):
        with patch('subprocess.run') as mock_run:
            dev.check_stale_branch(Path('/tmp/repo'), 'team/src', slow_sync=True)
            mock_run.assert_not_called()
            mock_spawn.assert_called_once()
            ops = mock_spawn.call_args[0][1]
            self.assertEqual(len(ops), 3)
            # No sync hook when none configured
            self.assertTrue(all(op['argv'][0] == 'git' for op in ops))

    @patch('dev._spawn_background_sync', return_value=99999)
    @patch('dev._sync_state_paths', return_value=(Path('s.json'), Path('s.log')))
    @patch('dev.get_default_branch', return_value='main')
    @patch('dev.get_branch_age_days', return_value=30)
    @patch('dev.get_current_branch', return_value='user/x/old')
    @patch('builtins.input', return_value='y')
    def test_slow_sync_with_sync_command_appends_op(self, _i, _c, _a, _d, _sp, mock_spawn):
        dev.check_stale_branch(Path('/tmp/repo'), 'team/src',
                               slow_sync=True, sync_command='gclient sync -Df')
        ops = mock_spawn.call_args[0][1]
        self.assertEqual(len(ops), 4)
        self.assertEqual(ops[-1]['argv'], ['gclient', 'sync', '-Df'])
        # cwd should be parent of repo
        self.assertEqual(ops[-1]['cwd'], str(Path('/tmp/repo').parent))

    @patch('dev.get_default_branch', return_value='main')
    @patch('dev.get_branch_age_days', return_value=30)
    @patch('dev.get_current_branch', return_value='user/x/old')
    @patch('builtins.input', return_value='y')
    @patch('subprocess.run')
    def test_no_slow_sync_runs_synchronously(self, mock_run, _i, _c, _a, _d):
        mock_run.return_value = type('R', (), {'returncode': 0})()
        dev.check_stale_branch(Path('/tmp/repo'), 'team/src', slow_sync=False)
        self.assertEqual(mock_run.call_count, 3)

    @patch('dev.get_default_branch', return_value='main')
    @patch('dev.get_branch_age_days', return_value=30)
    @patch('dev.get_current_branch', return_value='user/x/old')
    @patch('builtins.input', return_value='y')
    @patch('subprocess.run')
    def test_no_slow_sync_with_sync_command_runs_four(self, mock_run, _i, _c, _a, _d):
        mock_run.return_value = type('R', (), {'returncode': 0})()
        dev.check_stale_branch(Path('/tmp/repo'), 'team/src',
                               slow_sync=False, sync_command='gclient sync -Df')
        self.assertEqual(mock_run.call_count, 4)
        # Last call should be the sync hook
        self.assertEqual(mock_run.call_args_list[-1].args[0][0], 'gclient')


class TestConfirm(unittest.TestCase):
    """Test confirm(): prompt answers and --force auto-yes."""

    @patch('builtins.input', return_value='')
    def test_empty_takes_default(self, _i):
        self.assertTrue(dev.confirm('q? ', default_yes=True))
        self.assertFalse(dev.confirm('q? ', default_yes=False))

    @patch('builtins.input', return_value='N')
    def test_explicit_no(self, _i):
        self.assertFalse(dev.confirm('q? ', default_yes=True))

    @patch('builtins.input', return_value='Y')
    def test_explicit_yes(self, _i):
        self.assertTrue(dev.confirm('q? ', default_yes=False))

    @patch('builtins.input', side_effect=EOFError)
    def test_eof_is_no(self, _i):
        self.assertFalse(dev.confirm('q? ', default_yes=True))

    @patch('builtins.input', side_effect=AssertionError('should not prompt'))
    def test_assume_yes_skips_prompt(self, _i):
        self.assertTrue(dev.confirm('q? ', default_yes=False, assume_yes=True))


class TestCheckStaleBranchForce(unittest.TestCase):
    """Test check_stale_branch honors assume_yes (dev repo sync -f)."""

    def setUp(self):
        for target, value in (('dev._clear_pinned_index_bits', []),
                              ('dev._stash_before_switch', None)):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @patch('dev.get_default_branch', return_value='main')
    @patch('dev.get_branch_age_days', return_value=30)
    @patch('dev.get_current_branch', return_value='user/x/old')
    @patch('builtins.input', side_effect=AssertionError('should not prompt'))
    @patch('subprocess.run')
    def test_assume_yes_switches_without_prompt(self, mock_run, _i, _c, _a, _d):
        mock_run.return_value = type('R', (), {'returncode': 0})()
        dev.check_stale_branch(Path('/tmp/repo'), 'team/src', assume_yes=True)
        self.assertEqual(mock_run.call_count, 3)

    @patch('dev.get_default_branch', return_value='main')
    @patch('dev.get_branch_age_days', return_value=30)
    @patch('dev.get_current_branch', return_value='user/x/old')
    @patch('builtins.input', side_effect=EOFError)
    @patch('subprocess.run')
    def test_without_force_eof_does_not_switch(self, mock_run, _i, _c, _a, _d):
        dev.check_stale_branch(Path('/tmp/repo'), 'team/src')
        mock_run.assert_not_called()

    @patch('dev.emit_ok')
    @patch('dev.emit_error')
    @patch('dev.get_default_branch', return_value='main')
    @patch('dev.get_branch_age_days', return_value=30)
    @patch('dev.get_current_branch', return_value='user/x/old')
    @patch('subprocess.run')
    def test_failed_op_reports_error_and_stops(self, mock_run, _c, _a, _d, mock_err, mock_ok):
        mock_run.return_value = type('R', (), {'returncode': 1})()
        dev.check_stale_branch(Path('/tmp/repo'), 'team/src', assume_yes=True)
        self.assertEqual(mock_run.call_count, 1)
        mock_ok.assert_not_called()
        mock_err.assert_called_once()
        self.assertIn('user/x/old', mock_err.call_args[0][0])

    @patch('dev._stash_before_switch', return_value='dev-sync user/x/old 2026-01-01 00:00:00')
    @patch('dev._clear_pinned_index_bits', return_value=['pinned/skip.ts'])
    @patch('dev.get_default_branch', return_value='main')
    @patch('dev.get_branch_age_days', return_value=30)
    @patch('dev.get_current_branch', return_value='user/x/old')
    @patch('subprocess.run')
    def test_unblocks_before_switching(self, mock_run, _c, _a, _d, mock_clear, mock_stash):
        mock_run.return_value = type('R', (), {'returncode': 0})()
        dev.check_stale_branch(Path('/tmp/repo'), 'pump.ui', assume_yes=True)
        mock_clear.assert_called_once()
        mock_stash.assert_called_once()
        # Unpin + stash happen before the checkout, never after it.
        self.assertEqual(mock_run.call_count, 3)
        self.assertIn('checkout', mock_run.call_args_list[1].args[0])


class TestClearPinnedIndexBits(unittest.TestCase):
    """skip-worktree / assume-unchanged bits are what block a branch switch."""

    def test_parses_skip_worktree_and_assume_unchanged(self):
        listing = ('H normal.txt\n'
                   'S pinned/skip.ts\n'
                   'h assumed.props\n'
                   'H other.txt\n')
        with patch('dev.run_git', return_value=(True, listing)), \
             patch('subprocess.run') as mock_run:
            mock_run.return_value = type('R', (), {'returncode': 0})()
            cleared = dev._clear_pinned_index_bits(Path('/tmp/repo'))
        self.assertEqual(sorted(cleared), ['assumed.props', 'pinned/skip.ts'])
        # Each bit needs its own invocation; git honors only the last flag when both
        # are passed together, silently leaving the other bit set.
        self.assertEqual(mock_run.call_count, 2)
        first, second = (call.args[0] for call in mock_run.call_args_list)
        self.assertEqual(first[-3:], ['--no-skip-worktree', '--', 'pinned/skip.ts'])
        self.assertEqual(second[-3:], ['--no-assume-unchanged', '--', 'assumed.props'])

    def test_only_skip_worktree_runs_one_command(self):
        with patch('dev.run_git', return_value=(True, 'H a.txt\nS b.ts\n')), \
             patch('subprocess.run') as mock_run:
            mock_run.return_value = type('R', (), {'returncode': 0})()
            cleared = dev._clear_pinned_index_bits(Path('/tmp/repo'))
        self.assertEqual(cleared, ['b.ts'])
        self.assertEqual(mock_run.call_count, 1)
        self.assertIn('--no-skip-worktree', mock_run.call_args[0][0])

    def test_no_pinned_files_runs_nothing(self):
        with patch('dev.run_git', return_value=(True, 'H a.txt\nH b.txt\n')), \
             patch('subprocess.run') as mock_run:
            self.assertEqual(dev._clear_pinned_index_bits(Path('/tmp/repo')), [])
            mock_run.assert_not_called()

    def test_failed_update_index_reports_nothing_cleared(self):
        with patch('dev.run_git', return_value=(True, 'S a.txt\n')), \
             patch('subprocess.run') as mock_run:
            mock_run.return_value = type('R', (), {'returncode': 1})()
            self.assertEqual(dev._clear_pinned_index_bits(Path('/tmp/repo')), [])


class TestStashBeforeSwitch(unittest.TestCase):
    """A forced checkout must park uncommitted work first."""

    def test_clean_tree_stashes_nothing(self):
        with patch('dev.run_git', return_value=(True, '')), \
             patch('subprocess.run') as mock_run:
            self.assertIsNone(dev._stash_before_switch(Path('/tmp/repo'), 'user/x/old'))
            mock_run.assert_not_called()

    def test_dirty_tree_is_stashed_with_label(self):
        with patch('dev.run_git', return_value=(True, ' M a.txt')), \
             patch('subprocess.run') as mock_run:
            mock_run.return_value = type('R', (), {'returncode': 0})()
            label = dev._stash_before_switch(Path('/tmp/repo'), 'user/x/old')
        self.assertIsNotNone(label)
        self.assertTrue(label.startswith('dev-sync user/x/old '))
        argv = mock_run.call_args[0][0]
        self.assertIn('stash', argv)
        self.assertIn('--include-untracked', argv)

    def test_failed_stash_returns_none(self):
        with patch('dev.run_git', return_value=(True, ' M a.txt')), \
             patch('subprocess.run') as mock_run:
            mock_run.return_value = type('R', (), {'returncode': 1})()
            self.assertIsNone(dev._stash_before_switch(Path('/tmp/repo'), 'user/x/old'))


class TestSyncRepoLatest(unittest.TestCase):
    """Test _sync_repo_latest: safe fetch + default-branch update."""

    def setUp(self):
        changes = patch('dev.get_dirty_paths', return_value=[])
        self.changes = changes.start()
        self.addCleanup(changes.stop)

    @staticmethod
    def _subproc(fetch=0, reset=0, ff=0):
        def se(cmd, *a, **k):
            argv = cmd
            if 'reset' in argv:
                rc = reset
            elif '--prune' in argv:
                rc = fetch
            else:  # refspec fetch (default:default)
                rc = ff
            return type('R', (), {'returncode': rc, 'stdout': '', 'stderr': ''})()
        return se

    @staticmethod
    def _rungit(origin_sha='aaa', local_sha='aaa', local_ok=True):
        def se(repo, *args):
            if args and args[0] == 'rev-parse':
                ref = args[1]
                if ref.startswith('origin/'):
                    return (True, origin_sha)
                return (local_ok, local_sha)
            return (True, '')
        return se

    @patch('dev.get_current_branch', return_value='main')
    @patch('dev.get_default_branch', return_value='main')
    def test_on_default_clean_behind_resets(self, _d, _c):
        with patch('subprocess.run', side_effect=self._subproc()), \
             patch('dev.run_git', side_effect=self._rungit(origin_sha='aaa', local_sha='bbb')):
            status, default = dev._sync_repo_latest(Path('/tmp/repo'))
        self.assertEqual((status, default), ('updated', 'main'))

    @patch('dev.get_current_branch', return_value='main')
    @patch('dev.get_default_branch', return_value='main')
    def test_on_default_up_to_date_is_current(self, _d, _c):
        with patch('subprocess.run', side_effect=self._subproc()), \
             patch('dev.run_git', side_effect=self._rungit(origin_sha='aaa', local_sha='aaa')):
            status, default = dev._sync_repo_latest(Path('/tmp/repo'))
        self.assertEqual((status, default), ('current', 'main'))

    @patch('dev.get_current_branch', return_value='main')
    @patch('dev.get_default_branch', return_value='main')
    def test_on_default_dirty_is_not_reset(self, _d, _c):
        self.changes.return_value = ['f.py']
        reset_called = {'n': 0}

        def se(cmd, *a, **k):
            if 'reset' in cmd:
                reset_called['n'] += 1
            return type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()

        with patch('subprocess.run', side_effect=se), \
             patch('dev.get_dirty_age_days', return_value=1), \
             patch('dev.run_git', side_effect=self._rungit(origin_sha='aaa', local_sha='bbb')):
            status, default = dev._sync_repo_latest(Path('/tmp/repo'))
        self.assertEqual((status, default), ('dirty', 'main'))
        self.assertEqual(reset_called['n'], 0)

    @patch('dev.get_current_branch', return_value='main')
    @patch('dev.get_default_branch', return_value='main')
    def test_on_default_stale_dirty_is_stashed_then_reset(self, _d, _c):
        self.changes.side_effect = [['f.py'], []]
        calls = []

        def se(cmd, *a, **k):
            calls.append(cmd)
            return type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()

        with patch('subprocess.run', side_effect=se), \
             patch('dev.get_dirty_age_days', return_value=dev.STALE_DAYS), \
             patch('dev.run_git', side_effect=self._rungit(origin_sha='aaa', local_sha='bbb')):
            status, default = dev._sync_repo_latest(Path('/tmp/repo'))
        self.assertEqual((status, default), ('reset', 'main'))
        stash = [c for c in calls if 'stash' in c]
        reset = [c for c in calls if 'reset' in c]
        self.assertEqual(len(stash), 1)
        self.assertIn('--include-untracked', stash[0])
        self.assertEqual(len(reset), 1)
        # The stash must happen before the reset, or the changes are gone.
        self.assertLess(calls.index(stash[0]), calls.index(reset[0]))

    @patch('dev.get_current_branch', return_value='main')
    @patch('dev.get_default_branch', return_value='main')
    def test_stale_dirty_at_origin_sha_is_stashed_without_reset(self, _d, _c):
        self.changes.side_effect = [['f.py'], []]
        calls = []

        def se(cmd, *a, **k):
            calls.append(cmd)
            return type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()

        with patch('subprocess.run', side_effect=se), \
             patch('dev.get_dirty_age_days', return_value=99), \
             patch('dev.run_git', side_effect=self._rungit(origin_sha='aaa', local_sha='aaa')):
            status, default = dev._sync_repo_latest(Path('/tmp/repo'))
        self.assertEqual((status, default), ('reset', 'main'))
        self.assertEqual(len([c for c in calls if 'stash' in c]), 1)
        self.assertEqual(len([c for c in calls if 'reset' in c]), 0)

    @patch('dev.get_current_branch', return_value='main')
    @patch('dev.get_default_branch', return_value='main')
    def test_stash_that_does_not_clean_tree_is_preserved(self, _d, _c):
        self.changes.side_effect = [['f.py'], ['still-dirty.py']]
        calls = []

        def se(cmd, *a, **k):
            calls.append(cmd)
            return type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()

        with patch('subprocess.run', side_effect=se), \
             patch('dev.get_dirty_age_days', return_value=99), \
             patch('dev.run_git', side_effect=self._rungit(origin_sha='aaa', local_sha='bbb')):
            status, default = dev._sync_repo_latest(Path('/tmp/repo'))

        self.assertEqual((status, default), ('stash-incomplete', 'main'))
        self.assertEqual(len([c for c in calls if 'stash' in c]), 1)
        self.assertEqual(len([c for c in calls if 'drop' in c]), 0)
        self.assertEqual(len([c for c in calls if 'reset' in c]), 0)

    @patch('dev.get_current_branch', return_value='main')
    @patch('dev.get_default_branch', return_value='main')
    def test_failed_inspection_never_resets_or_drops_stash(self, _d, _c):
        for changes in ([None], [['f.py'], None]):
            with self.subTest(changes=changes), \
                 patch('subprocess.run', side_effect=self._subproc()) as mock_run, \
                 patch('dev.get_dirty_age_days', return_value=99), \
                 patch('dev.run_git', side_effect=self._rungit()):
                self.changes.side_effect = changes
                self.assertEqual(dev._sync_repo_latest(Path('/tmp/repo')), ('failed', 'main'))
                self.assertFalse(any('reset' in c.args[0] or 'drop' in c.args[0]
                                     for c in mock_run.call_args_list))

    @patch('dev.get_current_branch', return_value='main')
    @patch('dev.get_default_branch', return_value='main')
    def test_failed_stash_does_not_reset(self, _d, _c):
        self.changes.return_value = ['f.py']
        calls = []

        def se(cmd, *a, **k):
            calls.append(cmd)
            rc = 1 if 'stash' in cmd else 0
            return type('R', (), {'returncode': rc, 'stdout': '', 'stderr': ''})()

        with patch('subprocess.run', side_effect=se), \
             patch('dev.get_dirty_age_days', return_value=99), \
             patch('dev.run_git', side_effect=self._rungit(origin_sha='aaa', local_sha='bbb')):
            status, default = dev._sync_repo_latest(Path('/tmp/repo'))
        self.assertEqual((status, default), ('stash-failed', 'main'))
        self.assertEqual(len([c for c in calls if 'reset' in c]), 0)

    @patch('dev.get_current_branch', return_value='main')
    @patch('dev.get_default_branch', return_value='main')
    def test_undatable_dirty_tree_is_not_reset(self, _d, _c):
        self.changes.return_value = ['gone.py']
        calls = []

        def se(cmd, *a, **k):
            calls.append(cmd)
            return type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()

        with patch('subprocess.run', side_effect=se), \
             patch('dev.get_dirty_age_days', return_value=None), \
             patch('dev.run_git', side_effect=self._rungit(origin_sha='aaa', local_sha='bbb')):
            status, default = dev._sync_repo_latest(Path('/tmp/repo'))
        self.assertEqual((status, default), ('dirty-unknown', 'main'))
        self.assertEqual(len([c for c in calls if 'reset' in c or 'stash' in c]), 0)

    @patch('dev.get_current_branch', return_value='user/x/feat')
    @patch('dev.get_default_branch', return_value='main')
    def test_on_feature_fastforwards_default(self, _d, _c):
        with patch('subprocess.run', side_effect=self._subproc(ff=0)), \
             patch('dev.run_git', side_effect=self._rungit(origin_sha='aaa', local_sha='bbb')):
            status, default = dev._sync_repo_latest(Path('/tmp/repo'))
        self.assertEqual((status, default), ('updated', 'main'))

    @patch('dev.get_current_branch', return_value='user/x/feat')
    @patch('dev.get_default_branch', return_value='main')
    def test_on_feature_nonff_is_diverged(self, _d, _c):
        with patch('subprocess.run', side_effect=self._subproc(ff=1)), \
             patch('dev.run_git', side_effect=self._rungit(origin_sha='aaa', local_sha='bbb')):
            status, default = dev._sync_repo_latest(Path('/tmp/repo'))
        self.assertEqual((status, default), ('diverged', 'main'))

    @patch('dev.get_default_branch', return_value='main')
    def test_fetch_failure_is_failed(self, _d):
        with patch('subprocess.run', side_effect=self._subproc(fetch=1)):
            status, default = dev._sync_repo_latest(Path('/tmp/repo'))
        self.assertEqual(status, 'failed')

    @patch('dev.get_current_branch', return_value='mirror/main')
    def test_configured_default_is_passed_through(self, _c):
        with patch('subprocess.run', side_effect=self._subproc()), \
             patch('dev.run_git', side_effect=self._rungit(origin_sha='aaa', local_sha='bbb')), \
             patch('dev.get_default_branch', return_value='mirror/main') as mock_default:
            status, default = dev._sync_repo_latest(Path('/tmp/repo'), 'mirror/main')
        self.assertEqual((status, default), ('updated', 'mirror/main'))
        self.assertEqual(mock_default.call_args[0][1], 'mirror/main')


class TestGetDirtyPaths(unittest.TestCase):
    def _inspect(self, status, raw_sha='abc'):
        result = subprocess.CompletedProcess([], 0, os.fsencode(status), b'')
        with patch('subprocess.run', return_value=result), \
             patch('dev.run_git', side_effect=lambda repo, *args:
                   (True, '' if args[0] == 'rev-parse' else raw_sha)):
            return dev.get_dirty_paths(Path('/tmp/repo'))

    def test_clean_and_byte_identical_files_are_excluded(self):
        self.assertEqual(self._inspect(''), [])
        self.assertEqual(self._inspect(
            '1 .M N... 100644 100644 100644 abc abc file.cs\0'), [])

    def test_real_changes_are_not_excluded(self):
        records = [
            '1 .M N... 100644 100644 100644 abc abc file.cs',
            '1 M. N... 100644 100644 100644 old abc file.cs',
            '1 MM N... 100644 100644 100644 old abc file.cs',
            '1 .M N... 100644 100644 100755 abc abc file.cs',
            '1 .M N... 120000 120000 120000 abc abc file.cs',
            '1 .M S.M. 160000 160000 160000 abc abc file.cs',
            '1 .D N... 100644 100644 000000 abc abc file.cs',
            'u UU N... 100644 100644 100644 100644 abc def ghi file.cs',
            '? file.cs',
        ]
        for record in records:
            with self.subTest(record=record):
                self.assertEqual(self._inspect(record + '\0', raw_sha='changed'), ['file.cs'])
        for record in records[1:]:
            with self.subTest(same_bytes=record):
                self.assertEqual(self._inspect(record + '\0'), ['file.cs'])

    def test_rename_consumes_source_and_preserves_unusual_paths(self):
        path = ' leading -> path"\n.cs '
        status = (f'2 R. N... 100644 100644 100644 abc abc R100 {path}\0old.cs\0'
                  '? untracked/file.cs\0')
        self.assertEqual(self._inspect(status), [path, 'untracked/file.cs'])

    def test_raw_hash_receives_exact_path(self):
        path = ' leading -> path"\n.cs '
        result = subprocess.CompletedProcess(
            [], 0, os.fsencode(f'1 .M N... 100644 100644 100644 abc abc {path}\0'), b'')
        with patch('subprocess.run', return_value=result), \
             patch('dev.run_git', side_effect=[(True, ''), (True, 'abc')]) as mock_git:
            self.assertEqual(dev.get_dirty_paths(Path('/tmp/repo')), [])
        mock_git.assert_any_call(
            Path('/tmp/repo'), 'hash-object', '--no-filters', '--', path)

    def test_inspection_errors_fail_closed(self):
        failures = [
            subprocess.CompletedProcess([], 1, b'', b'git failed'),
            subprocess.CompletedProcess([], 0, b'1 incomplete\0', b''),
            subprocess.CompletedProcess([], 0, b'unexpected\0', b''),
        ]
        for result in failures:
            with self.subTest(result=result), patch('subprocess.run', return_value=result), \
                 patch('dev.run_git', return_value=(True, '')), \
                 patch('sys.stderr', new_callable=StringIO) as output:
                self.assertIsNone(dev.get_dirty_paths(Path('/tmp/repo')))
                self.assertIn('[X]', output.getvalue())
        for error in (OSError('cannot run git'), subprocess.TimeoutExpired('git', 30)):
            with self.subTest(error=error), patch('subprocess.run', side_effect=error), \
                 patch('sys.stderr', new_callable=StringIO):
                self.assertIsNone(dev.get_dirty_paths(Path('/tmp/repo')))

    def test_hash_failure_is_not_treated_as_clean(self):
        result = subprocess.CompletedProcess(
            [], 0, b'1 .M N... 100644 100644 100644 abc abc file.cs\0', b'')
        with patch('subprocess.run', return_value=result), \
             patch('dev.run_git', side_effect=[(True, ''), (False, '')]), \
             patch('sys.stderr', new_callable=StringIO):
            self.assertIsNone(dev.get_dirty_paths(Path('/tmp/repo')))


class TestNormalizationSync(unittest.TestCase):
    """Exercise normalization artifacts against real, isolated Git repositories."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='dev-normalization-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.upstream = self.root / 'upstream'
        self.repo = self.root / 'repo'
        environment = patch.dict(os.environ, {
            'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
            'GIT_CONFIG_COUNT': '0',
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.upstream.mkdir()
        self._git(self.upstream, 'init', '--template=', '-b', 'main')
        self._git(self.upstream, 'config', 'user.email', 'test@example.invalid')
        self._git(self.upstream, 'config', 'user.name', 'Test')
        self._git(self.upstream, 'config', 'core.autocrlf', 'false')
        (self.upstream / '.gitattributes').write_bytes(b'* -text\n')
        (self.upstream / 'sample.cs').write_bytes(b'class Sample {}\r\n')
        (self.upstream / 'notes.txt').write_bytes(b'original\n')
        self._git(self.upstream, 'add', '.')
        self._git(self.upstream, 'commit', '-qm', 'Initial files')
        (self.upstream / '.gitattributes').write_bytes(b'* -text\n*.cs text eol=crlf\n')
        self._git(self.upstream, 'add', '.gitattributes')
        self._git(self.upstream, 'commit', '-qm', 'Require normalization')
        self._git(self.root, 'clone', '--quiet', '--no-hardlinks',
                  str(self.upstream), str(self.repo))
        self._git(self.repo, 'config', 'user.email', 'test@example.invalid')
        self._git(self.repo, 'config', 'user.name', 'Test')
        self.initial = self._git(self.repo, 'rev-parse', 'HEAD')
        self.assertIn(b'sample.cs', self._git(self.repo, 'status', '--porcelain'))
        (self.upstream / 'notes.txt').write_bytes(b'upstream\n')
        self._git(self.upstream, 'add', 'notes.txt')
        self._git(self.upstream, 'commit', '-qm', 'Upstream update')

    @staticmethod
    def _git(repo, *args):
        result = subprocess.run(
            ['git', '-C', str(repo), *args], capture_output=True, check=True, timeout=30)
        return result.stdout

    def test_phantom_changes_sync_without_stashing_or_rewriting_on_repeat(self):
        self.assertEqual(dev.get_dirty_paths(self.repo), [])
        self.assertEqual(dev._sync_repo_latest(self.repo), ('updated', 'main'))
        self.assertEqual(self._git(self.repo, 'rev-parse', 'HEAD'),
                         self._git(self.upstream, 'rev-parse', 'HEAD'))
        mtime = (self.repo / 'sample.cs').stat().st_mtime_ns
        self.assertEqual(dev._sync_repo_latest(self.repo), ('current', 'main'))
        self.assertEqual((self.repo / 'sample.cs').stat().st_mtime_ns, mtime)
        self.assertEqual(self._git(self.repo, 'stash', 'list'), b'')

    def test_renamed_remote_default_preserves_current_branch(self):
        self._git(self.upstream, 'branch', '-m', 'main', 'master')
        self.assertEqual(dev._sync_repo_latest(self.repo), ('updated', 'master'))
        self.assertEqual(self._git(self.repo, 'rev-parse', 'HEAD'), self.initial)
        self.assertEqual(self._git(self.repo, 'branch', '--show-current'), b'main\n')
        self.assertEqual(self._git(self.repo, 'rev-parse', 'master'),
                         self._git(self.upstream, 'rev-parse', 'HEAD'))
        self.assertEqual(dev._sync_repo_latest(self.repo), ('current', 'master'))

    def test_real_edits_including_line_endings_are_protected(self):
        for contents in (b'class Changed {}\r\n', b'class Sample {}\n', b'class Sample {} \r\n'):
            with self.subTest(contents=contents):
                (self.repo / 'sample.cs').write_bytes(contents)
                self.assertEqual(dev._sync_repo_latest(self.repo), ('dirty', 'main'))
                self.assertEqual((self.repo / 'sample.cs').read_bytes(), contents)
                self.assertEqual(self._git(self.repo, 'rev-parse', 'HEAD'), self.initial)
                self.assertEqual(self._git(self.repo, 'stash', 'list'), b'')

    def test_staged_and_untracked_work_is_protected(self):
        self._git(self.repo, 'config', 'status.showUntrackedFiles', 'no')
        self._git(self.repo, 'add', '--renormalize', 'sample.cs')
        (self.repo / 'new.txt').write_bytes(b'untracked\n')
        self.assertEqual(set(dev.get_dirty_paths(self.repo)), {'sample.cs', 'new.txt'})
        self.assertEqual(dev._sync_repo_latest(self.repo), ('dirty', 'main'))
        self.assertEqual(self._git(self.repo, 'rev-parse', 'HEAD'), self.initial)
        self.assertEqual((self.repo / 'new.txt').read_bytes(), b'untracked\n')
        self.assertIn(b'sample.cs', self._git(self.repo, 'diff', '--cached', '--name-only'))

    def test_stale_real_work_ignores_recent_phantom_timestamp_and_keeps_stash(self):
        old_time = time.time() - 40 * 86400
        for name in ('notes.txt', 'new.txt'):
            (self.repo / name).write_bytes(b'local work\n')
            os.utime(self.repo / name, (old_time, old_time))
        self.assertEqual(dev.get_dirty_age_days(self.repo), 40)
        self.assertEqual(dev._sync_repo_latest(self.repo), ('reset', 'main'))
        self.assertEqual((self.repo / 'notes.txt').read_bytes(), b'upstream\n')
        self.assertFalse((self.repo / 'new.txt').exists())
        self.assertEqual(self._git(self.repo, 'show', 'stash@{0}:notes.txt'), b'local work\n')
        self.assertEqual(self._git(self.repo, 'show', 'stash@{0}^3:new.txt'), b'local work\n')
        stash = self._git(self.repo, 'rev-parse', 'refs/stash')
        self.assertEqual(dev._sync_repo_latest(self.repo), ('current', 'main'))
        self.assertEqual(self._git(self.repo, 'rev-parse', 'refs/stash'), stash)

    def test_sync_from_subdirectory_uses_relative_paths_regardless_of_config(self):
        nested = self.repo / 'nested'
        nested.mkdir()
        self._git(self.repo, 'config', 'status.relativePaths', 'false')
        self.assertEqual(dev.get_dirty_paths(nested), [])
        (self.repo / 'notes.txt').write_bytes(b'local work\n')
        self.assertEqual(dev.get_dirty_paths(nested), ['../notes.txt'])
        self.assertEqual(dev._sync_repo_latest(nested), ('dirty', 'main'))
        self.assertEqual(self._git(self.repo, 'rev-parse', 'HEAD'), self.initial)
        self.assertEqual((self.repo / 'notes.txt').read_bytes(), b'local work\n')

    def test_repo_sync_command_reports_success_and_specific_skip_reasons(self):
        config = {'repos': [{'path': 'repo', 'remoteUrl': str(self.upstream)}]}
        with patch('dev._self_update'), patch('dev.sync_rcfiles_push'), \
             patch('dev.load_config', return_value=config), \
             patch('dev.get_base_path', return_value=str(self.root)), \
             patch('dev._report_background_sync_status', return_value=False), \
             patch('sys.argv', ['dev', 'repo', 'sync']), \
             patch('sys.stdout', new_callable=StringIO) as output:
            self.assertEqual(dev.main(), 0)
            self.assertIn('[OK] repo (synced to origin/main)', output.getvalue())
            self.assertIn('Synced: 1 | Skipped: 0 | Failed: 0', output.getvalue())
            for status, reason in (
                ('dirty', 'uncommitted changes newer than 14d'),
                ('dirty-unknown', 'uncommitted change age unknown'),
                ('stash-failed', 'could not stash local changes'),
                ('stash-incomplete', 'local changes remain after stashing; stash preserved'),
            ):
                with self.subTest(status=status), \
                     patch('dev._sync_repo_latest', return_value=(status, 'main')):
                    output.seek(0)
                    output.truncate(0)
                    self.assertEqual(dev.main(), 0)
                    self.assertIn(f'[WARN] repo ({reason}; default not reset)', output.getvalue())
                    self.assertIn('Synced: 0 | Skipped: 1 | Failed: 0', output.getvalue())
                    if status != 'dirty':
                        self.assertNotIn('newer than', output.getvalue())

    def test_repo_sync_command_returns_failure_for_failed_update(self):
        config = {'repos': [{'path': 'repo', 'remoteUrl': str(self.upstream)}]}
        with patch('dev.sync_rcfiles_push', return_value=True), \
             patch('dev.load_config', return_value=config), \
             patch('dev.get_base_path', return_value=str(self.root)), \
             patch('dev._report_background_sync_status', return_value=False), \
             patch('dev._sync_repo_latest', return_value=('failed', None)), \
             patch('dev.check_stale_branch'), \
             patch('sys.stdout', new_callable=StringIO) as output:
            self.assertEqual(dev.cmd_repo_sync(argparse.Namespace()), 1)
            self.assertIn('Synced: 0 | Skipped: 0 | Failed: 1', output.getvalue())

    def test_repo_sync_command_returns_failure_for_failed_clone(self):
        config = {'repos': [{'path': 'missing', 'remoteUrl': str(self.upstream)}]}
        with patch('dev.sync_rcfiles_push', return_value=True), \
             patch('dev.load_config', return_value=config), \
             patch('dev.get_base_path', return_value=str(self.root)), \
             patch('dev._report_background_sync_status', return_value=False), \
             patch('dev.confirm', return_value=True), \
             patch('dev.subprocess.run', return_value=subprocess.CompletedProcess([], 1)), \
             patch('sys.stdout', new_callable=StringIO) as output:
            self.assertEqual(dev.cmd_repo_sync(argparse.Namespace()), 1)
            self.assertIn('Synced: 0 | Skipped: 0 | Failed: 1', output.getvalue())


class TestGetDirtyAgeDays(unittest.TestCase):
    """Working-tree change age is measured from file mtimes, not commit dates."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _touch(self, rel, age_days):
        path = Path(self.tmp) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('x')
        when = time.time() - age_days * 86400
        os.utime(path, (when, when))
        return path

    def test_clean_tree_is_none(self):
        with patch('dev.get_dirty_paths', return_value=[]):
            self.assertIsNone(dev.get_dirty_age_days(Path(self.tmp)))

    def test_uses_newest_change(self):
        self._touch('old.py', 90)
        self._touch('new.py', 2)
        with patch('dev.get_dirty_paths', return_value=['old.py', 'new.py']):
            self.assertEqual(dev.get_dirty_age_days(Path(self.tmp)), 2)

    def test_supplied_paths_do_not_repeat_inspection(self):
        self._touch('old.py', 40)
        self._touch('other.py', 80)
        with patch('dev.get_dirty_paths') as mock_paths:
            self.assertEqual(dev.get_dirty_age_days(Path(self.tmp), ['old.py', 'other.py']), 40)
        mock_paths.assert_not_called()

    def test_stale_change_reports_its_age(self):
        self._touch('old.py', 40)
        with patch('dev.get_dirty_paths', return_value=['old.py']):
            self.assertEqual(dev.get_dirty_age_days(Path(self.tmp)), 40)

    def test_rename_uses_destination_path(self):
        self._touch('new.py', 30)
        with patch('dev.get_dirty_paths', return_value=['new.py']):
            self.assertEqual(dev.get_dirty_age_days(Path(self.tmp)), 30)

    def test_deletions_only_is_none(self):
        with patch('dev.get_dirty_paths', return_value=['gone.py']):
            self.assertIsNone(dev.get_dirty_age_days(Path(self.tmp)))

    def test_spaced_path(self):
        self._touch('spaced name.py', 25)
        with patch('dev.get_dirty_paths', return_value=['spaced name.py']):
            self.assertEqual(dev.get_dirty_age_days(Path(self.tmp)), 25)


class TestGetDefaultBranch(unittest.TestCase):
    """A configured defaultBranch wins over origin/HEAD when it exists on origin."""

    @staticmethod
    def _rungit(existing_remote_branches, origin_head='refs/remotes/origin/master'):
        def se(repo, *args):
            if args and args[0] == 'show-ref':
                ref = args[-1]
                return (ref.split('refs/remotes/origin/')[-1] in existing_remote_branches, '')
            if args and args[0] == 'symbolic-ref':
                return (bool(origin_head), origin_head)
            return (True, '')
        return se

    def test_configured_branch_wins_over_origin_head(self):
        with patch('dev.run_git', side_effect=self._rungit({'master', 'main', 'mirror/main'})):
            self.assertEqual(dev.get_default_branch(Path('/tmp/repo'), 'mirror/main'), 'mirror/main')

    def test_missing_configured_branch_falls_back_to_origin_head(self):
        with patch('dev.run_git', side_effect=self._rungit({'master'})):
            self.assertEqual(dev.get_default_branch(Path('/tmp/repo'), 'mirror/main'), 'master')

    def test_no_configured_branch_uses_origin_head(self):
        with patch('dev.run_git', side_effect=self._rungit({'master'})):
            self.assertEqual(dev.get_default_branch(Path('/tmp/repo')), 'master')

    def test_falls_back_to_main_when_no_origin_head(self):
        with patch('dev.run_git', side_effect=self._rungit({'main'}, origin_head='')):
            self.assertEqual(dev.get_default_branch(Path('/tmp/repo')), 'main')

    def test_stale_origin_head_falls_back_to_existing_branch(self):
        with patch('dev.run_git', side_effect=self._rungit(
                {'master'}, origin_head='refs/remotes/origin/main')):
            self.assertEqual(dev.get_default_branch(Path('/tmp/repo')), 'master')

    def test_stale_origin_head_without_fallback_returns_none(self):
        with patch('dev.run_git', side_effect=self._rungit(set())):
            self.assertIsNone(dev.get_default_branch(Path('/tmp/repo')))


class TestCheckStaleBranchConfiguredDefault(unittest.TestCase):
    """A mirror/* branch is only exempt from the stale prompt when it is not the default."""

    def setUp(self):
        for target, value in (('dev._clear_pinned_index_bits', []),
                              ('dev._stash_before_switch', None)):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @patch('dev.get_branch_age_days', return_value=365)
    @patch('dev.get_current_branch', return_value='mirror/main')
    @patch('builtins.input', return_value='y')
    @patch('subprocess.run')
    def test_configured_mirror_default_is_not_prompted(self, mock_run, _i, _c, _a):
        with patch('dev.get_default_branch', return_value='mirror/main'):
            dev.check_stale_branch(Path('/tmp/repo'), 'bigrepo.infra',
                                   default_branch='mirror/main')
        mock_run.assert_not_called()

    @patch('dev.get_branch_age_days', return_value=365)
    @patch('dev.get_current_branch', return_value='mirror/old')
    @patch('builtins.input', return_value='y')
    @patch('subprocess.run')
    def test_other_mirror_branch_still_exempt(self, mock_run, _i, _c, _a):
        with patch('dev.get_default_branch', return_value='mirror/main'):
            dev.check_stale_branch(Path('/tmp/repo'), 'bigrepo.infra',
                                   default_branch='mirror/main')
        mock_run.assert_not_called()

    @patch('dev.get_branch_age_days', return_value=365)
    @patch('dev.get_current_branch', return_value='user/x/old')
    @patch('builtins.input', return_value='y')
    @patch('subprocess.run')
    def test_feature_branch_switches_to_configured_default(self, mock_run, _i, _c, _a):
        mock_run.return_value = type('R', (), {'returncode': 0})()
        with patch('dev.get_default_branch', return_value='mirror/main'):
            dev.check_stale_branch(Path('/tmp/repo'), 'bigrepo.infra',
                                   default_branch='mirror/main')
        self.assertEqual(mock_run.call_count, 3)
        self.assertIn('mirror/main', mock_run.call_args_list[1].args[0])


class TestCmdPrDiff(unittest.TestCase):

    def test_pr_git_read_preserves_status_and_strips_only_stdout(self):
        response = subprocess.CompletedProcess([], 3, ' origin/main\n', 'not stdout')
        with patch('dev.subprocess.run', return_value=response) as run:
            result = dev._read_pr_git('working repo', 'rev-parse', '--abbrev-ref', 'origin/HEAD')
        self.assertEqual(result, (3, 'origin/main'))
        run.assert_called_once_with(
            ['git', '--no-pager', '-C', 'working repo', 'rev-parse', '--abbrev-ref', 'origin/HEAD'],
            capture_output=True, text=True)

    def _make_args(self, **kwargs):
        defaults = dict(repo=None, branch=None, id=None, diff_args=[])
        defaults.update(kwargs)
        return argparse.Namespace(**defaults)

    @patch('dev._resolve_pr_context')
    def test_returns_error_when_no_context(self, mock_ctx):
        mock_ctx.return_value = None
        rc = dev.cmd_pr_diff(self._make_args())
        self.assertEqual(rc, 1)

    @patch('subprocess.run')
    @patch('dev.get_ado_token', return_value='fake-token')
    @patch('dev._resolve_pr_context')
    def test_fetches_target_from_pr_api(self, mock_ctx, mock_token, mock_run):
        git_fn = lambda *a: (0, '')
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', git_fn)
        pr_json = json.dumps({'targetRefName': 'refs/heads/main'}).encode()
        mock_resp = type('R', (), {
            'read': lambda self: pr_json,
            '__enter__': lambda self: self,
            '__exit__': lambda *a: None,
        })()
        mock_run.return_value = type('R', (), {'returncode': 0})()
        with patch('urllib.request.urlopen', return_value=mock_resp):
            rc = dev.cmd_pr_diff(self._make_args())
        self.assertEqual(rc, 0)
        diff_call = [c for c in mock_run.call_args_list if 'diff' in c[0][0]]
        self.assertTrue(len(diff_call) > 0)
        self.assertIn('origin/main...HEAD', ' '.join(diff_call[-1][0][0]))

    @patch('subprocess.run')
    @patch('dev._resolve_pr_context')
    def test_falls_back_to_default_branch(self, mock_ctx, mock_run):
        def git_fn(*cmd_args):
            if 'rev-parse' in cmd_args:
                return 0, 'origin/main'
            return 0, ''
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', None, 'az', git_fn)
        mock_run.return_value = subprocess.CompletedProcess([], 0, stdout='origin/main\n', stderr='')
        rc = dev.cmd_pr_diff(self._make_args())
        self.assertEqual(rc, 0)

    @patch('subprocess.run')
    @patch('dev._resolve_pr_context')
    def test_id_mode_uses_remote_refs(self, mock_ctx, mock_run):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', None, 'az', None)
        mock_run.return_value = subprocess.CompletedProcess([], 0, stdout='origin/master\n', stderr='')
        rc = dev.cmd_pr_diff(self._make_args())
        self.assertEqual(rc, 0)
        diff_call = [c for c in mock_run.call_args_list if 'diff' in c[0][0]]
        self.assertTrue(len(diff_call) > 0)
        self.assertIn('origin/feat', ' '.join(diff_call[-1][0][0]))

    @patch('subprocess.run')
    @patch('dev._resolve_pr_context')
    def test_extra_args_passed_to_git_diff(self, mock_ctx, mock_run):
        git_fn = lambda *a: (0, 'origin/main')
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', None, 'az', git_fn)
        mock_run.return_value = subprocess.CompletedProcess([], 0, stdout='origin/main\n', stderr='')
        rc = dev.cmd_pr_diff(self._make_args(diff_args=['--', '--stat']))
        self.assertEqual(rc, 0)
        diff_call = [c for c in mock_run.call_args_list if 'diff' in c[0][0]]
        self.assertTrue(len(diff_call) > 0)
        self.assertIn('--stat', diff_call[-1][0][0])


    @patch('dev._fetch_pr')
    @patch('subprocess.run')
    @patch('dev._resolve_pr_context')
    def test_reuses_resolved_pr_without_refetch(self, mock_ctx, mock_run, mock_fetch):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', None)
        mock_run.return_value = subprocess.CompletedProcess([], 0, stdout='origin/master\n', stderr='')
        args = self._make_args(resolved_pr={'targetRefName': 'refs/heads/main'})
        rc = dev.cmd_pr_diff(args)
        self.assertEqual(rc, 0)
        mock_fetch.assert_not_called()
        diff_call = [c for c in mock_run.call_args_list if 'diff' in c[0][0]]
        self.assertTrue(len(diff_call) > 0)
        self.assertIn('origin/main...origin/feat', ' '.join(diff_call[-1][0][0]))


class TestCmdPrReviewDoc(unittest.TestCase):
    """dev pr review-doc writes a formatted local review from the reviewers' JSON, or nothing."""

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.errors = self.enterContext(patch('sys.stderr', new_callable=StringIO))
        self.lint = self.enterContext(patch('dev.cmd_md', return_value=0))
        self.review = {
            'reviewers': ['Area owner', 'Security'], 'verdict': 'Comment, no blockers', 'risk': 'Low',
            'summary': 'Adds a cache.', 'change': 'Nothing blocks it.',
            'why': 'Builds fetch the tool [from the store](https://x/y) every time.',
            'risks': ['Only one | template line changes.'],
            'comments': [{'label': 'Optional, Low', 'file': 'a/b.yml', 'line': 12, 'text': 'Could you pin it?'}]}

        def resolve(lookup):
            lookup.resolved_pr = {'title': 'Add [cache]', 'sourceRefName': 'refs/heads/user/x/cache',
                                  'targetRefName': 'refs/heads/main', 'createdBy': {'displayName': 'Ada'},
                                  'lastMergeSourceCommit': {'commitId': 'e33c34b108bf2cee'}}
            return ('contoso', 'Platform', 'repo one', 'feature', 5, 'az', None)

        self.resolve = self.enterContext(patch('dev._resolve_pr_context', side_effect=resolve))

    def write(self, review=None):
        path = self.tmp / 'review.json'
        path.write_text(json.dumps(self.review if review is None else review), encoding='utf-8')
        return str(path)

    def run_doc(self, review=None, out='out/5.md'):
        return dev.cmd_pr_review_doc(argparse.Namespace(id=5, input=self.write(review),
                                                        out=out and str(self.tmp / out)))

    def test_writes_the_header_and_every_section_in_order(self):
        self.assertEqual(self.run_doc(), 0)
        self.assertEqual((self.tmp / 'out' / '5.md').read_text(encoding='utf-8'), '''# Review: PR 5

[PR 5 Add \\[cache\\]](https://dev.azure.com/contoso/Platform/_git/repo%20one/pullrequest/5)

- **What it does:** Adds a cache.
- **Verdict:** Comment, no blockers
- **What must change:** Nothing blocks it.

| | |
| --- | --- |
| Author | Ada |
| Repository | repo one, `user/x/cache` → `main` |
| Head | `e33c34b108` |
| Reviewers | Area owner, Security |
| Risk | **Low** |

## Why it's needed

Builds fetch the tool [from the store](https://x/y) every time.

## Risk

- Only one | template line changes.

## Proposed comments

1. Optional, Low, `a/b.yml:12`:

   > Could you pin it?

Nothing has been posted or voted.
''')
        self.assertEqual(list((self.tmp / 'out').iterdir()), [self.tmp / 'out' / '5.md'])
        self.assertNotIn('Review readability', self.errors.getvalue())

    def test_warns_on_long_paragraphs_and_file_refs_outside_the_comments(self):
        review = {**self.review, 'change': 'Drop the retry in src/build/fetch.py:40.',
                  'why': ' '.join(['The store throttles every build that fetches the tool.'] * 8)}
        self.assertEqual(self.run_doc(review), 0)
        warnings = [line for line in self.errors.getvalue().splitlines() if 'Review readability' in line]
        self.assertEqual(len(warnings), 2, warnings)
        self.assertIn('why has a 5-line paragraph', warnings[0])
        self.assertIn('change names src/build/fetch.py:40', warnings[1])

    def test_no_comments_still_ends_with_the_closing_line(self):
        self.assertEqual(self.run_doc({**self.review, 'comments': []}), 0)
        self.assertTrue((self.tmp / 'out' / '5.md').read_text(encoding='utf-8').endswith(
            '## Proposed comments\n\nNone.\n\nNothing has been posted or voted.\n'))

    def test_a_missing_or_malformed_section_writes_nothing_and_reads_no_pr(self):
        cases = ({key: value for key, value in self.review.items() if key != 'why'}, {**self.review, 'extra': 1},
                 {**self.review, 'risk': 'Severe'}, {**self.review, 'summary': 'One.\nTwo.'},
                 {**self.review, 'change': 'One.\nTwo.'},
                 {**self.review, 'risks': []}, {**self.review, 'comments': [{'label': 'Low', 'file': 'a', 'line': 0,
                                                                              'text': 'x'}]})
        for review in cases:
            with self.subTest(review=review):
                self.assertEqual(self.run_doc(review), 1)
        self.assertIn('Review not written', self.errors.getvalue())
        self.assertFalse((self.tmp / 'out').exists())
        self.resolve.assert_not_called()

    def test_lint_failure_keeps_no_file_and_the_folder_comes_from_config(self):
        self.lint.return_value = 1
        self.assertEqual(self.run_doc(), 1)
        self.assertEqual(list((self.tmp / 'out').iterdir()), [])
        self.lint.return_value = 0
        with patch('dev.load_config', return_value={}):
            self.assertEqual(self.run_doc(out=None), 1)
        self.assertIn('set pr.reviewDir', self.errors.getvalue())
        with patch('dev.load_config', return_value={'pr': {'reviewDir': str(self.tmp / 'reviews')}}):
            self.assertEqual(self.run_doc(out=None), 0)
        self.assertTrue((self.tmp / 'reviews' / '5.md').exists())


class TestCmdAdoWiUpdate(unittest.TestCase):
    """dev ado wi update writes Markdown fields, state and reasons or a comment, then reads the item back."""

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.errors = self.enterContext(patch('sys.stderr', new_callable=StringIO))
        self.item = {'id': 7, 'rev': 4, 'fields': {'System.WorkItemType': 'Bug', 'System.State': 'Active',
                                                  'System.Title': 'Fix it'}, 'multilineFieldsFormat': {}}
        self.calls = []

        def request(method, url, body=None, **kwargs):
            self.calls.append((method, url, body, kwargs.get('content_type')))
            if method == 'PATCH':
                for op in body[1:]:
                    section, field = op['path'].split('/')[1:]
                    self.item.setdefault(section, {})[field] = op['value']
                self.item['rev'] += 1
            if method == 'POST':
                return {'id': 55, 'text': body['text']}
            return json.loads(json.dumps(self.item))

        self.request = self.enterContext(patch('dev._ado_request', side_effect=request))

    def update(self, **options):
        return dev.cmd_ado_wi(argparse.Namespace(**({
            'wi_command': 'update', 'id': 7, 'description_file': None, 'repro_file': None, 'state': None,
            'reason': None, 'resolved_reason': None, 'comment': None, 'yes': False,
            'project': 'contoso/Team Project'} | options)))

    def write(self, name, text):
        (self.tmp / name).write_text(text, encoding='utf-8')
        return str(self.tmp / name)

    def test_sets_markdown_fields_and_resolution_in_one_guarded_patch_then_reads_back(self):
        self.assertEqual(self.update(description_file=self.write('d.md', '## Symptom\n\n- x\n'),
                                     state='Resolved', resolved_reason='Fixed', comment='Fixed in **!42**'), 0)
        get, patch_, post, readback = self.calls
        self.assertEqual((get[0], patch_[0], post[0], readback[0]), ('GET', 'PATCH', 'POST', 'GET'))
        self.assertIn('/_apis/wit/workitems/7?api-version=7.1-preview.3', patch_[1])
        self.assertEqual(patch_[3], 'application/json-patch+json')
        self.assertEqual(patch_[2], [
            {'op': 'test', 'path': '/rev', 'value': 4},
            {'op': 'add', 'path': '/fields/System.Description', 'value': '## Symptom\n\n- x\n'},
            {'op': 'add', 'path': '/multilineFieldsFormat/System.Description', 'value': 'Markdown'},
            {'op': 'add', 'path': '/fields/System.State', 'value': 'Resolved'},
            {'op': 'add', 'path': '/fields/Microsoft.VSTS.Common.ResolvedReason', 'value': 'Fixed'}])
        self.assertIn('/workitems/7/comments?format=markdown', post[1])
        self.assertIn('Updated 7 Bug [Resolved] Fix it (rev 5)', self.output.getvalue())
        self.assertIn('Comment 55 added', self.output.getvalue())

    def test_existing_html_needs_yes_and_nothing_is_written_without_it(self):
        self.item['fields']['Microsoft.VSTS.TCM.ReproSteps'] = '<div>Open <b>the</b> page</div>'
        repro = self.write('r.md', '1. Open the page\n')
        self.assertEqual(self.update(repro_file=repro), 1)
        self.assertIn('holds HTML that would switch to Markdown for good: "Open the page"', self.errors.getvalue())
        self.assertEqual([call[0] for call in self.calls], ['GET'])
        self.assertEqual(self.update(repro_file=repro, yes=True), 0)
        self.assertEqual(self.item['multilineFieldsFormat']['Microsoft.VSTS.TCM.ReproSteps'], 'Markdown')

    def test_a_readback_that_differs_fails(self):
        def lossy(method, url, body=None, **_):
            if method == 'PATCH':
                return None
            return json.loads(json.dumps(self.item))
        self.request.side_effect = lossy
        self.assertEqual(self.update(state='Closed'), 1)
        self.assertIn('reads back differently for: System.State', self.errors.getvalue())

    def test_an_ampersand_that_ado_stores_as_an_entity_still_reads_back_as_written(self):
        text = '[README](https://x/y?path=README.md&version=GBmain&_a=preview)\n'

        def stores_entities(method, url, body=None, **_):
            if method == 'PATCH':
                self.item['fields']['System.Description'] = body[1]['value'].replace('&', '&amp;')
                self.item['multilineFieldsFormat']['System.Description'] = 'markdown'
            return json.loads(json.dumps(self.item))
        self.request.side_effect = stores_entities
        self.assertEqual(self.update(description_file=self.write('d.md', text)), 0)

    def test_inputs_are_checked_before_any_request(self):
        empty = self.write('e.md', '  \n')
        for options, message in (({}, 'Nothing to update'), ({'comment': ' '}, '--comment is empty'),
                                 ({'description_file': empty}, 'is empty'),
                                 ({'description_file': '-', 'repro_file': '-'}, 'can read stdin')):
            with self.subTest(message=message):
                with patch('pipelines.project', return_value=('contoso', 'Team Project')):
                    self.assertEqual(self.update(**options), 1)
                self.assertIn(message, self.errors.getvalue())
        self.assertEqual(self.calls, [])

    def test_text_naming_a_teammate_is_refused_before_any_request(self):
        with patch('dev.load_config', return_value={'ai': {'team': {'blake': {}}}}), \
                patch('pipelines.project', return_value=('contoso', 'Team Project')):
            self.assertEqual(self.update(description_file=self.write('d.md', 'Blake found it\n')), 1)
            self.assertEqual(self.update(comment='Over to blake'), 1)
        self.assertIn('Not sent: the text names teammates (blake)', self.errors.getvalue())
        self.assertEqual(self.calls, [])

    def test_ado_rejections_are_reported_with_their_detail(self):
        self.request.side_effect = dev.AdoError("ADO PATCH failed (400): TF401320: Rule Error for field Resolved "
                                                "Reason", 400)
        self.assertEqual(self.update(state='Resolved'), 1)
        self.assertIn('Work item 7 not updated: ADO PATCH failed (400): TF401320', self.errors.getvalue())


class TestCmdAdoWi(unittest.TestCase):

    def setUp(self):
        self.request = self.enterContext(patch('dev._ado_request'))
        self.output = self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.errors = self.enterContext(patch('sys.stderr', new_callable=StringIO))
        self.item = {'id': 7, 'fields': {
            'System.WorkItemType': 'Bug', 'System.State': 'Active', 'System.Title': 'Fix it',
            'System.AssignedTo': {'displayName': 'Ada'}, 'System.IterationPath': 'Team\\S1', 'System.Parent': 3,
        }, 'relations': [
            {'rel': 'ArtifactLink', 'url': 'vstfs:///Git/PullRequestId/p%2Fr%2F42'},
            {'rel': 'ArtifactLink', 'url': 'vstfs:///Git/Commit/p%2Fr%2Fabc'},
            {'rel': 'System.LinkTypes.Hierarchy-Reverse', 'url': 'https://x/_apis/wit/workItems/3'},
        ]}

    def run_wi(self, command, **options):
        return dev.cmd_ado_wi(argparse.Namespace(**({
            'wi_command': command, 'ids': [], 'wiql': '', 'top': 50, 'project': 'contoso/Team Project',
            'json': True} | options)))

    def test_text_is_plain_description_and_for_a_bug_also_repro_steps(self):
        fields = {'System.WorkItemType': 'Bug', 'System.Description': '<p>Seen &amp; logged</p>',
                  'Microsoft.VSTS.TCM.ReproSteps': '<div>Open\n<b>it</b></div>'}
        self.assertEqual(dev._work_item_text(fields), 'Seen & logged Open it')
        self.assertEqual(dev._work_item_text({**fields, 'System.WorkItemType': 'Deliverable'}), 'Seen & logged')
        self.assertEqual(dev._work_item_text({'System.WorkItemType': 'Bug'}), '')

    def test_show_reads_relations_and_reports_unreadable_ids(self):
        self.request.return_value = {'value': [self.item, None]}
        self.assertEqual(self.run_wi('show', ids=[7, 8, 7]), 1)
        method, url = self.request.call_args.args
        parsed = urlsplit(url)
        self.assertEqual((method, parsed.path), ('GET', '/contoso/Team%20Project/_apis/wit/workitems'))
        self.assertEqual(parse_qs(parsed.query)['ids'], ['7,8'])
        self.assertEqual(parse_qs(parsed.query)['errorPolicy'], ['omit'])
        [row] = json.loads(self.output.getvalue())
        self.assertEqual((row['id'], row['state'], row['assignedTo'], row['parent'], row['prs']),
                         (7, 'Active', 'Ada', 3, [42]))
        self.assertTrue(row['url'].endswith('/contoso/Team%20Project/_workitems/edit/7'))
        self.assertIn('Not found or not readable: 8', self.errors.getvalue())

    def test_query_reads_flat_wiql_results_and_rejects_link_queries(self):
        self.request.side_effect = [{'queryResultType': 'workItem', 'workItems': [{'id': 7}]},
                                    {'value': [self.item]}]
        self.assertEqual(self.run_wi('query', wiql='SELECT [System.Id] FROM WorkItems', top=5), 0)
        method, url, body = self.request.call_args_list[0].args
        self.assertEqual((method, body), ('POST', {'query': 'SELECT [System.Id] FROM WorkItems'}))
        self.assertIn('$top=5', url)
        self.assertEqual([row['id'] for row in json.loads(self.output.getvalue())], [7])
        self.request.side_effect = [{'queryResultType': 'workItemLink', 'workItemRelations': []}]
        self.assertEqual(self.run_wi('query', wiql='SELECT [System.Id] FROM WorkItemLinks'), 1)
        self.assertIn('Only flat WIQL', self.errors.getvalue())

    def test_cli_rejects_ids_ado_would_fail_the_batch_for(self):
        for bad in ('0', '99999999999', 'x'):
            with self.subTest(bad=bad), patch('sys.argv', ['dev', 'ado', 'wi', 'show', '7', bad]), \
                    patch('dev.trust_claude_workspace'), patch('dev.get_base_path', return_value='.'), \
                    self.assertRaises(SystemExit) as exit_:
                dev.main()
            self.assertEqual(exit_.exception.code, 2)
            self.assertIn(f'invalid work item ID: {bad}', self.errors.getvalue())
        self.request.assert_not_called()


class TestCmdAdoFile(unittest.TestCase):

    def setUp(self):
        self.request = self.enterContext(patch('dev._ado_request'))
        self.output = self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.errors = self.enterContext(patch('sys.stderr', new_callable=StringIO))
        self.commit = 'a' * 40
        self.item = {'path': '/folder/a & b.txt', 'commitId': self.commit, 'gitObjectType': 'blob',
                     'content': 'first\r\nsecond'}
        self.request.return_value = self.item

    def read(self, **options):
        return dev.cmd_ado_file(argparse.Namespace(**({
            'repository': 'A repo', 'path': 'folder/a & b.txt', 'project': 'contoso/Team Project',
            'ref': None, 'json': False,
        } | options)))

    def query(self):
        method, url = self.request.call_args.args
        self.assertEqual(method, 'GET')
        parsed = urlsplit(url)
        self.assertEqual(parsed.path, '/contoso/Team%20Project/_apis/git/repositories/A%20repo/items')
        return parse_qs(parsed.query)

    def test_reads_text_without_checkout_using_the_remote_default_when_ref_omitted(self):
        with patch('dev.subprocess.run') as subprocess_run:
            self.assertEqual(self.read(), 0)
        subprocess_run.assert_not_called()
        self.assertEqual(self.output.getvalue(), 'first\nsecond')
        self.assertEqual(self.query(), {
            'path': ['/folder/a & b.txt'], '$format': ['json'], 'api-version': ['7.1'],
            'includeContent': ['true'], 'includeContentMetadata': ['true'],
        })

    def test_encodes_branches_tags_and_full_commit_refs_with_the_right_version_type(self):
        for label, ref, version, kind in (
                ('short branch', 'user/a&b', 'user/a&b', 'branch'),
                ('full branch', 'refs/heads/main', 'main', 'branch'),
                ('tag', 'refs/tags/v1.0', 'v1.0', 'tag'),
                ('commit', self.commit.upper(), self.commit.upper(), 'commit')):
            with self.subTest(label=label):
                self.assertEqual(self.read(ref=ref), 0)
                query = self.query()
                self.assertEqual(query['versionDescriptor.version'], [version])
                self.assertEqual(query['versionDescriptor.versionType'], [kind])

    def test_json_reads_directory_metadata_without_requesting_content(self):
        item = {'path': '/folder', 'commitId': self.commit, 'gitObjectType': 'tree', 'isFolder': True}
        self.request.return_value = item
        self.assertEqual(self.read(path='/folder/', json=True), 0)
        self.assertEqual(json.loads(self.output.getvalue()), item)
        self.assertEqual(self.query(), {'path': ['/folder'], '$format': ['json'], 'api-version': ['7.1']})

    def test_empty_text_file_succeeds_without_added_output(self):
        self.request.return_value = dict(self.item, content='')
        self.assertEqual(self.read(), 0)
        self.assertEqual(self.output.getvalue(), '')
        self.assertEqual(self.errors.getvalue(), '')

    def test_unavailable_or_wrong_file_never_prints_contents(self):
        for label, item, diagnostic in (
                ('wrong commit', dict(self.item, commitId='b' * 40), 'did not match the requested commit'),
                ('wrong path', dict(self.item, path='/other.txt'), 'Invalid Git Item response'),
                ('no text', dict(self.item, content=None), 'has no text content'),
                ('directory', dict(self.item, isFolder=True), 'Item is a directory'),
                ('binary', dict(self.item, contentMetadata={'isBinary': True}), 'Item is binary')):
            with self.subTest(label=label):
                self.request.return_value = item
                self.assertEqual(self.read(ref=self.commit), 1)
                self.assertEqual(self.output.getvalue(), '')
                self.assertIn(diagnostic, self.errors.getvalue())
                self.errors.seek(0)
                self.errors.truncate()
        self.request.side_effect = TimeoutError('read timed out')
        self.assertEqual(self.read(), 1)
        self.assertEqual(self.output.getvalue(), '')
        self.assertIn('read timed out', self.errors.getvalue())

    def test_unsupported_explicit_ref_fails_before_making_a_request(self):
        self.assertEqual(self.read(ref='refs/heads/'), 1)
        self.assertIn('--ref must name a branch', self.errors.getvalue())
        self.request.assert_not_called()

    def test_ado_file_dispatches_repo_path_and_options(self):
        with patch('sys.argv', ['dev', 'ado', 'file', 'repo', '/item', '--ref', 'main',
                               '--project', 'contoso/Project', '--json']), \
                patch('dev.trust_claude_workspace'), patch('dev.get_base_path', return_value='.'), \
                patch('dev.cmd_ado_file', return_value=7) as dispatch:
            self.assertEqual(dev.main(), 7)
        args = dispatch.call_args.args[0]
        self.assertEqual((args.repository, args.path, args.ref, args.project, args.json),
                         ('repo', '/item', 'main', 'contoso/Project', True))


class TestCmdPrPolicy(unittest.TestCase):

    def setUp(self):
        self.pr = {'repository': {'project': {'id': 'project-id'}}}
        self.ctx = self.enterContext(patch('dev._resolve_pr_context', return_value=(
            'contoso', 'Platform', 'repo', 'feature', 42, 'az', None)))
        self.config = self.enterContext(patch('dev.load_config', return_value={}))
        self.fetch = self.enterContext(patch('dev._fetch_pr_policy_evaluations', return_value=[]))
        self.get = self.enterContext(patch('dev._ado_get_json'))
        self.post = self.enterContext(patch('dev._ado_post_json'))
        self.output = self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.errors = self.enterContext(patch('sys.stderr', new_callable=StringIO))

    def _args(self, json_output=False):
        return argparse.Namespace(id=42, repo=None, branch=None, resolved_pr=self.pr, json=json_output)

    @staticmethod
    def _policy(number, status='running', **settings):
        return {
            'evaluationId': f'evaluation-{number}', 'status': status,
            'context': {'buildId': number + 100},
            'configuration': {
                'id': number, 'isEnabled': True, 'isBlocking': True,
                'settings': settings or {'statusGenre': 'ci', 'statusName': f'check-{number}'},
            },
        }

    def test_prints_only_unique_outstanding_run_links_without_detail_requests(self):
        self.fetch.return_value = [
            self._policy(1, 'queued'), self._policy(2, 'running'),
            self._policy(3, 'rejected'), self._policy(4, 'broken'),
            self._policy(5, 'approved'), self._policy(6, 'notApplicable'),
            self._policy(7, minimumApproverCount=2),
            self._policy(8, 'running'), self._policy(1, 'rejected'),
        ]
        self.fetch.return_value[6]['context'] = {}
        self.fetch.return_value[7]['configuration']['isBlocking'] = False
        self.assertEqual(dev.cmd_pr_policy(self._args()), 0)
        self.assertEqual(self.output.getvalue(), ''.join(
            f'https://dev.azure.com/contoso/Platform/_build/results?buildId={build_id}\n'
            for build_id in (101, 102, 103, 104, 108)))
        self.fetch.assert_called_once_with('contoso', 'project-id', 42)
        self.get.assert_not_called()
        self.post.assert_not_called()

    def test_exclusions_match_names_not_substrings_and_skip_disabled_policies(self):
        self.config.return_value = {'pr': {'policyExclude': ['external approval', 'legacy-*']}}
        self.fetch.return_value = [
            self._policy(1, statusName='EXTERNAL APPROVAL'),
            self._policy(2, statusName='external approval tests'),
            self._policy(3, statusName='legacy-lint'),
            self._policy(4), self._policy(5),
        ]
        self.fetch.return_value[-2]['configuration']['isEnabled'] = False
        self.fetch.return_value[-1]['configuration']['isDeleted'] = True
        self.assertEqual(dev.cmd_pr_policy(self._args()), 0)
        self.assertEqual(self.output.getvalue(),
                         'https://dev.azure.com/contoso/Platform/_build/results?buildId=102\n')

    def _wait_args(self, timeout=None, queue=None):
        return argparse.Namespace(id=42, repo=None, branch=None, resolved_pr=self.pr, json=False, wait=True,
                                  timeout=timeout, queue=queue)

    @staticmethod
    def _presence(status, commit):
        return {'evaluationId': 'presence', 'status': status, 'context': {'evaluatedSourceCommit': commit},
                'configuration': {'id': 6017423, 'isEnabled': True, 'isBlocking': True, 'settings': {},
                                  'type': {'displayName': 'Proof Of Presence'}}}

    def test_proof_of_presence_shows_even_when_excluded_until_it_passes_for_the_head(self):
        # 17809434 was rejected at its head d1a039de69 and 17907725 approved at 0318d4b01d (R's 12-17 reads); the
        # private config excludes the policy by name, which keeps it out of readiness views but not out of here.
        self.config.return_value = {'pr': {'policyExclude': ['POP', 'Proof Of Presence']}}
        rejected, passed = 'd1a039de69518be8de9721bec97584b411ddab1d', '0318d4b01d495f73315449751894d2d56d3d2426'
        page = 'https://dev.azure.com/contoso/Platform/_git/repo/pullrequest/42'
        cases = [(rejected, self._presence('rejected', rejected), f'Proof of presence needed (policy rejected): {page}\n'),
                 (passed, self._presence('approved', passed), ''),
                 (rejected, self._presence('approved', passed),
                  f'Proof of presence needed (it passed for 0318d4b01d, not head d1a039de69): {page}\n')]
        for head, presence, printed in cases:
            with self.subTest(status=presence['status'], head=head[:10]):
                self.pr['lastMergeSourceCommit'] = {'commitId': head}
                self.fetch.return_value = [presence]
                self.output.truncate(0)
                self.output.seek(0)
                self.assertEqual(dev.cmd_pr_policy(self._args()), 0)
                self.assertEqual(self.output.getvalue(), printed)
        self.output.truncate(0)
        self.output.seek(0)
        self.assertEqual(dev.cmd_pr_policy(self._args(json_output=True)), 0)
        self.assertEqual([(entry['name'], entry['status']) for entry in json.loads(self.output.getvalue())],
                         [('Proof Of Presence', 'approved')])

    def _build(self, number, status, **context):
        policy = self._policy(number, status, buildDefinitionId=number + 70, displayName=f'Build {number}')
        policy['context'].update(context)
        return policy

    def test_wait_polls_until_blocking_builds_finish_and_ignores_reviewer_policies(self):
        reviewers = self._policy(9, 'queued')  # a non-build policy that only a person can change
        self.fetch.side_effect = [[self._build(1, 'running'), reviewers], [self._build(1, 'approved'), reviewers]]
        with patch('dev.time.sleep') as sleep:
            self.assertEqual(dev.cmd_pr_policy(self._wait_args()), 0)
        sleep.assert_called_once_with(dev.PR_POLICY_WAIT_SECONDS)
        entries = json.loads(self.output.getvalue())
        self.assertEqual([(entry['name'], entry['status'], entry['needsRun']) for entry in entries],
                         [('Build 1', 'approved', False), ('ci/check-9', 'queued', None)])

    def test_wait_fails_on_a_rejected_or_expired_build_and_times_out_with_its_own_code(self):
        for build in (self._build(1, 'rejected'), self._build(1, 'approved', isExpired=True)):
            with self.subTest(status=build['status']):
                self.fetch.side_effect = None
                self.fetch.return_value = [build]
                self.assertEqual(dev.cmd_pr_policy(self._wait_args()), 1)
                self.assertIn('failed or need a run: Build 1', self.errors.getvalue())
        # A pass that ADO still accepts on a newer target isn't a failure.
        self.fetch.return_value = [self._build(1, 'approved', buildIsNotCurrent=True)]
        self.assertEqual(dev.cmd_pr_policy(self._wait_args()), 0)
        self.fetch.return_value = [self._build(1, 'running')]
        with patch('dev.time.sleep') as sleep, patch('dev.time.monotonic', side_effect=[0, 0, 300]):  # 5 min
            self.assertEqual(dev.cmd_pr_policy(self._wait_args(timeout=5)), 2)
        sleep.assert_called_once_with(dev.PR_POLICY_WAIT_SECONDS)
        self.assertIn('Timed out after 5 min; still pending: Build 1', self.errors.getvalue())
        self.assertEqual(json.loads(self.output.getvalue().split('\n]\n')[-2] + '\n]')[0]['status'], 'running')

    def test_wait_gives_a_just_queued_build_a_start_grace_then_reports_it_never_ran(self):
        unstarted = self._build(1, 'queued')
        unstarted['context'] = {}
        self.fetch.return_value = [unstarted]
        grace = dev.PR_POLICY_START_GRACE_SECONDS
        with patch('dev.time.sleep') as sleep, patch('dev.time.monotonic', side_effect=[0, 0, grace]):
            self.assertEqual(dev.cmd_pr_policy(self._wait_args()), 1)
        sleep.assert_called_once_with(dev.PR_POLICY_WAIT_SECONDS)
        self.assertIn('failed or need a run: Build 1', self.errors.getvalue())

    def test_wait_options_are_checked_before_any_read(self):
        self.assertEqual(dev.cmd_pr_policy(self._wait_args(queue=[])), 1)
        no_wait = self._args()
        no_wait.timeout = 5
        self.assertEqual(dev.cmd_pr_policy(no_wait), 1)
        self.assertEqual(dev.cmd_pr_policy(self._wait_args(timeout=0)), 1)
        self.fetch.assert_not_called()

    def test_json_lists_every_included_evaluation_with_its_blocking_flag_and_link(self):
        self.config.return_value = {'pr': {'policyExclude': ['legacy-*']}}
        self.fetch.return_value = [self._policy(1, 'approved'), self._policy(2, 'queued', displayName='Build'),
                                   self._policy(3, statusName='legacy-lint'), self._policy(4, 'notApplicable'),
                                   self._policy(5, 'approved', buildDefinitionId=77, displayName='Accepted',
                                                queueOnSourceUpdateOnly=True, validDuration=720),
                                   self._policy(6, 'approved', buildDefinitionId=78, displayName='Current'),
                                   self._policy(7, 'approved', buildDefinitionId=79, displayName='Expired'),
                                   self._policy(8, 'approved', buildDefinitionId=80, displayName='Immediate',
                                                queueOnSourceUpdateOnly=False, validDuration=0)]
        self.fetch.return_value[1]['context'] = {}
        self.fetch.return_value[1]['configuration']['settings']['buildDefinitionId'] = 76
        self.fetch.return_value[3]['configuration']['isBlocking'] = False
        self.fetch.return_value[4]['context']['buildIsNotCurrent'] = True
        self.fetch.return_value[6]['context'].update(buildIsNotCurrent=True, isExpired=True)
        self.fetch.return_value[7]['context']['buildIsNotCurrent'] = True
        self.assertEqual(dev.cmd_pr_policy(self._args(json_output=True)), 0)
        link = 'https://dev.azure.com/contoso/Platform/_build/results?buildId='

        def entry(name, status, build, definition=None, expired=None, current=None, needs=None, blocks=False,
                  blocking=True):
            return {'name': name, 'status': status, 'blocking': blocking, 'url': build and f'{link}{build}',
                    'definitionId': definition, 'buildId': build, 'expired': expired,
                    'notCurrent': None if current is None else not current, 'needsRun': needs,
                    'blocksCompletion': blocks}

        self.assertEqual(json.loads(self.output.getvalue()), [
            entry('ci/check-1', 'approved', 101),
            entry('Build', 'queued', None, 76, False, True, True, True),
            entry('ci/check-4', 'notApplicable', 104, blocking=False),
            # Not current under a timed expiry that hasn't elapsed: ADO still accepts it, so nothing is needed.
            entry('Accepted', 'approved', 105, 77, False, False, False),
            entry('Current', 'approved', 106, 78, False, True, False),
            # Expired passes and immediate-expiry policies on a newer target block completion even though approved.
            entry('Expired', 'approved', 107, 79, True, False, True, True),
            entry('Immediate', 'approved', 108, 80, True, False, True, True)])
        # A record without a status is an error, never a partial list.
        self.output.truncate(0)
        self.output.seek(0)
        del self.fetch.return_value[0]['status']
        self.assertEqual(dev.cmd_pr_policy(self._args(json_output=True)), 1)
        self.assertEqual(self.output.getvalue(), '')

    def test_unnamed_pipeline_needs_no_build_lookup(self):
        self.config.return_value = {'pr': {'policyExclude': ['external approval']}}
        self.fetch.return_value = [self._policy(1, buildDefinitionId=77)]
        self.assertEqual(dev.cmd_pr_policy(self._args()), 0)
        self.assertEqual(self.output.getvalue(),
                         'https://dev.azure.com/contoso/Platform/_build/results?buildId=101\n')
        self.get.assert_not_called()

    def test_errors_never_look_like_an_empty_successful_list(self):
        for config in ({'pr': []}, {'pr': {'policyExclude': 'skip'}},
                       {'pr': {'policyExclude': ['']}}):
            with self.subTest(config=config):
                self.config.return_value = config
                self.assertEqual(dev.cmd_pr_policy(self._args()), 1)
        self.config.return_value = {}
        self.fetch.side_effect = ValueError('unavailable')
        self.assertEqual(dev.cmd_pr_policy(self._args()), 1)
        self.assertEqual(self.output.getvalue(), '')
        self.assertIn('unavailable', self.errors.getvalue())
        self.post.assert_not_called()

    def test_no_pr_and_missing_project_fail(self):
        self.ctx.return_value = None
        self.assertEqual(dev.cmd_pr_policy(self._args()), 1)
        self.ctx.return_value = ('contoso', 'Platform', 'repo', 'feature', None, 'az', None)
        self.assertEqual(dev.cmd_pr_policy(self._args()), 1)
        self.ctx.return_value = ('contoso', 'Platform', 'repo', 'feature', 42, 'az', None)
        self.pr['repository'] = {}
        self.assertEqual(dev.cmd_pr_policy(self._args()), 1)
        self.fetch.assert_not_called()

    def test_draft_checks_without_runs_and_empty_results_produce_no_links(self):
        for records in ([], [self._policy(1, 'queued'), self._policy(2, 'running')]):
            for record in records:
                record['context'] = {}
            self.fetch.return_value = records
            self.assertEqual(dev.cmd_pr_policy(self._args()), 0)
        self.assertEqual(self.output.getvalue(), '')
        self.get.assert_not_called()
        self.post.assert_not_called()

    def test_evaluation_pagination_uses_project_artifact(self):
        with patch('dev._ado_request') as get:
            page = [self._policy(i) for i in range(100)]
            get.side_effect = [{'value': page}, {'value': [self._policy(100)]}]
            records = self._real_fetch('contoso', 'project-id', 42)
        self.assertEqual(len(records), 101)
        self.assertEqual(get.call_count, 2)
        query = parse_qs(urlsplit(get.call_args_list[1].args[1]).query)
        self.assertEqual(query['artifactId'], ['vstfs:///CodeReview/CodeReviewId/project-id/42'])
        self.assertEqual(query['$skip'], ['100'])
        self.assertEqual(query['api-version'], ['7.1-preview.1'])

    _real_fetch = staticmethod(dev._fetch_pr_policy_evaluations)

    def test_malformed_evaluation_response_fails(self):
        for response in (None, {}, {'value': None}, {'value': [None]}):
            with self.subTest(response=response), patch('dev._ado_request', return_value=response):
                with self.assertRaises(ValueError):
                    self._real_fetch('contoso', 'project-id', 42)


class TestCmdPrList(unittest.TestCase):

    def setUp(self):
        self.args = argparse.Namespace(project='contoso/Platform', json=True)
        self.request = self.enterContext(patch('dev._ado_request'))
        self.enterContext(patch('dev.load_config', return_value={'pr': {'policyExclude': ['legacy-*']}}))
        self.output = self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.errors = self.enterContext(patch('sys.stderr', new_callable=StringIO))
        self.identity = {'authenticatedUser': {'id': 'current-user'}, 'authorizedUser': {'id': 'different-user'}}

    @staticmethod
    def _pr(pr_id, repo, draft):
        return {
            'pullRequestId': pr_id, 'repository': {'name': repo, 'project': {'id': 'project-id'}},
            'title': f'Change {pr_id}', 'status': 'active', 'isDraft': draft,
            'sourceRefName': 'refs/heads/feature', 'targetRefName': 'refs/heads/main',
            'createdBy': {'id': 'current-user'},
        }

    @staticmethod
    def _policy(evaluation, status, name, **configuration):
        return {'evaluationId': evaluation, 'status': status,
                'configuration': {'settings': {'displayName': name}, **configuration}}

    def test_lists_authenticated_active_prs_across_repos_and_pages_with_policy_counts(self):
        self.request.side_effect = [
            self.identity, {'value': [self._pr(42, 'Client', True)]}, {'value': [self._pr(41, 'Server', False)]},
            {'value': []},
            {'value': [self._policy('a', 'approved', 'lint'), self._policy('b', 'rejected', 'legacy-check'),
                       self._policy('c', 'queued', 'tests'), self._policy('d', 'broken', 'disabled', isEnabled=False)]},
            {'value': [self._policy('e', 'notApplicable', 'other-branch')]},
        ]
        self.assertEqual(dev.cmd_pr_list(self.args), 0)
        self.assertEqual(json.loads(self.output.getvalue()), [
            {'id': 42, 'repository': 'Client', 'title': 'Change 42', 'draft': True,
             'source': 'refs/heads/feature', 'target': 'refs/heads/main',
             'url': 'https://dev.azure.com/contoso/Platform/_git/Client/pullrequest/42',
             'policies': {'approved': 1, 'queued': 1}},
            {'id': 41, 'repository': 'Server', 'title': 'Change 41', 'draft': False,
             'source': 'refs/heads/feature', 'target': 'refs/heads/main',
             'url': 'https://dev.azure.com/contoso/Platform/_git/Server/pullrequest/41', 'policies': {}},
        ])
        calls = self.request.call_args_list
        self.assertTrue(all(call.args[0] == 'GET' for call in calls))
        self.assertEqual(urlsplit(calls[0].args[1]).path, '/contoso/_apis/connectionData')
        for offset, index in enumerate((1, 2, 3)):
            url = urlsplit(calls[index].args[1])
            self.assertEqual(url.path, '/contoso/Platform/_apis/git/pullrequests')
            self.assertEqual(parse_qs(url.query), {
                '$skip': [str(offset)], '$top': ['100'], 'api-version': ['7.1'],
                'searchCriteria.creatorId': ['current-user'], 'searchCriteria.status': ['active'],
            })
        policy = parse_qs(urlsplit(calls[4].args[1]).query)
        self.assertEqual(policy['artifactId'], ['vstfs:///CodeReview/CodeReviewId/project-id/42'])
        self.assertEqual(policy['$skip'], ['0'])

    def test_unavailable_or_overlapping_discovery_page_never_prints_a_complete_list(self):
        page = {'value': [self._pr(42, 'Client', True)]}
        for label, second, diagnostic in (
                ('timeout', TimeoutError('page read timed out'), 'page read timed out'),
                ('overlap', page, 'pagination did not advance'),
                ('missing values', {}, 'Invalid Azure DevOps list')):
            with self.subTest(label=label):
                self.request.side_effect = [self.identity, page, second]
                self.assertEqual(dev.cmd_pr_list(self.args), 1)
                self.assertEqual(self.output.getvalue(), '')
                self.assertIn('Incomplete PR discovery:', self.errors.getvalue())
                self.assertIn(diagnostic, self.errors.getvalue())
                self.errors.seek(0)
                self.errors.truncate()

    def test_rejects_missing_identity_or_unverified_pr_metadata(self):
        pr = self._pr(42, 'Client', True)
        pr.pop('isDraft')
        for label, replies, diagnostic in (
                ('no identity', [dict(self.identity, authenticatedUser={})], 'authenticated Azure DevOps user'),
                ('unknown draft', [self.identity, {'value': [pr]}, {'value': []}], 'Incomplete metadata'),
                ('wrong author', [self.identity, {'value': [dict(pr, isDraft=True, createdBy={'id': 'other'})]},
                                  {'value': []}], 'did not match the active-author query')):
            with self.subTest(label=label):
                self.request.side_effect = replies
                self.assertEqual(dev.cmd_pr_list(self.args), 1)
                self.assertEqual(self.output.getvalue(), '')
                self.assertIn(diagnostic, self.errors.getvalue())
                self.errors.seek(0)
                self.errors.truncate()

    def test_incomplete_policy_lookup_keeps_prs_but_never_reports_partial_counts(self):
        self.request.side_effect = [
            self.identity, {'value': [self._pr(42, 'Client', True), self._pr(41, 'Server', False)]}, {'value': []},
            {'value': [self._policy(f'check-{i}', 'approved', 'lint') for i in range(100)]},
            TimeoutError('policy page timed out'), {'value': [self._policy('running', 'running', 'tests')]},
        ]
        self.assertEqual(dev.cmd_pr_list(self.args), 1)
        self.assertEqual([(row['id'], row['policies']) for row in json.loads(self.output.getvalue())],
                         [(42, None), (41, {'running': 1})])
        self.assertIn('PR 42 policy summary unavailable: policy page timed out', self.errors.getvalue())

    def test_empty_list_distinguishes_verified_no_owned_prs(self):
        self.request.side_effect = [self.identity, {'value': []}]
        self.assertEqual(dev.cmd_pr_list(self.args), 0)
        self.assertEqual(json.loads(self.output.getvalue()), [])
        self.assertEqual(self.errors.getvalue(), '')

    def test_text_reports_draft_state_and_no_policy_evaluations(self):
        self.args.json = False
        self.request.side_effect = [
            self.identity, {'value': [self._pr(42, 'Client', True)]}, {'value': []}, {'value': []},
        ]
        self.assertEqual(dev.cmd_pr_list(self.args), 0)
        line = self.output.getvalue()
        self.assertIn('Client PR 42 [draft]', line)
        self.assertIn('policies: no evaluations', line)


class TestCmdPrTag(unittest.TestCase):

    def setUp(self):
        self.enterContext(patch('dev._resolve_pr_context', return_value=(
            'contoso', 'Platform', 'repo', 'feature', 42, 'az', None)))
        self.names = self.enterContext(patch('dev._pr_tag_names', return_value={'working', 'feature'}))
        self.post = self.enterContext(patch('dev._ado_post_json', return_value={'name': 'done'}))
        self.delete = self.enterContext(patch('dev._delete_pr_tag'))
        self.output = self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.errors = self.enterContext(patch('sys.stderr', new_callable=StringIO))

    @staticmethod
    def _args(**kwargs):
        return argparse.Namespace(**dict(
            {'id': 42, 'repo': None, 'branch': None, 'json': True,
             'add': None, 'remove': None, 'expect': None}, **kwargs))

    def test_list_is_read_only(self):
        self.assertEqual(dev.cmd_pr_tag(self._args()), 0)
        self.assertEqual(json.loads(self.output.getvalue()), ['feature', 'working'])
        self.post.assert_not_called()
        self.delete.assert_not_called()

    def test_transition_preserves_unrelated_tags_and_verifies_result(self):
        self.names.side_effect = [
            {'working', 'feature'}, {'working', 'done', 'feature'}, {'done', 'feature'}]
        self.assertEqual(dev.cmd_pr_tag(self._args(add='done', remove='working', expect='working')), 0)
        self.assertEqual(self.post.call_args.args[1], {'name': 'done'})
        self.assertIn('/labels/working?', self.delete.call_args.args[0])
        self.assertEqual(json.loads(self.output.getvalue()), ['done', 'feature'])
        self.assertEqual(self.names.call_count, 3)

    def test_missing_expected_tag_or_failed_read_prevents_writes(self):
        for failure in (False, True):
            with self.subTest(failure=failure):
                self.names.return_value = {'stop', 'feature'}
                self.names.side_effect = ValueError('offline') if failure else None
                self.assertEqual(dev.cmd_pr_tag(
                    self._args(add='done', remove='working', expect='working')), 1)
        self.post.assert_not_called()
        self.delete.assert_not_called()
        self.assertEqual(self.output.getvalue(), '')

    def test_manual_removal_during_transition_stops_further_writes(self):
        for observed in ({'stop', 'feature', 'done'}, {'working', 'stop', 'feature', 'done'}):
            with self.subTest(observed=observed):
                self.names.side_effect = [{'working', 'feature'}, observed]
                self.assertEqual(dev.cmd_pr_tag(self._args(
                    add='done', remove='working', expect='working')), 1)
        self.delete.assert_not_called()
        self.assertIn('changed; stopping', self.errors.getvalue())

    def test_idempotent_update_and_encoded_removal(self):
        self.assertEqual(dev.cmd_pr_tag(self._args(add='feature', remove='absent')), 0)
        self.post.assert_not_called()
        self.delete.assert_not_called()
        self.names.side_effect = [{'topic / ready'}, set()]
        self.assertEqual(dev.cmd_pr_tag(self._args(remove='topic / ready')), 0)
        self.assertIn('/labels/topic%20%2F%20ready?', self.delete.call_args.args[0])

    def test_failed_post_and_unverified_result_fail(self):
        self.post.return_value = None
        self.assertEqual(dev.cmd_pr_tag(self._args(add='done')), 1)
        self.post.return_value = {'name': 'done'}
        self.assertEqual(dev.cmd_pr_tag(self._args(add='done')), 1)
        self.assertEqual(self.output.getvalue(), '')

    def test_invalid_arguments_do_not_mutate(self):
        for kwargs in ({'add': ' '}, {'add': 'x', 'remove': 'x'}):
            self.assertEqual(dev.cmd_pr_tag(self._args(**kwargs)), 1)
        self.names.assert_not_called()
        self.post.assert_not_called()
        self.delete.assert_not_called()


class TestCmdPrShow(unittest.TestCase):
    PR = {'pullRequestId': 42, 'repository': {'name': 'my repo'}, 'title': 'Fix it', 'status': 'active',
          'isDraft': True, 'sourceRefName': 'refs/heads/user/a/fix', 'targetRefName': 'refs/heads/main',
          'lastMergeSourceCommit': {'commitId': 'a' * 40}, 'lastMergeTargetCommit': {'commitId': 'b' * 40},
          'lastMergeCommit': {'commitId': 'c' * 40}, 'mergeStatus': 'succeeded',
          'createdBy': {'displayName': 'Alfa'}, 'creationDate': '2026-12-14T10:00:00Z',
          'reviewers': [{'displayName': 'Gamma', 'vote': 10, 'isRequired': True}, {'displayName': 'Beta', 'vote': 0}],
          'workItemRefs': [{'id': '123'}, {'id': '456'}]}

    def setUp(self):
        self.ctx = self.enterContext(patch('dev._resolve_pr_context', return_value=(
            'contoso', 'Platform', 'my repo', 'fix', 42, 'az', None)))
        self.request = self.enterContext(patch('dev._ado_request', return_value=dict(self.PR)))
        self.tags = self.enterContext(patch('dev._pr_tag_names', return_value={'working', 'reviewed'}))
        self.threads = self.enterContext(patch('dev._fetch_pr_threads', return_value=[]))
        self.output = self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.errors = self.enterContext(patch('sys.stderr', new_callable=StringIO))

    def _args(self, json_output=False):
        return argparse.Namespace(id=42, repo=None, branch=None, json=json_output)

    def test_json_has_the_live_revision_merge_reviewers_labels_and_work_items(self):
        self.assertEqual(dev.cmd_pr_show(self._args(json_output=True)), 0)
        method, url = self.request.call_args.args
        self.assertEqual(method, 'GET')
        self.assertIn('/repositories/my%20repo/pullrequests/42?includeWorkItemRefs=true', url)
        self.assertIn('/repositories/my%20repo/pullrequests/42/labels?', self.tags.call_args.args[0])
        shown = json.loads(self.output.getvalue())
        self.assertEqual({key: shown[key] for key in ('draft', 'sourceCommit', 'mergeStatus', 'labels', 'workItems')},
                         {'draft': True, 'sourceCommit': 'a' * 40, 'mergeStatus': 'succeeded', 'labels': ['reviewed', 'working'],
                          'workItems': [123, 456]})
        self.assertEqual(shown['reviewers'], [{'name': 'Gamma', 'required': True, 'vote': 'approved'},
                                              {'name': 'Beta', 'required': False, 'vote': 'no vote'}])
        self.assertEqual(shown['url'], 'https://dev.azure.com/contoso/Platform/_git/my%20repo/pullrequest/42')

    def test_text_names_the_state_and_short_revisions(self):
        self.assertEqual(dev.cmd_pr_show(self._args()), 0)
        lines = self.output.getvalue().splitlines()
        self.assertEqual(lines[0], 'PR 42 [draft] Fix it')
        self.assertEqual(lines[1], '  my repo: refs/heads/user/a/fix @ aaaaaaaa -> refs/heads/main @ bbbbbbbb')
        self.assertEqual(lines[5], '  reviewers: Gamma (approved, required); Beta (no vote)')

    def test_a_failed_or_mismatched_read_prints_nothing_and_fails(self):
        for response in (OSError('timed out'), dev.AdoError('ADO GET failed (404): gone', 404),
                         {**self.PR, 'pullRequestId': 7}, {'pullRequestId': 42}):
            with self.subTest(response=response):
                self.request.side_effect = response if isinstance(response, Exception) else None
                self.request.return_value = response
                self.assertEqual(dev.cmd_pr_show(self._args(json_output=True)), 1)
        # Unreadable tags are unknown, not "no tags".
        self.request.side_effect, self.request.return_value = None, dict(self.PR)
        self.tags.side_effect = ValueError('Failed to fetch PR tags')
        self.assertEqual(dev.cmd_pr_show(self._args(json_output=True)), 1)
        self.assertEqual(self.output.getvalue(), '')
        self.assertIn('Cannot read PR !42', self.errors.getvalue())


class TestPrPolicyQueue(unittest.TestCase):

    def setUp(self):
        self.pr = {'repository': {'project': {'id': 'project-id'}}}
        self.enterContext(patch('dev._resolve_pr_context', return_value=(
            'contoso', 'Platform', 'repo', 'feature', 42, 'az', None)))
        self.config = self.enterContext(patch('dev.load_config', return_value={}))
        self.fetch = self.enterContext(patch('dev._fetch_pr_policy_evaluations', return_value=[]))
        self.output = self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.errors = self.enterContext(patch('sys.stderr', new_callable=StringIO))
        self.request = self.enterContext(patch('dev._ado_request', return_value={
            'status': 'queued', 'context': {'buildId': 900}}))

    _policy = staticmethod(TestCmdPrPolicy._policy)

    def _build(self, definition, status='approved', name=None, **context):
        record = self._policy(definition, status, buildDefinitionId=definition,
                              **({'displayName': name} if name else {}))
        record['configuration']['type'] = {'displayName': 'Build'}
        record['context'] = {'buildId': definition + 100, **context}
        return record

    def queue(self, *selectors):
        return dev.cmd_pr_policy(argparse.Namespace(id=42, repo=None, branch=None, resolved_pr=self.pr,
                                                    json=False, queue=list(selectors)))

    def queued(self):
        return [call.args[1].split('/evaluations/')[1].split('?')[0] for call in self.request.call_args_list
                if call.args[0] == 'PATCH']

    def test_queues_only_build_policies_that_need_a_run_and_holds_configured_ones(self):
        self.config.return_value = {'pr': {'policyQueueHold': [198012]}}
        status = self._policy(9, 'rejected')
        status['configuration']['type'] = {'displayName': 'Status'}
        never_run = self._build(4, 'queued')
        never_run['context'] = {}
        self.fetch.return_value = [
            self._build(1, 'rejected', 'Validation'), self._build(2, isExpired=True),
            self._build(3, buildIsNotCurrent=True), never_run,
            self._build(5, 'running'), self._build(6), status, self._build(198012, 'rejected'),
        ]
        self.assertEqual(self.queue(), 0)
        # A pass that is only not current is still accepted, so a bare --queue leaves it.
        self.assertEqual(self.queued(), ['evaluation-1', 'evaluation-2', 'evaluation-4'])
        self.assertEqual(self.request.call_args.args[0], 'PATCH')
        self.assertIn('Queued Validation (definition 1): https://dev.azure.com/contoso/Platform/_build/results'
                      '?buildId=900', self.output.getvalue())
        self.assertIn('Held: Build (definition 198012)', self.output.getvalue())

    def test_bare_queue_skips_optional_builds_that_a_selector_can_still_pick(self):
        optional = self._build(86064, 'rejected', 'Integration Tests')
        optional['configuration']['isBlocking'] = False
        self.fetch.return_value = [self._build(1, 'rejected', 'Validation'), optional, self._build(2, name='Lint')]
        self.assertEqual(self.queue(), 0)
        self.assertEqual(self.queued(), ['evaluation-1'])
        self.request.reset_mock()
        self.assertEqual(self.queue('86064', 'Lint'), 0)
        self.assertEqual(self.queued(), ['evaluation-86064'])
        self.assertIn('Current, still accepted, or running: Lint (definition 2)', self.output.getvalue())

    def test_a_selector_refreshes_a_pass_that_is_only_not_current(self):
        self.fetch.return_value = [self._build(1, name='Validation', buildIsNotCurrent=True), self._build(2, name='Lint')]
        self.assertEqual(self.queue('Validation', 'Lint'), 0)
        self.assertEqual(self.queued(), ['evaluation-1'])
        self.assertIn('Current, still accepted, or running: Lint (definition 2)', self.output.getvalue())

    def test_a_capacity_limit_holds_a_definition_while_enough_runs_are_active_even_when_selected(self):
        self.config.return_value = {'pr': {'policyQueueLimit': {'35537': 3}}}
        self.fetch.return_value = [self._build(35537, 'rejected', 'Integration Pump Validation'),
                                   self._build(58946, 'rejected', 'pr_checks')]
        active = {'count': 3}

        def request(method, url, body=None, **_):
            if method == 'GET':
                self.assertIn('/_apis/build/builds?definitions=35537&statusFilter=inProgress,notStarted', url)
                return {'value': [{'id': 167000 + run} for run in range(active['count'])]}
            return {'status': 'queued', 'context': {'buildId': 900}}
        self.request.side_effect = request
        for selectors in ((), ('35537',)):
            with self.subTest(selectors=selectors):
                self.request.reset_mock()
                self.assertEqual(self.queue(*selectors), 0)
                self.assertNotIn('evaluation-35537', self.queued())
        self.assertIn('Held: Integration Pump Validation (definition 35537): 3 of 3 concurrent runs active '
                      '(167000, 167001, 167002); queue again when one finishes', self.output.getvalue())
        self.assertNotIn('No selected build policy needs a run', self.output.getvalue())
        # A second evaluation of the same definition counts the run this invocation just queued.
        second = self._build(35537, 'rejected', 'Integration Pump Validation')
        second['evaluationId'] = 'evaluation-second'
        self.fetch.return_value.append(second)
        active['count'] = 2
        self.request.reset_mock()
        self.assertEqual(self.queue(), 0)
        self.assertEqual(self.queued(), ['evaluation-35537', 'evaluation-58946'])
        self.assertIn('3 of 3 concurrent runs active (167000, 167001, 900)', self.output.getvalue())

    def test_an_unreadable_capacity_count_queues_nothing_for_that_definition(self):
        self.config.return_value = {'pr': {'policyQueueLimit': {'35537': 3}}}
        self.fetch.return_value = [self._build(35537, 'rejected', 'Integration Pump Validation')]
        self.request.side_effect = lambda method, *_, **__: (_ for _ in ()).throw(OSError('timed out')) \
            if method == 'GET' else {'status': 'queued'}
        self.assertEqual(self.queue(), 1)
        self.assertEqual(self.queued(), [])
        self.assertIn('Held: Integration Pump Validation (definition 35537); could not read active runs: timed out',
                      self.errors.getvalue())
        self.config.return_value = {'pr': {'policyQueueLimit': {'35537': 0}}}
        self.assertEqual(self.queue(), 1)
        self.assertIn('pr.policyQueueLimit must map', self.errors.getvalue())

    def test_selectors_pick_by_definition_or_name_and_release_a_held_policy_only_when_exact(self):
        self.config.return_value = {'pr': {'policyQueueHold': [198012]}}
        self.fetch.return_value = [self._build(35537, 'rejected', 'Integration Pump Validation'),
                                   self._build(58946, 'rejected', 'pr_checks - PR validation'),
                                   self._build(198012, 'rejected')]
        self.assertEqual(self.queue('integration*', '*'), 0)
        self.assertEqual(self.queued(), ['evaluation-35537', 'evaluation-58946'])
        self.request.reset_mock()
        self.assertEqual(self.queue('198012'), 0)
        self.assertEqual(self.queued(), ['evaluation-198012'])

    def test_failed_requests_return_nonzero_and_say_whether_a_run_may_have_started(self):
        self.fetch.return_value = [self._build(1, 'rejected', 'A'), self._build(2, 'rejected', 'B')]
        self.request.side_effect = [dev.AdoError('ADO PATCH failed (403)', 403), OSError('timed out')]
        self.assertEqual(self.queue(), 1)
        self.assertIn('A (definition 1) was rejected', self.errors.getvalue())
        self.assertIn('B (definition 2) failed; it may still have started', self.errors.getvalue())

    def test_json_and_queue_are_exclusive_before_any_read(self):
        args = argparse.Namespace(id=42, repo=None, branch=None, resolved_pr=self.pr, json=True, queue=[])
        self.assertEqual(dev.cmd_pr_policy(args), 1)
        self.fetch.assert_not_called()
        self.request.assert_not_called()


class TestPrPolicyAndTagWiring(unittest.TestCase):

    def test_pr_list_accepts_project_and_json_without_a_pr_id(self):
        with patch('sys.argv', ['dev', 'pr', 'list', '--project', 'contoso/Platform', '--json']), \
                patch('dev.trust_claude_workspace'), patch('dev.get_base_path', return_value='.'), \
                patch('dev.cmd_pr_list', return_value=7) as dispatch:
            self.assertEqual(dev.main(), 7)
        self.assertEqual(dispatch.call_args.args[0].project, 'contoso/Platform')
        self.assertTrue(dispatch.call_args.args[0].json)

    def test_cli_dispatch_and_flags(self):
        for command, flags, handler in (
                ('policy', ['--json'], 'cmd_pr_policy'),
                ('show', ['--json'], 'cmd_pr_show'),
                ('stack', ['--json'], 'cmd_pr_stack'),
                ('tag', ['--json', '--add', 'done', '--remove', 'working', '--expect', 'working'],
                 'cmd_pr_tag')):
            with self.subTest(command=command), \
                    patch('sys.argv', ['dev', 'pr', command, '--id', '42', *flags]), \
                    patch('dev.trust_claude_workspace'), patch('dev.get_base_path', return_value='.'), \
                    patch(f'dev.{handler}', return_value=7) as dispatch:
                self.assertEqual(dev.main(), 7)
                self.assertEqual(dispatch.call_args.args[0].id, 42)
                self.assertTrue(dispatch.call_args.args[0].json)

    def test_native_base_pr_create_flag_reaches_handler(self):
        with patch('sys.argv', ['dev', 'pr', 'create', '--base-pr', '42', '--title', 'Next layer']), \
                patch('dev.trust_claude_workspace'), patch('dev.get_base_path', return_value='.'), \
                patch('dev.cmd_pr_create', return_value=7) as dispatch:
            self.assertEqual(dev.main(), 7)
        self.assertEqual(dispatch.call_args.args[0].base_pr, 42)
        self.assertIs(dispatch.call_args.args[0].draft, True)


class TestPrCommentHashes(unittest.TestCase):

    def setUp(self):
        self.ctx = self.enterContext(patch('dev._resolve_pr_context', return_value=(
            'contoso', 'Platform', 'repo', 'feature', 42, 'az', None)))
        self.fetch = self.enterContext(patch('dev._fetch_pr_threads'))
        self.post = self.enterContext(patch('dev._post_pr_comment'))
        self.record = self.enterContext(patch('dev._record_pr_comment_snapshot'))
        self.output = self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.errors = self.enterContext(patch('sys.stderr', new_callable=StringIO))
        self.thread = {
            'id': 100, 'status': 'active', 'threadContext': {'filePath': '/src/a.py'},
            'comments': [{'id': 1, 'content': 'Original feedback', 'author': {'displayName': 'Reviewer'}}],
        }

    @staticmethod
    def _args(**kwargs):
        return argparse.Namespace(**dict({'id': 42, 'repo': None, 'branch': None, 'hash': True}, **kwargs))

    def _scan(self, threads):
        self.fetch.return_value = threads
        self.output.seek(0)
        self.output.truncate()
        self.assertEqual(dev.cmd_pr_comments(self._args()), 0)
        lines = self.output.getvalue().splitlines()
        for line in lines:
            self.assertRegex(line, r'^\d+/\d+ [0-9a-f]{64}$')
        return dict(line.split() for line in lines)

    def test_canonical_json_and_row_order_are_stable(self):
        other = {'id': 200, 'status': 'active',
                 'comments': [{'id': 2, 'content': 'Second'}, {'id': 1, 'content': 'First'}]}
        baseline = self._scan([other, self.thread])
        self.assertEqual(list(baseline), ['100/1', '200/1', '200/2'])
        reordered = dict(reversed(list(self.thread.items())))
        reordered['comments'] = [dict(reversed(list(self.thread['comments'][0].items())))]
        other['comments'].reverse()
        self.assertEqual(self._scan([reordered, other]), baseline)
        self.assertNotIn('Original feedback', self.output.getvalue())

    def test_json_edits_and_thread_context_changes_invalidate_hash(self):
        baseline = self._scan([self.thread])
        changed = json.loads(json.dumps(self.thread))
        changed['comments'][0]['content'] = 'Updated feedback'
        self.assertNotEqual(self._scan([changed]), baseline)
        changed = json.loads(json.dumps(self.thread))
        changed['threadContext']['filePath'] = '/src/b.py'
        self.assertNotEqual(self._scan([changed]), baseline)
        changed = json.loads(json.dumps(self.thread))
        changed['status'] = 'pending'
        self.assertNotEqual(self._scan([changed]), baseline)

    def test_each_scan_refetches_and_detects_deletion_resolution_and_reopening(self):
        self.thread['comments'].append({'id': 2, 'content': 'A new reply'})
        self.assertEqual(set(self._scan([self.thread])), {'100/1', '100/2'})
        self.thread['comments'][1]['isDeleted'] = True
        self.assertEqual(set(self._scan([self.thread])), {'100/1'})
        self.thread['status'] = 'fixed'
        self.assertEqual(self._scan([self.thread]), {})
        self.thread['status'] = 'active'
        self.assertEqual(set(self._scan([self.thread])), {'100/1'})
        self.thread['isDeleted'] = True
        self.assertEqual(self._scan([self.thread]), {})
        self.assertEqual(self.fetch.call_count, 5)
        self.post.assert_not_called()

    def test_resolved_and_activity_threads_are_omitted_but_bot_comments_remain(self):
        hidden = []
        for status in ('fixed', 'wontFix', 'closed', 'byDesign'):
            thread = json.loads(json.dumps(self.thread))
            thread['status'] = status
            hidden.append(thread)
        activity = json.loads(json.dumps(self.thread))
        activity['properties'] = {'CodeReviewThreadType': {}}
        self.thread['comments'][0]['commentType'] = 'system'
        self.assertEqual(set(self._scan([*hidden, activity, self.thread])), {'100/1'})

    def test_deleted_comment_content_is_not_displayed_in_normal_mode(self):
        self.thread['comments'].append({'id': 2, 'content': 'Deleted feedback', 'isDeleted': True})
        self.fetch.return_value = [self.thread]
        self.assertEqual(dev.cmd_pr_comments(self._args(hash=False)), 0)
        self.assertIn('Original feedback', self.output.getvalue())
        self.assertNotIn('Deleted feedback', self.output.getvalue())

    def test_hash_mode_rejects_posting_options_without_writes(self):
        for options in ({'message': ['reply']}, {'reply': 100}, {'resolve': True},
                        {'file': '/src/a.py'}, {'line': 1}, {'parent': 2}):
            with self.subTest(options=options):
                self.assertEqual(dev.cmd_pr_comments(self._args(**options)), 1)
        self.ctx.assert_not_called()
        self.post.assert_not_called()
        self.assertEqual(self.output.getvalue(), '')

    def test_failed_or_invalid_fetch_does_not_print_a_snapshot(self):
        self.fetch.return_value = None
        self.assertEqual(dev.cmd_pr_comments(self._args()), 1)
        self.fetch.return_value = [self.thread, {'comments': [{'content': 'Missing IDs'}]}]
        self.assertEqual(dev.cmd_pr_comments(self._args()), 1)
        self.assertEqual(self.output.getvalue(), '')
        self.assertIn('Cannot hash', self.errors.getvalue())

    def test_malformed_api_response_is_not_an_empty_snapshot(self):
        for response in (None, {}, [], {'value': None}, {'value': [None]}):
            with self.subTest(response=response), patch('dev._ado_get_json', return_value=response):
                self.assertIsNone(self._real_fetch('contoso', 'Platform', 'repo', 42))
        with patch('dev._ado_get_json', return_value={'value': []}):
            self.assertEqual(self._real_fetch('contoso', 'Platform', 'repo', 42), [])

    _real_fetch = staticmethod(dev._fetch_pr_threads)

    def _json(self, threads, **options):
        self.fetch.return_value = threads
        self.output.seek(0)
        self.output.truncate()
        self.assertEqual(dev.cmd_pr_comments(self._args(hash=False, json=True, **options)), 0)
        return json.loads(self.output.getvalue())

    def test_json_lists_threads_with_the_hash_mode_digests(self):
        self.thread['threadContext']['rightFileStart'] = {'line': 7}
        self.thread['comments'].append({'id': 2, 'parentCommentId': 1, 'content': 'Fixed', 'commentType': 'text'})
        resolved = {'id': 200, 'status': 'fixed', 'comments': [{'id': 1, 'content': 'Done'}]}
        hashes = self._scan([self.thread, resolved])
        rows = self._json([self.thread, resolved])
        self.assertEqual([(row['id'], row['status'], row['resolved'], row['file'], row['line']) for row in rows],
                         [(100, 'active', False, '/src/a.py', 7), (200, 'fixed', True, None, None)])
        self.assertEqual([(c['id'], c['parentId'], c['author'], c['content']) for c in rows[0]['comments']],
                         [(1, None, 'Reviewer', 'Original feedback'), (2, 1, None, 'Fixed')])
        self.assertEqual({f"100/{c['id']}": c['hash'] for c in rows[0]['comments']}, hashes)
        self.assertEqual([row['id'] for row in self._json([self.thread, resolved], active=True)], [100])

    def test_json_rejects_hash_history_and_posting_without_reading(self):
        for options in ({'hash': True}, {'hash': False, 'history': True},
                        {'hash': False, 'message': ['reply']}, {'hash': False, 'reply': 100}):
            with self.subTest(options=options):
                self.assertEqual(dev.cmd_pr_comments(self._args(**{'json': True, **options})), 1)
        self.ctx.assert_not_called()
        self.fetch.assert_not_called()
        self.post.assert_not_called()

    def test_cli_hash_flag(self):
        with patch('sys.argv', ['dev', 'pr', 'comments', '--id', '42', '--hash']), \
                patch('dev.trust_claude_workspace'), patch('dev.get_base_path', return_value='.'), \
                patch('dev.cmd_pr_comments', return_value=0) as command:
            self.assertEqual(dev.main(), 0)
            self.assertTrue(command.call_args.args[0].hash)


class TestPrCommentHistory(unittest.TestCase):

    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch('dev.DEV_TEMP_DIR', Path(self.directory)))
        self.enterContext(patch.dict(os.environ, {'COPILOT_AGENT_SESSION_ID': 'owning-session'}))
        self.ctx = ('contoso', 'Platform', 'repo', 'feature', 42, 'az', None)
        self.enterContext(patch('dev._resolve_pr_context', return_value=self.ctx))
        self.pr = self.enterContext(patch('dev._fetch_pr', return_value={
            'lastMergeSourceCommit': {'commitId': 'source-sha'}}))
        self.fetch = self.enterContext(patch('dev._fetch_pr_threads', return_value=[{
            'id': 100, 'status': 'active',
            'comments': [{'id': 1, 'content': 'Do not store this body'}],
        }]))
        self.output = self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.errors = self.enterContext(patch('sys.stderr', new_callable=StringIO))
        self.path = dev._pr_comment_history_path(self.ctx)

    @staticmethod
    def _args(**kwargs):
        return argparse.Namespace(**dict({'id': 42, 'repo': None, 'branch': None}, **kwargs))

    def test_all_read_modes_record_commit_hashes_and_automatic_session_without_bodies(self):
        for flags in ({}, {'active': True}, {'hash': True}):
            self.assertEqual(dev.cmd_pr_comments(self._args(**flags)), 0)
        entries = json.loads(self.path.read_text(encoding='utf-8'))
        self.assertEqual(len(entries), 3)
        for entry in entries:
            self.assertEqual(entry['commit'], 'source-sha')
            self.assertEqual(entry['sessionId'], 'owning-session')
            self.assertEqual(set(entry['hashes']), {'100/1'})
            self.assertEqual(datetime.fromisoformat(entry['timestamp']).utcoffset().total_seconds(), 0)
            self.assertNotIn('wip', entry)
        self.assertNotIn('Do not store this body', self.path.read_text(encoding='utf-8'))

    def test_history_defaults_to_last_ten_and_does_not_fetch_or_record(self):
        for number in range(12):
            self.pr.return_value = {'lastMergeSourceCommit': {'commitId': f'commit-{number}'}}
            self.assertEqual(dev.cmd_pr_comments(self._args(hash=True)), 0)
        saved = self.path.read_bytes()
        self.fetch.reset_mock()
        self.pr.reset_mock()
        for limit, expected_count in ((None, 10), (2, 2)):
            self.output.seek(0)
            self.output.truncate()
            self.assertEqual(dev.cmd_pr_comments(self._args(history=True, last=limit)), 0)
            headings = [line for line in self.output.getvalue().splitlines() if ' commit ' in line]
            self.assertEqual(len(headings), expected_count)
            self.assertIn('commit commit-11 session owning-session', headings[0])
            self.assertIn(f'commit commit-{12 - expected_count} ', headings[-1])
            self.assertIn('  100/1 ', self.output.getvalue())
        self.assertEqual(self.path.read_bytes(), saved)
        self.fetch.assert_not_called()
        self.pr.assert_not_called()

    def test_retains_exactly_the_latest_thousand_entries(self):
        self.assertEqual(dev.cmd_pr_comments(self._args(hash=True)), 0)
        template = json.loads(self.path.read_text(encoding='utf-8'))[0]
        self.path.write_text(json.dumps([
            dict(template, commit=f'old-{index}') for index in range(1000)]), encoding='utf-8')
        self.assertEqual(dev.cmd_pr_comments(self._args(hash=True)), 0)
        entries = json.loads(self.path.read_text(encoding='utf-8'))
        self.assertEqual(len(entries), 1000)
        self.assertEqual(entries[0]['commit'], 'old-1')
        self.assertEqual(entries[-1]['commit'], 'source-sha')

    def test_concurrent_writers_preserve_both_entries(self):
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(dev._record_pr_comment_snapshot, self.ctx, self._args(),
                                   [(100, index, str(index) * 64)]) for index in (1, 2)]
            for future in futures:
                future.result()
        entries = json.loads(self.path.read_text(encoding='utf-8'))
        self.assertEqual(len(entries), 2)
        self.assertEqual({key for entry in entries for key in entry['hashes']}, {'100/1', '100/2'})

    def test_absent_session_is_not_guessed_and_pr_histories_are_separate(self):
        with patch.dict(os.environ, {'COPILOT_AGENT_SESSION_ID': ''}):
            self.assertEqual(dev.cmd_pr_comments(self._args(hash=True)), 0)
        self.assertIsNone(json.loads(self.path.read_text(encoding='utf-8'))[0]['sessionId'])
        other = (*self.ctx[:4], 43, *self.ctx[5:])
        self.assertNotEqual(dev._pr_comment_history_path(other), self.path)
        self.assertEqual(dev._read_pr_comment_history(dev._pr_comment_history_path(other)), [])

    def test_failed_fetch_or_write_does_not_replace_existing_history(self):
        self.assertEqual(dev.cmd_pr_comments(self._args(hash=True)), 0)
        saved = self.path.read_bytes()
        self.output.seek(0)
        self.output.truncate()
        with patch('dev._fetch_pr_threads', return_value=None):
            self.assertEqual(dev.cmd_pr_comments(self._args(hash=True)), 1)
        with patch('dev._fetch_pr', return_value=None):
            self.assertEqual(dev.cmd_pr_comments(self._args(hash=True)), 1)
        with patch.object(Path, 'replace', side_effect=OSError('disk unavailable')):
            self.assertEqual(dev.cmd_pr_comments(self._args(hash=True)), 1)
        self.assertEqual(self.path.read_bytes(), saved)
        self.assertEqual(list(self.path.parent.glob('*.tmp')), [])
        self.assertEqual(self.output.getvalue(), '')

    def test_corrupt_history_is_reported_not_silently_reset(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text('broken json', encoding='utf-8')
        self.assertEqual(dev.cmd_pr_comments(self._args(history=True)), 1)
        self.assertEqual(dev.cmd_pr_comments(self._args(hash=True)), 1)
        self.assertEqual(self.path.read_text(encoding='utf-8'), 'broken json')

    def test_invalid_history_flags_and_posting_do_not_create_entries(self):
        for flags in ({'last': 1}, {'history': True, 'last': 0}, {'history': True, 'last': -1},
                      {'history': True, 'hash': True}, {'history': True, 'active': True},
                      {'history': True, 'message': ['write']}):
            self.assertEqual(dev.cmd_pr_comments(self._args(**flags)), 1)
        self.fetch.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_history_flags_parse(self):
        with patch('sys.argv', ['dev', 'pr', 'comments', '--id', '42', '--history', '--last', '2']), \
                patch('dev.trust_claude_workspace'), patch('dev.get_base_path', return_value='.'), \
                patch('dev.cmd_pr_comments', return_value=0) as command:
            self.assertEqual(dev.main(), 0)
            self.assertTrue(command.call_args.args[0].history)
            self.assertEqual(command.call_args.args[0].last, 2)


class TestCmdPrComments(unittest.TestCase):

    def setUp(self):
        self.enterContext(patch('dev._record_pr_comment_snapshot'))

    def _make_args(self, **kwargs):
        defaults = dict(repo=None, branch=None, id=None)
        defaults.update(kwargs)
        return argparse.Namespace(**defaults)

    @patch('dev._resolve_pr_context')
    def test_returns_error_when_no_context(self, mock_ctx):
        mock_ctx.return_value = None
        rc = dev.cmd_pr_comments(self._make_args())
        self.assertEqual(rc, 1)

    @patch('dev._resolve_pr_context')
    def test_no_pr_id_returns_error(self, mock_ctx):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', None, 'az', None)
        rc = dev.cmd_pr_comments(self._make_args())
        self.assertEqual(rc, 1)

    @patch('dev._fetch_pr_threads', return_value=None)
    @patch('dev._resolve_pr_context')
    def test_fetch_failure_returns_error(self, mock_ctx, mock_threads):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        rc = dev.cmd_pr_comments(self._make_args())
        self.assertEqual(rc, 1)

    @patch('dev._fetch_pr_threads', return_value=[])
    @patch('dev._resolve_pr_context')
    def test_no_active_threads_returns_ok(self, mock_ctx, mock_threads):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        from io import StringIO
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev.cmd_pr_comments(self._make_args())
        self.assertEqual(rc, 0)
        self.assertIn('no human or bot comment threads', buf.getvalue())

    @patch('dev._fetch_pr_threads')
    @patch('dev._resolve_pr_context')
    def test_active_threads_include_ids(self, mock_ctx, mock_threads):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        mock_threads.return_value = [
            {
                'id': 100,
                'status': 'active',
                'threadContext': {
                    'filePath': '/src/foo.py',
                    'rightFileStart': {'line': 42, 'offset': 1},
                },
                'comments': [
                    {
                        'id': 1,
                        'commentType': 'text',
                        'author': {'displayName': 'Alice'},
                        'publishedDate': '2026-06-04T12:34:56.789Z',
                        'content': 'Nit: rename this var',
                    },
                    {
                        'id': 2,
                        'parentCommentId': 1,
                        'commentType': 'text',
                        'author': {'displayName': 'Bob'},
                        'publishedDate': '2026-06-04T13:00:00.000Z',
                        'content': 'Agreed',
                    },
                ],
            },
            {
                'id': 200,
                'status': 'fixed',
                'comments': [{'id': 9, 'commentType': 'text', 'content': 'old'}],
            },
            {
                'id': 300,
                'status': 'active',
                'properties': {'CodeReviewThreadType': {'$value': 'VoteUpdate'}},
                'comments': [{
                    'id': 10,
                    'commentType': 'system',
                    'author': {'displayName': 'System'},
                    'publishedDate': '2026-06-04T14:00:00Z',
                    'content': 'voted',
                }],
            },
            {
                'id': 350,
                'status': 'fixed',
                'comments': [{
                    'id': 11,
                    'commentType': 'system',
                    'author': {'displayName': 'GitOps (Git LowPriv)'},
                    'publishedDate': '2026-06-04T14:30:00Z',
                    'content': 'PR Assistant bot finding',
                }],
            },
            {
                'id': 400,
                'comments': [{
                    'id': 1,
                    'commentType': 'text',
                    'author': {'displayName': 'Carol'},
                    'publishedDate': '2026-06-04T15:00:00Z',
                    'content': 'No status thread',
                }],
            },
            {
                'id': 500,
                'status': 'byDesign',
                'comments': [{'id': 1, 'commentType': 'text', 'content': 'wontfix'}],
            },
            {
                'id': 600,
                'status': 'active',
                'isDeleted': True,
                'comments': [{'id': 1, 'commentType': 'text', 'content': 'deleted'}],
            },
        ]
        from io import StringIO
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev.cmd_pr_comments(self._make_args())
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn('PR !42', out)
        self.assertIn('thread 100', out)
        self.assertIn('#1', out)
        self.assertIn('#2', out)
        self.assertIn('reply to #1', out)
        self.assertIn('/src/foo.py:42', out)
        self.assertIn('Alice', out)
        self.assertIn('Bob', out)
        self.assertIn('Nit: rename this var', out)
        # Resolved threads (human/bot) are now shown and labelled resolved
        self.assertIn('thread 200', out)
        self.assertIn('old', out)
        self.assertIn('thread 500', out)
        self.assertIn('wontfix', out)
        self.assertIn('resolved', out)
        # Threads with null/missing status are treated as open
        self.assertIn('thread 400', out)
        self.assertIn('No status thread', out)
        # ADO system-activity threads (CodeReviewThreadType) are hidden as noise
        self.assertNotIn('thread 300', out)
        self.assertNotIn('voted', out)
        # Bot review comments are shown even when commentType is 'system'
        self.assertIn('thread 350', out)
        self.assertIn('PR Assistant bot finding', out)
        # Deleted threads are hidden
        self.assertNotIn('thread 600', out)
        self.assertNotIn('deleted', out)

    @patch('dev._fetch_pr_threads')
    @patch('dev._resolve_pr_context')
    def test_active_flag_hides_resolved_threads(self, mock_ctx, mock_threads):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        mock_threads.return_value = [
            {
                'id': 100,
                'status': 'active',
                'comments': [{
                    'id': 1, 'commentType': 'text',
                    'author': {'displayName': 'Alice'},
                    'publishedDate': '2026-06-04T12:00:00Z',
                    'content': 'still open',
                }],
            },
            {
                'id': 200,
                'status': 'fixed',
                'comments': [{
                    'id': 2, 'commentType': 'text',
                    'author': {'displayName': 'Bob'},
                    'publishedDate': '2026-06-04T13:00:00Z',
                    'content': 'already fixed',
                }],
            },
            {
                'id': 500,
                'status': 'byDesign',
                'comments': [{
                    'id': 3, 'commentType': 'text',
                    'author': {'displayName': 'Carol'},
                    'publishedDate': '2026-06-04T14:00:00Z',
                    'content': 'by design',
                }],
            },
        ]
        from io import StringIO
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev.cmd_pr_comments(self._make_args(active=True))
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        # Active thread is shown
        self.assertIn('thread 100', out)
        self.assertIn('still open', out)
        # Resolved threads are hidden with --active
        self.assertNotIn('thread 200', out)
        self.assertNotIn('already fixed', out)
        self.assertNotIn('thread 500', out)
        self.assertNotIn('by design', out)

    @patch('dev._fetch_pr_threads')
    @patch('dev._resolve_pr_context')
    def test_active_flag_no_active_threads_message(self, mock_ctx, mock_threads):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        mock_threads.return_value = [{
            'id': 200,
            'status': 'fixed',
            'comments': [{
                'id': 2, 'commentType': 'text',
                'author': {'displayName': 'Bob'},
                'publishedDate': '2026-06-04T13:00:00Z',
                'content': 'already fixed',
            }],
        }]
        from io import StringIO
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev.cmd_pr_comments(self._make_args(active=True))
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn('no active (unresolved) comment threads', out)

    @patch('dev._fetch_pr_threads')
    @patch('dev._resolve_pr_context')
    def test_pr_level_thread_no_file(self, mock_ctx, mock_threads):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        mock_threads.return_value = [{
            'id': 500,
            'status': 'active',
            'comments': [{
                'id': 7,
                'commentType': 'text',
                'author': {'displayName': 'BuildBot'},
                'publishedDate': '2026-01-01T00:00:00Z',
                'content': 'Build failed.',
            }],
        }]
        from io import StringIO
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev.cmd_pr_comments(self._make_args())
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn('PR-level', out)
        self.assertIn('thread 500', out)
        self.assertIn('#7', out)
        self.assertIn('BuildBot', out)
        self.assertIn('Build failed.', out)

    @patch('dev._fetch_pr_threads')
    @patch('dev._resolve_pr_context')
    def test_mixed_thread_keeps_system_entries(self, mock_ctx, mock_threads):
        # A thread with at least one human/bot comment is kept, and its
        # interleaved system entries are shown for context.
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        mock_threads.return_value = [{
            'id': 700,
            'status': 'active',
            'comments': [
                {
                    'id': 1,
                    'commentType': 'text',
                    'author': {'displayName': 'Dave'},
                    'publishedDate': '2026-01-01T00:00:00Z',
                    'content': 'Please fix',
                },
                {
                    'id': 2,
                    'commentType': 'system',
                    'author': {'displayName': 'System'},
                    'publishedDate': '2026-01-01T01:00:00Z',
                    'content': 'resolved the thread',
                },
            ],
        }]
        from io import StringIO
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev.cmd_pr_comments(self._make_args())
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn('thread 700', out)
        self.assertIn('Please fix', out)
        self.assertIn('resolved the thread', out)


class TestPrCommentPosting(unittest.TestCase):

    def _make_args(self, **kwargs):
        defaults = dict(repo=None, branch=None, id=None, message=[],
                        reply=None, parent=1, file=None, line=None, resolve=False)
        defaults.update(kwargs)
        return argparse.Namespace(**defaults)

    def test_apply_bot_prefix_adds_marker(self):
        out = dev._apply_bot_prefix('hello world')
        self.assertTrue(out.startswith('Code-review-bot:'))
        self.assertIn('hello world', out)

    @patch('dev._post_pr_thread_reply')
    @patch('dev._post_pr_thread_new')
    @patch('dev._resolve_pr_context')
    def test_text_posts_only_with_an_explicit_post_or_reply(self, ctx, new, reply):
        for label, options, expected in (
                ('stray id', {'message': ['17892846']}, 'Nothing posted'),
                ('anchored text', {'message': ['x'], 'file': 'a.cs'}, 'Nothing posted'),
                ('post and reply', {'message': ['x'], 'post': True, 'reply': 7}, 'existing one'),
                ('empty post', {'post': True}, 'needs comment text'),
                ('empty reply', {'reply': 7}, '--reply needs comment text or --resolve')):
            with self.subTest(case=label), patch('sys.stderr', new_callable=StringIO) as errors:
                self.assertEqual(dev.cmd_pr_comments(self._make_args(**options)), 1)
                self.assertIn(expected, errors.getvalue())
        ctx.assert_not_called()
        new.assert_not_called()
        reply.assert_not_called()

    def test_apply_bot_prefix_not_duplicated(self):
        already = 'Code-review-bot:\nalready stamped'
        self.assertEqual(dev._apply_bot_prefix(already), already)

    def test_apply_bot_prefix_not_duplicated_with_leading_space(self):
        # A message that already carries the marker (even indented) is not re-stamped.
        out = dev._apply_bot_prefix('  Code-review-bot: inline note')
        self.assertEqual(out.count('Code-review-bot:'), 1)

    @patch('dev._post_pr_thread_new', return_value={'id': 1})
    @patch('dev._resolve_pr_context')
    def test_posting_pre_prefixed_message_not_doubled(self, mock_ctx, mock_new):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', None)
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev.cmd_pr_comments(self._make_args(message=['Code-review-bot:', 'noted'], post=True))
        self.assertEqual(rc, 0)
        content = mock_new.call_args[0][4]
        self.assertEqual(content.count('Code-review-bot:'), 1)

    @patch('dev._post_pr_thread_new', return_value={'id': 555})
    @patch('dev._resolve_pr_context')
    def test_posting_new_pr_level_thread_stamps_prefix(self, mock_ctx, mock_new):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', None)
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev.cmd_pr_comments(self._make_args(message=['some', 'feedback'], post=True))
        self.assertEqual(rc, 0)
        content = mock_new.call_args[0][4]
        self.assertTrue(content.startswith('Code-review-bot:'))
        self.assertIn('some\nfeedback', content)

    @patch('dev._post_pr_thread_reply', return_value={'id': 9})
    @patch('dev._resolve_pr_context')
    def test_posting_reply_uses_thread_and_parent(self, mock_ctx, mock_reply):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', None)
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev.cmd_pr_comments(self._make_args(message=['ack'], reply=700, parent=2))
        self.assertEqual(rc, 0)
        pos = mock_reply.call_args[0]
        self.assertEqual(pos[4], 700)  # thread_id
        self.assertEqual(pos[5], 2)    # parent_id
        self.assertTrue(pos[6].startswith('Code-review-bot:'))

    @patch('dev._post_pr_thread_new', return_value={'id': 1})
    @patch('dev._resolve_pr_context')
    def test_posting_file_anchored_thread(self, mock_ctx, mock_new):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', None)
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev.cmd_pr_comments(self._make_args(message=['bug here'], file='src/a.cs', line=10, post=True))
        self.assertEqual(rc, 0)
        self.assertEqual(mock_new.call_args[0][5], 'src/a.cs')
        self.assertEqual(mock_new.call_args[0][6], 10)

    @patch('dev._resolve_pr_context')
    def test_line_without_file_errors(self, mock_ctx):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', None)
        rc = dev.cmd_pr_comments(self._make_args(message=['x'], line=5))
        self.assertEqual(rc, 1)

    @patch('dev._resolve_pr_context')
    def test_reply_with_file_errors(self, mock_ctx):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', None)
        rc = dev.cmd_pr_comments(self._make_args(message=['x'], reply=1, file='src/a.cs'))
        self.assertEqual(rc, 1)

    @patch('dev._set_pr_thread_status', return_value={'id': 700})
    @patch('dev._post_pr_thread_reply', return_value={'id': 9})
    @patch('dev._resolve_pr_context')
    def test_reply_with_resolve_marks_thread_fixed(self, mock_ctx, mock_reply, mock_status):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', None)
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev.cmd_pr_comments(self._make_args(message=['done'], reply=700, resolve=True))
        self.assertEqual(rc, 0)
        mock_reply.assert_called_once()
        self.assertEqual(mock_status.call_args[0][4], 700)   # thread_id
        self.assertEqual(mock_status.call_args[0][5], 'fixed')

    @patch('dev._set_pr_thread_status', return_value={'id': 700})
    @patch('dev._post_pr_thread_reply')
    @patch('dev._resolve_pr_context')
    def test_resolve_without_message_skips_reply(self, mock_ctx, mock_reply, mock_status):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', None)
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev.cmd_pr_comments(self._make_args(reply=700, resolve=True))
        self.assertEqual(rc, 0)
        mock_reply.assert_not_called()
        self.assertEqual(mock_status.call_args[0][4], 700)

    @patch('dev._set_pr_thread_status', return_value={'id': 812})
    @patch('dev._post_pr_thread_new', return_value={'id': 812})
    @patch('dev._resolve_pr_context')
    def test_new_thread_with_resolve_marks_created_thread_fixed(self, mock_ctx, mock_new, mock_status):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', None)
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev.cmd_pr_comments(self._make_args(message=['summary'], resolve=True, post=True))
        self.assertEqual(rc, 0)
        mock_new.assert_called_once()
        self.assertEqual(mock_status.call_args[0][4], 812)
        self.assertEqual(mock_status.call_args[0][5], 'fixed')

    @patch('dev._resolve_pr_context')
    def test_resolve_without_message_or_reply_errors(self, mock_ctx):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', None)
        rc = dev.cmd_pr_comments(self._make_args(resolve=True))
        self.assertEqual(rc, 1)


class TestAdoGetJson(unittest.TestCase):

    @patch('dev.get_ado_token', return_value='tok')
    def test_returns_parsed_json(self, _tok):
        payload = json.dumps({'a': 1}).encode()
        resp = type('R', (), {
            'read': lambda self: payload,
            '__enter__': lambda self: self,
            '__exit__': lambda *a: None,
        })()
        with patch('urllib.request.urlopen', return_value=resp):
            self.assertEqual(dev._ado_get_json('http://x'), {'a': 1})

    @patch('dev.get_ado_token', return_value='tok')
    def test_returns_none_on_httperror(self, _tok):
        import urllib.error
        err = urllib.error.HTTPError('http://x', 404, 'nf', {}, None)
        with patch('urllib.request.urlopen', side_effect=err):
            self.assertIsNone(dev._ado_get_json('http://x'))

    @patch('dev.get_ado_token', return_value=None)
    def test_returns_none_without_token(self, _tok):
        self.assertIsNone(dev._ado_get_json('http://x'))


class TestAdoRequest(unittest.TestCase):
    """One transport for every ADO call: finite timeouts, unavailable reads, and writes whose loss is not hidden."""

    @staticmethod
    def response(read):
        return type('R', (), {'read': read, '__enter__': lambda self: self, '__exit__': lambda *a: None})()

    def setUp(self):
        self.enterContext(patch('dev.get_ado_token', return_value='tok'))
        self.error = self.enterContext(patch('dev.emit_error'))

    def rejection(self, code, detail=b'{"message": "conflict"}'):
        return dev.urllib.error.HTTPError('http://x', code, 'no', {}, BytesIO(detail))

    def test_a_read_that_times_out_mid_body_is_unavailable(self):
        def read(_self):
            raise TimeoutError('timed out')
        with patch('urllib.request.urlopen', return_value=self.response(read)):
            self.assertIsNone(dev._ado_get_json('http://x'))

    def test_writes_keep_the_rejection_and_let_a_lost_response_propagate(self):
        with patch('urllib.request.urlopen', side_effect=self.rejection(409)) as urlopen:
            self.assertIsNone(dev._ado_patch_json('http://x', {'status': 'cancelling'}))
        self.assertEqual(urlopen.call_args.kwargs['timeout'], 30)
        self.assertIn('ADO PATCH failed (409): {"message": "conflict"}', self.error.call_args.args[0])
        for write in (dev._ado_post_json, dev._ado_patch_json):
            with self.subTest(write=write.__name__), patch('urllib.request.urlopen', side_effect=TimeoutError()), \
                    self.assertRaises(OSError):
                write('http://x', {})

    def test_a_response_cut_short_or_not_json_is_unavailable_to_reads_and_uncertain_to_writes(self):
        def cut(*_):
            raise dev.http.client.IncompleteRead(b'{"id"', 10)
        for read in (cut, lambda _self: b'<html>'):
            with self.subTest(read=read), patch('urllib.request.urlopen', return_value=self.response(read)):
                self.assertIsNone(dev._ado_get_json('http://x'))
                with self.assertRaises(OSError):
                    dev._ado_post_json('http://x', {})
        # A rejection keeps its status even when its detail is cut short.
        rejection = dev.urllib.error.HTTPError('http://x', 409, 'no', {}, Mock(read=Mock(side_effect=cut)))
        with patch('urllib.request.urlopen', side_effect=rejection):
            self.assertIsNone(dev._ado_patch_json('http://x', {}))
        self.assertIn('ADO PATCH failed (409)', self.error.call_args.args[0])

    def test_plain_text_reads_negotiate_content_and_reject_html_or_bad_encoding(self):
        response = self.response(lambda _self: 'build log\n'.encode('utf-8-sig'))
        response.headers = {'Content-Type': 'text/plain; charset=utf-8'}
        with patch('urllib.request.urlopen', return_value=response) as urlopen:
            self.assertEqual(dev._ado_request('GET', 'https://example.test/log', text=True), 'build log\n')
        self.assertEqual(urlopen.call_args.args[0].get_header('Accept'), 'text/plain')
        for label, content_type, body, diagnostic in (
                ('html sign-in', 'text/html', b'<html>', 'not plain text'),
                ('invalid encoding', 'text/plain', b'\xff', 'not UTF-8')):
            with self.subTest(label=label):
                response = self.response(lambda _self: body)
                response.headers = {'Content-Type': content_type}
                with patch('urllib.request.urlopen', return_value=response), self.assertRaisesRegex(OSError, diagnostic):
                    dev._ado_request('GET', 'https://example.test/log', text=True)

    def test_callers_keep_their_return_shapes(self):
        with patch('urllib.request.urlopen', return_value=self.response(lambda _self: b'')):
            dev._delete_pr_tag('http://x')  # an empty successful body is not an error
            self.assertTrue(dev._abandon_ado_pr(('org', 'proj', 'repo'), 7))
        with patch('urllib.request.urlopen', side_effect=self.rejection(403)), \
                patch('dev.subprocess.run', return_value=subprocess.CompletedProcess([], 0, 'abc\n', '')):
            self.assertEqual(dev._delete_ado_branch(('org', 'proj', 'repo'), 'b', '.'), (False, 'HTTP 403'))
        with patch('urllib.request.urlopen', side_effect=dev.urllib.error.URLError('down')):
            self.assertFalse(dev._abandon_ado_pr(('org', 'proj', 'repo'), 7))
            with self.assertRaises(OSError):
                dev._delete_pr_tag('http://x')


class TestColorsAndEmit(unittest.TestCase):

    def tearDown(self):
        dev.Colors.configure(dev._color_default_enabled())

    def test_configure_toggles_codes(self):
        dev.Colors.configure(True)
        self.assertTrue(dev.Colors.RED)
        dev.Colors.configure(False)
        self.assertEqual(dev.Colors.RED, '')
        self.assertEqual(dev.Colors.NC, '')

    def test_emit_helpers_route_to_expected_streams(self):
        dev.Colors.configure(False)
        out, err = StringIO(), StringIO()
        with patch('sys.stdout', out), patch('sys.stderr', err):
            dev.emit_ok('good')
            dev.emit_error('bad')
            dev.emit_warn('careful')
        self.assertIn('[OK] good', out.getvalue())
        self.assertIn('[X] bad', err.getvalue())
        self.assertIn('[WARN] careful', err.getvalue())
        self.assertNotIn('bad', out.getvalue())

    def test_version_is_semver(self):
        self.assertRegex(dev.__version__, r'^\d+\.\d+\.\d+$')


class TestPushPresence(unittest.TestCase):
    """After a push reads back, dev pr push says when the new head still needs the author's Proof of Presence."""

    def push(self, head, presence):
        args = argparse.Namespace(id=17809434, pin='a..b')
        pr = {'lastMergeSourceCommit': {'commitId': head}, 'repository': {'project': {'id': 'pid'}}}
        with patch('dev._push_target', return_value=('contoso', 'Platform', 'tools.service', {}, Path('.'), 'feat')), \
                patch('dev._push_problem', return_value=None), patch('dev._git_out', return_value=head), \
                patch('dev._push_command', return_value=['push']), \
                patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, '', '')), \
                patch('dev._fetch_pr', return_value=pr), \
                patch('dev._fetch_pr_policy_evaluations', side_effect=[presence] if not isinstance(presence, Exception)
                      else presence), \
                patch('sys.stdout', new_callable=StringIO), patch('sys.stderr', new_callable=StringIO) as err:
            return dev.cmd_pr_push(args), err.getvalue()

    def test_a_push_succeeds_and_names_proof_of_presence_still_needed_with_the_pr_link(self):
        # 17809434's PoP was rejected half a second after each push, at the pushed commit (R's 12-17 reads).
        head = 'd1a039de69518be8de9721bec97584b411ddab1d'
        page = 'https://dev.azure.com/contoso/Platform/_git/tools.service/pullrequest/17809434'
        rejected = TestCmdPrPolicy._presence('rejected', head)  # pylint: disable=protected-access
        older = TestCmdPrPolicy._presence('approved', '53f604a5afd1eff0044dc681577bb968102a5228')  # pylint: disable=protected-access
        current = TestCmdPrPolicy._presence('approved', head)  # pylint: disable=protected-access
        self.assertEqual(self.push(head, [rejected]),
                         (0, f'[WARN] Pushed; Proof of presence still needed (policy rejected): {page}\n'))
        self.assertIn('(it passed for 53f604a5af, not head d1a039de69)', self.push(head, [older])[1])
        self.assertIn("(couldn't read its policies: reset)", self.push(head, OSError('reset'))[1])
        self.assertEqual(self.push(head, [current]), (0, ''))


class TestPushReview(unittest.TestCase):
    """dev pr push-review pins the published tip and the reviewed tree; dev pr push refuses anything else."""

    def git(self, repo, *args):
        return subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()

    def clone(self, name):
        repo = self.root / name
        self.git(self.root, 'clone', '--quiet', str(self.origin), name)
        self.git(repo, 'config', 'user.email', 'dev@example.com')
        self.git(repo, 'config', 'user.name', 'Dev')
        return repo

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.origin = self.root / 'origin.git'
        self.git(self.root, 'init', '--quiet', '--bare', str(self.origin))
        self.work = self.clone('work')
        self.git(self.work, 'checkout', '--quiet', '-b', 'feat')
        (self.work / 'a.txt').write_text('one\n', encoding='utf-8')
        self.git(self.work, 'add', 'a.txt')
        self.git(self.work, 'commit', '--quiet', '-m', 'Base')
        self.git(self.work, 'push', '--quiet', 'origin', 'feat')

    def test_the_pin_covers_uncommitted_and_untracked_work_and_the_push_refuses_any_other_state(self):
        (self.work / 'a.txt').write_text('two\n', encoding='utf-8')
        (self.work / 'b.txt').write_text('new\n', encoding='utf-8')
        state = dev._push_state(self.work, 'feat')
        self.assertEqual(state['base'], self.git(self.work, 'rev-parse', 'origin/feat'))
        self.assertTrue(state['dirty'])
        self.assertEqual(state['commits'], [])
        self.assertIn('+new', state['diff'])
        self.assertIn('b.txt', state['stat'])
        pin = f"{state['base']}..{state['tree']}"
        self.assertIn('uncommitted', dev._push_problem(self.work, 'feat', pin))
        self.git(self.work, 'add', '--all')
        self.git(self.work, 'commit', '--quiet', '-m', 'Change')
        self.assertIsNone(dev._push_problem(self.work, 'feat', pin))
        (self.work / 'c.txt').write_text('late\n', encoding='utf-8')
        self.git(self.work, 'add', '--all')
        self.git(self.work, 'commit', '--quiet', '-m', 'Late')
        self.assertIn('differs from the approved', dev._push_problem(self.work, 'feat', pin))
        self.git(self.work, 'reset', '--quiet', '--hard', 'HEAD~1')
        other = self.clone('other')
        self.git(other, 'checkout', '--quiet', 'feat')
        (other / 'd.txt').write_text('theirs\n', encoding='utf-8')
        self.git(other, 'add', '--all')
        self.git(other, 'commit', '--quiet', '-m', 'Theirs')
        self.git(other, 'push', '--quiet', 'origin', 'feat')
        self.assertIn('published branch moved', dev._push_problem(self.work, 'feat', pin))
        self.assertIn('the pin must be', dev._push_problem(self.work, 'feat', 'abc..def'))

    def test_a_rewrite_is_pinned_to_its_commit_and_leased_on_the_reviewed_tip(self):
        published = self.git(self.work, 'rev-parse', 'HEAD')
        (self.work / 'a.txt').write_text('rewritten\n', encoding='utf-8')
        self.git(self.work, 'commit', '--quiet', '--amend', '--only', '-m', 'Base, reworded')  # leaves the edit out
        with self.assertRaisesRegex(ValueError, 'commit the whole rewrite'):
            dev._push_state(self.work, 'feat')
        self.git(self.work, 'commit', '--quiet', '--amend', '-am', 'Base, rewritten')
        state = dev._push_state(self.work, 'feat')
        self.assertTrue(state['rewrite'])
        pin = dev._push_pin(state)
        self.assertEqual(pin, f"{published}..{state['head']}:{state['tree']}")
        self.assertIsNone(dev._push_problem(self.work, 'feat', pin))
        self.assertIn('does not cover', dev._push_problem(self.work, 'feat', f"{published}..{state['tree']}"))
        (self.work / 'b.txt').write_text('late\n', encoding='utf-8')
        self.git(self.work, 'add', '--all')
        self.git(self.work, 'commit', '--quiet', '-m', 'Late')
        self.assertIn('differs from the approved', dev._push_problem(self.work, 'feat', pin))
        self.git(self.work, 'reset', '--quiet', '--hard', 'HEAD~1')
        command = dev._push_command('feat', pin)
        self.assertIn(f'--force-with-lease=refs/heads/feat:{published}', command)
        self.assertNotIn('--force-with-lease', ' '.join(dev._push_command('feat', f"{published}..{state['tree']}")))
        other = self.clone('other')
        self.git(other, 'checkout', '--quiet', 'feat')
        (other / 'c.txt').write_text('theirs\n', encoding='utf-8')
        self.git(other, 'add', '--all')
        self.git(other, 'commit', '--quiet', '-m', 'Theirs')
        self.git(other, 'push', '--quiet', 'origin', 'feat')
        self.assertIn('published branch moved', dev._push_problem(self.work, 'feat', pin))
        moved = subprocess.run(['git', '-C', str(self.work), *command], capture_output=True, text=True, check=False)
        self.assertNotEqual(moved.returncode, 0)  # the lease alone refuses a branch that moved
        self.git(other, 'push', '--quiet', '--force', 'origin', f'{published}:refs/heads/feat')
        self.git(self.work, *command)
        self.assertEqual(self.git(self.work, 'ls-remote', 'origin', 'refs/heads/feat').split()[0], state['head'])

    def test_a_rewrite_document_says_so_in_plain_words(self):
        (self.work / 'a.txt').write_text('rewritten\n', encoding='utf-8')
        self.git(self.work, 'commit', '--quiet', '--amend', '-am', 'Base, rewritten')
        state = dev._push_state(self.work, 'feat')
        text = dev._push_review_markdown(7, '[PR 7 Fix](https://x)', {
            'sourceRefName': 'refs/heads/feat', 'targetRefName': 'refs/heads/main', 'isDraft': False}, 'repo', state)
        self.assertIn(', rewrites history', text.splitlines()[0])
        self.assertIn('**rewrites history**: the published commits are replaced', text)
        self.assertIn(f'dev pr push --id 7 --pin {dev._push_pin(state)}', text)
        self.assertNotIn('git push', text)

    def test_the_document_carries_the_diff_and_the_push_command(self):
        (self.work / 'a.txt').write_text('two\n', encoding='utf-8')
        state = dev._push_state(self.work, 'feat')
        text = dev._push_review_markdown(7, '[PR 7 Fix](https://x)', {
            'sourceRefName': 'refs/heads/feat', 'targetRefName': 'refs/heads/main', 'isDraft': False}, 'repo', state)
        self.assertIn('| State | published |', text)
        self.assertEqual(text.splitlines()[0], f"- [ ] User approves: push to PR 7, pin {state['base'][:10]}.."
                                               f"{state['tree'][:10]}, commit after review (uncommitted changes)")
        self.assertIn('````diff\n', text)
        self.assertIn('+two', text)
        self.assertIn(f"dev pr push --id 7 --pin {state['base']}..{state['tree']}", text)


if __name__ == '__main__':
    unittest.main(verbosity=2, buffer=True)

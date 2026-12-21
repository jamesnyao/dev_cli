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
from dev_cli.dev import pr as pr_commands
from dev_cli.dev import repo as dev_repo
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

    @patch('dev_cli.dev.repo._sync_repo_dir')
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
        self.assertEqual(dev_repo._bootstrap_repo_path(config), tool)

    @patch('dev_cli.dev.repo._sync_repo_dir')
    @patch('dev.get_base_path')
    def test_duplicate_bootstrap_entries_fail_before_sync(self, mock_base, mock_sync_root):
        mock_base.return_value = self.temp_dir
        mock_sync_root.return_value = Path(self.temp_dir)
        config = {'repos': [
            {'path': 'one', 'bootstrap': True},
            {'path': 'two', 'bootstrap': True},
        ]}
        with patch('sys.stderr', new_callable=StringIO) as errors:
            self.assertFalse(dev_repo._bootstrap_repo_path(config))
        mock_sync_root.assert_not_called()
        self.assertIn('Only one repository', errors.getvalue())

    @patch.dict(os.environ, {'DEVCONFIG': 'skip-machine'})
    def test_skipped_bootstrap_is_not_updated(self):
        config = {'repos': [{
            'path': 'dev_cli',
            'bootstrap': True,
            'skipOn': ['skip-machine'],
        }]}
        self.assertIsNone(dev_repo._bootstrap_repo_path(config))

    def test_repo_add_rejects_files_and_non_git_directories(self):
        file = Path(self.temp_dir) / 'note.txt'
        file.write_text('keep this file')
        directory = Path(self.temp_dir) / 'not-a-repo'
        directory.mkdir()
        for target in (file, directory):
            with self.subTest(target=target), patch('sys.stderr', new_callable=StringIO) as errors:
                self.assertEqual(dev_repo.cmd_repo_add(argparse.Namespace(path=str(target))), 1)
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
            self.assertEqual(dev_repo.cmd_repo_add(argparse.Namespace(path=str(repo))), 0)
        self.assertEqual(dev.load_config(), {
            'repos': [{'path': 'project', 'remoteUrl': url}]})
        self.assertEqual(dev_repo.cmd_repo_remove(argparse.Namespace(name='project')), 0)
        self.assertEqual(dev.load_config(), {'repos': []})
        self.assertEqual(marker.read_text(), 'keep this file')

    @unittest.skipUnless(os.name == 'nt', 'requires Windows link metadata')
    def test_repo_add_keeps_link_target_when_metadata_read_fails(self):
        home = Path(self.temp_dir).resolve()
        repo = home / 'target'
        link = home / 'project'
        subprocess.run(['git', 'init', str(repo)], check=True, capture_output=True)
        dev_repo._ensure_link(link, repo)
        dev.save_config({'repos': []})
        with patch('dev.get_base_path', return_value=str(home)), \
             patch('dev.Path.home', return_value=home), \
             patch.object(Path, 'lstat', side_effect=PermissionError('fixture access denied')), \
             patch.object(dev, 'emit_warn') as warn:
            self.assertEqual(dev_repo.cmd_repo_add(argparse.Namespace(path=str(link))), 0)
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
        dev_repo._ensure_link(link, home)
        (workspace / '.gclient').touch()
        for existing in ([], [{'path': 'home', 'bootstrap': True, 'skipOn': ['other-machine']}]):
            with self.subTest(existing=bool(existing)):
                dev.save_config({'repos': existing})
                with patch('dev.get_base_path', return_value=str(workspace)), \
                     patch('dev.Path.home', return_value=home):
                    self.assertEqual(dev_repo.cmd_repo_add(argparse.Namespace(path=str(link))), 0)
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
            name = dev_repo.compute_repo_name(repo)
            self.assertEqual(name, 'my-repo')

    def test_workspace_gclient_does_not_prefix_top_level_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / '.gclient').touch()
            self.assertEqual(dev_repo.compute_repo_name(workspace / 'home', workspace), 'home')
    
    def test_nested_gclient_repo(self):
        """Repo under gclient enlistment should use parent/name format"""
        with tempfile.TemporaryDirectory() as tmp:
            # Create structure: team/.gclient, team/src
            team = Path(tmp) / 'team'
            team.mkdir()
            (team / '.gclient').touch()
            src = team / 'src'
            src.mkdir()
            
            name = dev_repo.compute_repo_name(src)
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

    def test_credentials_and_comment_history_stay_in_actual_home(self):
        result = self.checkout.module_python(
            'import dev\n'
            'from dev_cli.dev import pr as pr_commands\n'
            'ctx = ("https://example.invalid", "project", "repo", "branch", 17)\n'
            'print(json.dumps([str(dev.DEV_TEMP_DIR), str(dev.ADO_PAT_FILE), '
            'str(dev.ADO_TOKEN_CACHE_FILE), str(pr_commands._pr_comment_history_path(ctx).parent)]))\n',
            cwd=self.checkout.private,
            environment={'DEV_CONFIG_OVERRIDE': str(self.checkout.private / 'dev_config.json')})
        self.assertEqual(result.returncode, 0, result.stderr)
        state = self.checkout.home / '.dev_temp'
        self.assertEqual(json.loads(result.stdout), [
            str(state), str(state / 'ado_pat.txt'), str(state / 'ado_token_cache.json'),
            str(state / 'pr-comment-history')])

    def test_credential_helper_uses_stable_primary_not_linked_launcher(self):
        result = self.checkout.module_python(
            'import dev\nfrom dev_cli.dev import ado\nprint(ado._ado_credential_helper_value())\n',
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
            'import dev\nfrom dev_cli.dev import ado\nprint(ado._ado_credential_helper_value())\n', tool=linked, cwd=linked,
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
    @patch('dev_cli.dev.repo._scan_old_branches_git', return_value=[])
    @patch('dev_cli.dev.repo._git_config_value', return_value='')
    @patch('dev.load_config', return_value={})
    def test_no_email_anywhere_errors(self, mock_load, mock_git_cfg, mock_scan, mock_remote):
        rc = dev_repo.cmd_repo_old(self._args())
        self.assertEqual(rc, 1)
        mock_scan.assert_not_called()

    @patch('dev.get_remote_url', return_value='')
    @patch('dev_cli.dev.repo._scan_old_branches_git', return_value=[])
    @patch('dev_cli.dev.repo._git_config_value', return_value='someone@example.com')
    @patch('dev.load_config', return_value={})
    def test_falls_back_to_environment_and_git_email(self, mock_load, mock_git_cfg, mock_scan, mock_remote):
        rc = dev_repo.cmd_repo_old(self._args())
        self.assertEqual(rc, 0)
        _, prefix_arg, email_arg, _cutoff = mock_scan.call_args[0]
        self.assertEqual(email_arg, 'someone@example.com')
        self.assertEqual(prefix_arg, 'user/windows-user/')

    @patch('dev.get_remote_url', return_value='')
    @patch('dev_cli.dev.repo._scan_old_branches_git', return_value=[])
    @patch('dev_cli.dev.repo._git_config_value', return_value='someone@example.com')
    @patch('dev.load_config', return_value={})
    def test_unix_username_fallback(self, mock_load, mock_git_cfg, mock_scan, mock_remote):
        os.environ.pop('USERNAME', None)
        self.assertEqual(dev_repo.cmd_repo_old(self._args()), 0)
        self.assertEqual(mock_scan.call_args.args[1], 'user/unix-user/')

    @patch('dev.get_remote_url', return_value='')
    @patch('dev_cli.dev.repo._scan_old_branches_git', return_value=[])
    @patch('dev_cli.dev.repo._git_config_value', return_value='someone@example.com')
    @patch('dev.load_config', return_value={'identity': {'username': 'configured-user'}})
    def test_configured_username_overrides_environment(self, mock_load, mock_git_cfg, mock_scan, mock_remote):
        self.assertEqual(dev_repo.cmd_repo_old(self._args()), 0)
        self.assertEqual(mock_scan.call_args.args[1], 'user/configured-user/')

    @patch('dev_cli.dev.repo.getpass.getuser', return_value='login-user')
    @patch('dev.get_remote_url', return_value='')
    @patch('dev_cli.dev.repo._scan_old_branches_git', return_value=[])
    @patch('dev_cli.dev.repo._git_config_value', return_value='someone@example.com')
    @patch('dev.load_config', return_value={})
    def test_login_fallback_without_environment(self, mock_load, mock_git_cfg, mock_scan, mock_remote, mock_user):
        os.environ.pop('USERNAME', None)
        os.environ.pop('USER', None)
        self.assertEqual(dev_repo.cmd_repo_old(self._args()), 0)
        self.assertEqual(mock_scan.call_args.args[1], 'user/login-user/')

    @patch('dev.get_remote_url', return_value='')
    @patch('dev_cli.dev.repo._scan_old_branches_git', return_value=[])
    @patch('dev_cli.dev.repo._git_config_value', return_value='')
    @patch('dev.load_config', return_value={'identity': {'branchPrefix': 'user/alice/',
                                                          'creatorEmail': 'alice@example.com'}})
    def test_identity_config_used_when_present(self, mock_load, mock_git_cfg, mock_scan, mock_remote):
        rc = dev_repo.cmd_repo_old(self._args())
        self.assertEqual(rc, 0)
        _, prefix_arg, email_arg, _cutoff = mock_scan.call_args[0]
        self.assertEqual(prefix_arg, 'user/alice/')
        self.assertEqual(email_arg, 'alice@example.com')

    @patch('dev.get_remote_url', return_value='')
    @patch('dev_cli.dev.repo._scan_old_branches_git', return_value=[])
    @patch('dev_cli.dev.repo._git_config_value', return_value='')
    @patch('dev.load_config', return_value={'identity': {'creatorEmail': 'alice@example.com'}})
    def test_explicit_prefix_flag_overrides_identity(self, mock_load, mock_git_cfg, mock_scan, mock_remote):
        rc = dev_repo.cmd_repo_old(self._args(prefix='user/explicit/'))
        self.assertEqual(rc, 0)
        _, prefix_arg, _email_arg, _cutoff = mock_scan.call_args[0]
        self.assertEqual(prefix_arg, 'user/explicit/')

    @patch('builtins.input', return_value='yes')
    @patch('dev_cli.dev.repo._delete_ado_branch', return_value=(True, ''))
    @patch('dev._ado_get_json', return_value=None)
    @patch('dev.get_ado_token', return_value='tok')
    @patch('dev.get_remote_url', return_value='https://dev.azure.com/org/proj/_git/repo')
    @patch('dev_cli.dev.repo._scan_old_branches_ado', return_value=[('origin/user/alice/x', datetime(2026, 1, 1), 300)])
    @patch('dev.load_config', return_value={'identity': {'creatorEmail': 'alice@example.com'}})
    def test_delete_stops_before_confirming_when_a_pr_lookup_fails(self, *mocks):
        confirm, delete = mocks[-1], mocks[-2]
        with patch('sys.stdout', new_callable=StringIO) as out, patch('dev.emit_error') as error:
            self.assertEqual(dev_repo.cmd_repo_old(self._args(delete=True)), 1)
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
        return dev_repo.cmd_repo_publish(argparse.Namespace(path=str(self.work), target='main', check=list(checks)))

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
        self.assertEqual(dev_repo._publish_checks(self.work, None), [dev_repo._check_markdown])
        # Either layout's test runner marks a dev_cli checkout: the package, or the root path older installs check.
        for runner in ('dev_cli/dev/test.py', 'parallel_tests.py'):
            with self.subTest(runner=runner), patch('dev.get_os_type', return_value='windows'):
                (self.work / runner).parent.mkdir(parents=True, exist_ok=True)
                (self.work / runner).write_text('')
                self.assertEqual(dev_repo._publish_checks(self.work, None),
                                 [dev_repo._check_markdown, [sys.executable, 'dev.py', 'test', '--wsl']])
                (self.work / runner).unlink()
        self.assertEqual(dev_repo._publish_checks(self.work, ['make']), [dev_repo._check_markdown, 'make'])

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
        self.assertEqual(dev_repo._publish_checks(self.work, ['make'])[1], dev_repo._check_pinned_config)
        (self.work / 'checks.py').write_text('import sys\nsys.exit(3 if sys.argv[1:] == ["abc123"] else 4)\n')
        self.assertEqual(dev_repo._publish_checks(self.work, ['make'])[1:3], [dev_repo._check_pinned_config, dev_repo._check_private])
        self.assertEqual(dev_repo._check_private(self.work, 'abc123'), 3)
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
        msg = dev_repo._build_commit_message()
        self.assertIn('A: new.txt', msg)
        self.assertIn('M: existing.txt', msg)
        self.assertIn('D: to_delete.txt', msg)

    def test_long_message_truncated(self):
        """Long messages should fall back to summary"""
        for i in range(30):
            Path(self.temp_dir, f'file_{i:02d}_with_long_name.txt').write_text(f'content{i}')
        subprocess.run(['git', 'add', '.'], cwd=self.temp_dir, capture_output=True)
        msg = dev_repo._build_commit_message()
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
        for name in ('dev', 'dev.py', 'team_commands.py', 'team_dispatch.py',
                     'team.py', 'team_watchdog.py', 'dev_config.json',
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
            patcher = patch(f'dev_cli.dev.repo.{target}', return_value=value)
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
        self.assertTrue(dev_repo._self_update(self.repo_path))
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
        self.assertFalse(dev_repo._self_update(self.repo_path))

    @patch('dev.emit_error')
    @patch('dev.run_git')
    def test_commit_failure_stops_both_callers(self, mock_git, mock_error):
        callers = {'_self_update': lambda: dev_repo._self_update(self.repo_path),
                   'sync_rcfiles_push': dev_repo.sync_rcfiles_push}
        for name, call in callers.items():
            for step, verb in (('add', 'stage'), ('status', 'inspect'), ('commit', 'commit')):
                with self.subTest(caller=name, step=step):
                    mock_git.reset_mock()
                    mock_error.reset_mock()
                    mock_git.side_effect = lambda path, *args, step=step: (
                        (False, 'boom') if args[0] == step
                        else (True, {'status': 'M dev.py', 'symbolic-ref': 'main'}.get(args[0], '')))
                    with patch('dev_cli.dev.repo._sync_repo_dir', return_value=self.repo_path):
                        self.assertFalse(call())
                    mock_error.assert_called_once_with(f'Cannot {verb} rcfiles: boom')
                    self.assertNotIn('rev-list', [c.args[1] for c in mock_git.call_args_list])

    @patch('subprocess.run')
    @patch('dev_cli.dev.repo.get_default_branch', return_value='main')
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
            dev_repo._self_update(self.repo_path)
        self.assertEqual(ctx.exception.code, 0)
        mock_subprocess.assert_called_once()
        self.assertEqual(os.environ.pop('_DEV_PULLED_RCFILES'), 'abc123 some commit')

    @patch('subprocess.run')
    @patch('dev_cli.dev.repo.get_default_branch', return_value='main')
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
            dev_repo._self_update(self.repo_path)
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
        self.assertTrue(dev_repo._sync_submodules(self.base_path))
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

        self.assertFalse(dev_repo._sync_submodules(self.base_path))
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
        self.assertEqual(dev_repo._sync_repo_dir().resolve(), self.parent.resolve())
        with patch('dev.SCRIPT_DIR', self.tool):
            self.assertEqual(dev_repo._sync_repo_dir().resolve(), self.tool.resolve())

    def test_updates_detached_submodule_without_committing_parent_edits(self):
        self.git(self.child, 'checkout', '--detach')
        parent_head = self.git(self.parent, 'rev-parse', 'HEAD')
        (self.parent / 'private.txt').write_text('keep this edit\n')
        (self.tool / 'dev.py').write_text('print("updated tool")\n')
        self.git(self.tool, 'commit', '-am', 'update tool')
        self.git(self.tool, 'push', 'origin', 'main')
        self.assertTrue(dev_repo._sync_submodules(self.parent))
        self.assertEqual(self.git(self.child, 'rev-parse', 'HEAD'),
                         self.git(self.tool, 'rev-parse', 'HEAD'))
        self.assertEqual(self.git(self.parent, 'rev-parse', 'HEAD'), parent_head)
        self.assertEqual(self.git(self.parent, 'diff', '--cached'), '')
        self.assertEqual((self.parent / 'private.txt').read_text(), 'keep this edit\n')

    def test_dirty_child_blocks_parent_sync(self):
        (self.child / 'dev.py').write_text('uncommitted work\n')
        self.assertFalse(dev_repo._self_update(self.parent))
        self.assertEqual((self.child / 'dev.py').read_text(), 'uncommitted work\n')
        self.assertEqual(self.git(self.parent, 'diff', '--cached'), '')

    def test_unpublished_child_commit_is_not_discarded(self):
        self.git(self.child, 'checkout', '--detach')
        (self.child / 'dev.py').write_text('local work\n')
        self.git(self.child, 'commit', '-am', 'change tool locally')
        before = self.git(self.child, 'rev-parse', 'HEAD')
        self.assertFalse(dev_repo._sync_submodules(self.parent))
        self.assertEqual(self.git(self.child, 'rev-parse', 'HEAD'), before)

    def test_initializes_submodule_in_fresh_clone(self):
        clone = self.base / 'fresh-home'
        self.git(self.base, 'clone', str(self.parent_remote), str(clone))
        self.assertTrue(dev_repo._sync_submodules(clone))
        self.assertTrue((clone / 'dev_cli' / 'dev.py').is_file())

    def test_push_updates_parent_feature_branch_only(self):
        branch = 'user/test/split'
        self.git(self.parent, 'switch', '-c', branch)
        self.git(self.parent, 'push', '-u', 'origin', branch)
        main_before = self.git(self.parent_remote, 'rev-parse', 'main')
        tool_before = self.git(self.remote, 'rev-parse', 'main')
        (self.parent / 'private.txt').write_text('private configuration\n')
        self.assertTrue(dev_repo.sync_rcfiles_push())
        self.assertEqual(self.git(self.parent_remote, 'rev-parse', branch),
                         self.git(self.parent, 'rev-parse', 'HEAD'))
        self.assertEqual(self.git(self.parent_remote, 'rev-parse', 'main'), main_before)
        self.assertEqual(self.git(self.remote, 'rev-parse', 'main'), tool_before)
        self.assertEqual(dev_repo._sync_upstream(self.parent), f'origin/{branch}')

    def test_bootstrap_entry_needs_no_url_or_second_sync(self):
        config = {'repos': [{
            'path': 'home',
            'pathLinksTo': str(self.parent),
            'bootstrap': True,
        }]}
        with patch('dev_cli.dev.repo._self_update', return_value=True), \
             patch('dev_cli.dev.repo.sync_rcfiles_push', return_value=True), \
             patch('dev.load_config', return_value=config), \
             patch('dev.get_base_path', return_value=str(self.parent)), \
             patch('dev_cli.dev.repo._sync_repo_latest') as repo_sync, \
             patch('dev_cli.dev.repo._ensure_link'), \
             patch('dev.emit_ok') as success:
            self.assertEqual(dev_repo.cmd_repo_sync(argparse.Namespace()), 0)
        success.assert_called_once_with('home (updated during bootstrap)')
        repo_sync.assert_not_called()

    def test_home_bootstrap_uses_home_outside_workspace(self):
        workspace = self.base / 'workspace'
        config = {'repos': [{'path': 'home', 'pathLinksTo': '$HOME', 'bootstrap': True}]}
        with patch('dev.Path.home', return_value=self.parent), \
             patch('dev.load_config', return_value=config), \
             patch('dev.get_base_path', return_value=str(workspace)):
            self.assertEqual(dev_repo.cmd_repo_sync(argparse.Namespace()), 0)
        self.assertEqual((workspace / 'home').resolve(), self.parent.resolve())
        self.assertEqual(dev_repo._sync_repo_dir().resolve(), self.parent.resolve())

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
            self.assertEqual(dev_repo.cmd_repo_sync(argparse.Namespace()), 0)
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
                self.assertEqual(dev_repo.cmd_repo_sync(argparse.Namespace()), 1)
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

        dev_repo._ensure_link(link_path, repo_path)

        self.assertTrue(dev._is_dir_link(link_path))
        self.assertEqual(link_path.resolve(), repo_path.resolve())

    def test_no_symlink_when_same_path(self):
        """No symlink when link_path == repo_path"""
        repo_path = self.base / 'repo'
        repo_path.mkdir()

        dev_repo._ensure_link(repo_path, repo_path)

        self.assertFalse(repo_path.is_symlink())

    def test_replaces_stale_symlink(self):
        """Stale symlink should be replaced"""
        old_target = self.base / 'old'
        old_target.mkdir()
        new_target = self.base / 'new'
        new_target.mkdir()

        link_path = self.base / 'link'
        dev_repo._ensure_link(link_path, old_target)
        self.assertEqual(link_path.resolve(), old_target.resolve())

        dev_repo._ensure_link(link_path, new_target)

        self.assertTrue(dev._is_dir_link(link_path))
        self.assertEqual(link_path.resolve(), new_target.resolve())

    def test_skips_when_real_dir_exists(self):
        """Should not replace a real directory with a symlink"""
        repo_path = self.base / 'actual'
        repo_path.mkdir()
        link_path = self.base / 'existing_dir'
        link_path.mkdir()
        (link_path / 'file.txt').write_text('data')

        dev_repo._ensure_link(link_path, repo_path)

        self.assertFalse(link_path.is_symlink())
        self.assertTrue((link_path / 'file.txt').exists())

    def test_idempotent_when_correct(self):
        """Calling again with correct symlink should be a no-op"""
        repo_path = self.base / 'repo'
        repo_path.mkdir()
        link_path = self.base / 'link'
        dev_repo._ensure_link(link_path, repo_path)

        dev_repo._ensure_link(link_path, repo_path)

        self.assertTrue(dev._is_dir_link(link_path))
        self.assertEqual(link_path.resolve(), repo_path.resolve())


class TestNormalizeUrlForComparison(unittest.TestCase):

    def test_ado_with_credentials_matches_without(self):
        url1 = 'https://AzToken123@dev.azure.com/contoso/Platform/_git/bigrepo.infra'
        url2 = 'https://contoso@dev.azure.com/contoso/Platform/_git/bigrepo.infra'
        self.assertEqual(dev_repo._normalize_url_for_comparison(url1),
                         dev_repo._normalize_url_for_comparison(url2))

    def test_ado_without_credentials_matches_config(self):
        url1 = 'https://dev.azure.com/contoso/Platform/_git/internal.service'
        url2 = 'https://contoso@dev.azure.com/contoso/Platform/_git/internal.service'
        self.assertEqual(dev_repo._normalize_url_for_comparison(url1),
                         dev_repo._normalize_url_for_comparison(url2))

    def test_github_ssh_alias_matches_plain(self):
        url1 = 'git@github.com-exampleuser:exampleuser/dotfiles.git'
        url2 = 'git@github.com:exampleuser/dotfiles.git'
        self.assertEqual(dev_repo._normalize_url_for_comparison(url1),
                         dev_repo._normalize_url_for_comparison(url2))

    def test_github_work_alias_matches_plain(self):
        url1 = 'git@github.com-acme:acme-corp/acme-tools.git'
        url2 = 'git@github.com:acme-corp/acme-tools.git'
        self.assertEqual(dev_repo._normalize_url_for_comparison(url1),
                         dev_repo._normalize_url_for_comparison(url2))

    def test_trailing_dot_git_ignored(self):
        url1 = 'https://dev.azure.com/contoso/Platform/_git/repo.git'
        url2 = 'https://dev.azure.com/contoso/Platform/_git/repo'
        self.assertEqual(dev_repo._normalize_url_for_comparison(url1),
                         dev_repo._normalize_url_for_comparison(url2))

    def test_different_repos_do_not_match(self):
        url1 = 'https://dev.azure.com/contoso/Platform/_git/repo-a'
        url2 = 'https://dev.azure.com/contoso/Platform/_git/repo-b'
        self.assertNotEqual(dev_repo._normalize_url_for_comparison(url1),
                            dev_repo._normalize_url_for_comparison(url2))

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
        self.assertEqual(pr_commands.cmd_pr_desc(argparse.Namespace(
            description=['Reviewed by Blake'], repo=None, branch=None, id=None)), 1)
        self.run.assert_not_called()
        self.assertIn('blake', self.stderr.getvalue())

    def test_pr_create_checks_the_commit_subject_it_would_use_as_the_title(self):
        git = Mock(return_value=(0, 'Fix the cache for Avery'))
        with patch('dev._resolve_pr_context', return_value=(
                'contoso', 'Platform', 'repo', 'feature', None, 'az', git)):
            self.assertEqual(pr_commands.cmd_pr_create(argparse.Namespace(
                title=None, description_file=None, repo=None, branch=None, id=None, draft=True)), 1)
        self.run.assert_not_called()

    def test_pr_create_checks_the_source_branch_shown_on_the_pr(self):
        git = Mock(return_value=(0, 'Fix the cache'))
        with patch('dev._resolve_pr_context', return_value=(
                'contoso', 'Platform', 'repo', 'user/dev/blake-fix', None, 'az', git)):
            self.assertEqual(pr_commands.cmd_pr_create(argparse.Namespace(
                title=None, description_file=None, repo=None, branch=None, id=None, draft=True)), 1)
        self.run.assert_not_called()

    def test_comment_naming_a_teammate_is_not_posted(self):
        with patch('dev._ado_post_json') as post:
            self.assertEqual(pr_commands._post_pr_comment(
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


class TestSyncStateHelpers(unittest.TestCase):

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix='dev_sync_state_'))
        self.patcher = patch.object(dev_repo, 'SYNC_STATE_DIR', self.tmpdir)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_state_paths_safe_for_slashes(self):
        state_path, log_path = dev_repo._sync_state_paths('team/src')
        self.assertEqual(state_path.name, 'team__src.json')
        self.assertEqual(log_path.name, 'team__src.log')

    def test_save_load_clear_roundtrip(self):
        dev_repo._save_sync_state('team/src', {'pid': 1234, 'status': 'running'})
        loaded = dev_repo._load_sync_state('team/src')
        self.assertEqual(loaded['pid'], 1234)
        self.assertEqual(loaded['status'], 'running')
        dev_repo._clear_sync_state('team/src')
        self.assertIsNone(dev_repo._load_sync_state('team/src'))

    def test_load_returns_none_when_missing(self):
        self.assertIsNone(dev_repo._load_sync_state('nope'))

    def test_format_duration(self):
        self.assertEqual(dev_repo._format_duration(5), '5s')
        self.assertEqual(dev_repo._format_duration(125), '2m 5s')
        self.assertEqual(dev_repo._format_duration(3725), '1h 2m')


class TestReportBackgroundSyncStatus(unittest.TestCase):

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix='dev_sync_state_'))
        self.patcher = patch.object(dev_repo, 'SYNC_STATE_DIR', self.tmpdir)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_no_state_returns_false(self):
        self.assertFalse(dev_repo._report_background_sync_status('team/src'))

    @patch('dev_cli.dev.repo._is_pid_alive', return_value=True)
    def test_running_alive_returns_true(self, _mock_alive):
        dev_repo._save_sync_state('team/src', {
            'pid': 1234, 'status': 'running', 'label': 'switching',
            'started_at': datetime.now(timezone.utc).isoformat(),
            'log_path': 'some/path.log',
        })
        self.assertTrue(dev_repo._report_background_sync_status('team/src'))
        self.assertIsNotNone(dev_repo._load_sync_state('team/src'))  # not cleared

    @patch('dev_cli.dev.repo._is_pid_alive', return_value=False)
    def test_running_dead_clears_state(self, _mock_alive):
        dev_repo._save_sync_state('team/src', {
            'pid': 1234, 'status': 'running', 'label': 'switching',
            'started_at': datetime.now(timezone.utc).isoformat(),
            'log_path': 'some/path.log',
        })
        self.assertFalse(dev_repo._report_background_sync_status('team/src'))
        self.assertIsNone(dev_repo._load_sync_state('team/src'))

    def test_succeeded_clears_state(self):
        dev_repo._save_sync_state('team/src', {
            'pid': 1234, 'status': 'succeeded', 'label': 'switching',
            'log_path': 'some/path.log',
        })
        self.assertFalse(dev_repo._report_background_sync_status('team/src'))
        self.assertIsNone(dev_repo._load_sync_state('team/src'))

    def test_failed_clears_state(self):
        dev_repo._save_sync_state('team/src', {
            'pid': 1234, 'status': 'failed', 'exit_code': 1,
            'label': 'switching', 'log_path': 'some/path.log',
        })
        self.assertFalse(dev_repo._report_background_sync_status('team/src'))
        self.assertIsNone(dev_repo._load_sync_state('team/src'))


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
        rc = dev_repo.cmd_bg_sync(self._payload([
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
        rc = dev_repo.cmd_bg_sync(self._payload([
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
        rc = dev_repo.cmd_bg_sync(self._payload([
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
        for target, value in (('dev_cli.dev.repo._clear_pinned_index_bits', []),
                              ('dev_cli.dev.repo._stash_before_switch', None)):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @patch('dev_cli.dev.repo._spawn_background_sync', return_value=99999)
    @patch('dev_cli.dev.repo._sync_state_paths', return_value=(Path('s.json'), Path('s.log')))
    @patch('dev_cli.dev.repo.get_default_branch', return_value='main')
    @patch('dev_cli.dev.repo.get_branch_age_days', return_value=30)
    @patch('dev_cli.dev.repo.get_current_branch', return_value='user/x/old')
    @patch('builtins.input', return_value='y')
    def test_slow_sync_spawns_bg_and_returns(self, _i, _c, _a, _d, _sp, mock_spawn):
        with patch('subprocess.run') as mock_run:
            dev_repo.check_stale_branch(Path('/tmp/repo'), 'team/src', slow_sync=True)
            mock_run.assert_not_called()
            mock_spawn.assert_called_once()
            ops = mock_spawn.call_args[0][1]
            self.assertEqual(len(ops), 3)
            # No sync hook when none configured
            self.assertTrue(all(op['argv'][0] == 'git' for op in ops))

    @patch('dev_cli.dev.repo._spawn_background_sync', return_value=99999)
    @patch('dev_cli.dev.repo._sync_state_paths', return_value=(Path('s.json'), Path('s.log')))
    @patch('dev_cli.dev.repo.get_default_branch', return_value='main')
    @patch('dev_cli.dev.repo.get_branch_age_days', return_value=30)
    @patch('dev_cli.dev.repo.get_current_branch', return_value='user/x/old')
    @patch('builtins.input', return_value='y')
    def test_slow_sync_with_sync_command_appends_op(self, _i, _c, _a, _d, _sp, mock_spawn):
        dev_repo.check_stale_branch(Path('/tmp/repo'), 'team/src',
                               slow_sync=True, sync_command='gclient sync -Df')
        ops = mock_spawn.call_args[0][1]
        self.assertEqual(len(ops), 4)
        self.assertEqual(ops[-1]['argv'], ['gclient', 'sync', '-Df'])
        # cwd should be parent of repo
        self.assertEqual(ops[-1]['cwd'], str(Path('/tmp/repo').parent))

    @patch('dev_cli.dev.repo.get_default_branch', return_value='main')
    @patch('dev_cli.dev.repo.get_branch_age_days', return_value=30)
    @patch('dev_cli.dev.repo.get_current_branch', return_value='user/x/old')
    @patch('builtins.input', return_value='y')
    @patch('subprocess.run')
    def test_no_slow_sync_runs_synchronously(self, mock_run, _i, _c, _a, _d):
        mock_run.return_value = type('R', (), {'returncode': 0})()
        dev_repo.check_stale_branch(Path('/tmp/repo'), 'team/src', slow_sync=False)
        self.assertEqual(mock_run.call_count, 3)

    @patch('dev_cli.dev.repo.get_default_branch', return_value='main')
    @patch('dev_cli.dev.repo.get_branch_age_days', return_value=30)
    @patch('dev_cli.dev.repo.get_current_branch', return_value='user/x/old')
    @patch('builtins.input', return_value='y')
    @patch('subprocess.run')
    def test_no_slow_sync_with_sync_command_runs_four(self, mock_run, _i, _c, _a, _d):
        mock_run.return_value = type('R', (), {'returncode': 0})()
        dev_repo.check_stale_branch(Path('/tmp/repo'), 'team/src',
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
        for target, value in (('dev_cli.dev.repo._clear_pinned_index_bits', []),
                              ('dev_cli.dev.repo._stash_before_switch', None)):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @patch('dev_cli.dev.repo.get_default_branch', return_value='main')
    @patch('dev_cli.dev.repo.get_branch_age_days', return_value=30)
    @patch('dev_cli.dev.repo.get_current_branch', return_value='user/x/old')
    @patch('builtins.input', side_effect=AssertionError('should not prompt'))
    @patch('subprocess.run')
    def test_assume_yes_switches_without_prompt(self, mock_run, _i, _c, _a, _d):
        mock_run.return_value = type('R', (), {'returncode': 0})()
        dev_repo.check_stale_branch(Path('/tmp/repo'), 'team/src', assume_yes=True)
        self.assertEqual(mock_run.call_count, 3)

    @patch('dev_cli.dev.repo.get_default_branch', return_value='main')
    @patch('dev_cli.dev.repo.get_branch_age_days', return_value=30)
    @patch('dev_cli.dev.repo.get_current_branch', return_value='user/x/old')
    @patch('builtins.input', side_effect=EOFError)
    @patch('subprocess.run')
    def test_without_force_eof_does_not_switch(self, mock_run, _i, _c, _a, _d):
        dev_repo.check_stale_branch(Path('/tmp/repo'), 'team/src')
        mock_run.assert_not_called()

    @patch('dev.emit_ok')
    @patch('dev.emit_error')
    @patch('dev_cli.dev.repo.get_default_branch', return_value='main')
    @patch('dev_cli.dev.repo.get_branch_age_days', return_value=30)
    @patch('dev_cli.dev.repo.get_current_branch', return_value='user/x/old')
    @patch('subprocess.run')
    def test_failed_op_reports_error_and_stops(self, mock_run, _c, _a, _d, mock_err, mock_ok):
        mock_run.return_value = type('R', (), {'returncode': 1})()
        dev_repo.check_stale_branch(Path('/tmp/repo'), 'team/src', assume_yes=True)
        self.assertEqual(mock_run.call_count, 1)
        mock_ok.assert_not_called()
        mock_err.assert_called_once()
        self.assertIn('user/x/old', mock_err.call_args[0][0])

    @patch('dev_cli.dev.repo._stash_before_switch', return_value='dev-sync user/x/old 2026-01-01 00:00:00')
    @patch('dev_cli.dev.repo._clear_pinned_index_bits', return_value=['pinned/skip.ts'])
    @patch('dev_cli.dev.repo.get_default_branch', return_value='main')
    @patch('dev_cli.dev.repo.get_branch_age_days', return_value=30)
    @patch('dev_cli.dev.repo.get_current_branch', return_value='user/x/old')
    @patch('subprocess.run')
    def test_unblocks_before_switching(self, mock_run, _c, _a, _d, mock_clear, mock_stash):
        mock_run.return_value = type('R', (), {'returncode': 0})()
        dev_repo.check_stale_branch(Path('/tmp/repo'), 'pump.ui', assume_yes=True)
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
            cleared = dev_repo._clear_pinned_index_bits(Path('/tmp/repo'))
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
            cleared = dev_repo._clear_pinned_index_bits(Path('/tmp/repo'))
        self.assertEqual(cleared, ['b.ts'])
        self.assertEqual(mock_run.call_count, 1)
        self.assertIn('--no-skip-worktree', mock_run.call_args[0][0])

    def test_no_pinned_files_runs_nothing(self):
        with patch('dev.run_git', return_value=(True, 'H a.txt\nH b.txt\n')), \
             patch('subprocess.run') as mock_run:
            self.assertEqual(dev_repo._clear_pinned_index_bits(Path('/tmp/repo')), [])
            mock_run.assert_not_called()

    def test_failed_update_index_reports_nothing_cleared(self):
        with patch('dev.run_git', return_value=(True, 'S a.txt\n')), \
             patch('subprocess.run') as mock_run:
            mock_run.return_value = type('R', (), {'returncode': 1})()
            self.assertEqual(dev_repo._clear_pinned_index_bits(Path('/tmp/repo')), [])


class TestStashBeforeSwitch(unittest.TestCase):
    """A forced checkout must park uncommitted work first."""

    def test_clean_tree_stashes_nothing(self):
        with patch('dev.run_git', return_value=(True, '')), \
             patch('subprocess.run') as mock_run:
            self.assertIsNone(dev_repo._stash_before_switch(Path('/tmp/repo'), 'user/x/old'))
            mock_run.assert_not_called()

    def test_dirty_tree_is_stashed_with_label(self):
        with patch('dev.run_git', return_value=(True, ' M a.txt')), \
             patch('subprocess.run') as mock_run:
            mock_run.return_value = type('R', (), {'returncode': 0})()
            label = dev_repo._stash_before_switch(Path('/tmp/repo'), 'user/x/old')
        self.assertIsNotNone(label)
        self.assertTrue(label.startswith('dev-sync user/x/old '))
        argv = mock_run.call_args[0][0]
        self.assertIn('stash', argv)
        self.assertIn('--include-untracked', argv)

    def test_failed_stash_returns_none(self):
        with patch('dev.run_git', return_value=(True, ' M a.txt')), \
             patch('subprocess.run') as mock_run:
            mock_run.return_value = type('R', (), {'returncode': 1})()
            self.assertIsNone(dev_repo._stash_before_switch(Path('/tmp/repo'), 'user/x/old'))


class TestSyncRepoLatest(unittest.TestCase):
    """Test _sync_repo_latest: safe fetch + default-branch update."""

    def setUp(self):
        changes = patch('dev_cli.dev.repo.get_dirty_paths', return_value=[])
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

    @patch('dev_cli.dev.repo.get_current_branch', return_value='main')
    @patch('dev_cli.dev.repo.get_default_branch', return_value='main')
    def test_on_default_clean_behind_resets(self, _d, _c):
        with patch('subprocess.run', side_effect=self._subproc()), \
             patch('dev.run_git', side_effect=self._rungit(origin_sha='aaa', local_sha='bbb')):
            status, default = dev_repo._sync_repo_latest(Path('/tmp/repo'))
        self.assertEqual((status, default), ('updated', 'main'))

    @patch('dev_cli.dev.repo.get_current_branch', return_value='main')
    @patch('dev_cli.dev.repo.get_default_branch', return_value='main')
    def test_on_default_up_to_date_is_current(self, _d, _c):
        with patch('subprocess.run', side_effect=self._subproc()), \
             patch('dev.run_git', side_effect=self._rungit(origin_sha='aaa', local_sha='aaa')):
            status, default = dev_repo._sync_repo_latest(Path('/tmp/repo'))
        self.assertEqual((status, default), ('current', 'main'))

    @patch('dev_cli.dev.repo.get_current_branch', return_value='main')
    @patch('dev_cli.dev.repo.get_default_branch', return_value='main')
    def test_on_default_dirty_is_not_reset(self, _d, _c):
        self.changes.return_value = ['f.py']
        reset_called = {'n': 0}

        def se(cmd, *a, **k):
            if 'reset' in cmd:
                reset_called['n'] += 1
            return type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()

        with patch('subprocess.run', side_effect=se), \
             patch('dev_cli.dev.repo.get_dirty_age_days', return_value=1), \
             patch('dev.run_git', side_effect=self._rungit(origin_sha='aaa', local_sha='bbb')):
            status, default = dev_repo._sync_repo_latest(Path('/tmp/repo'))
        self.assertEqual((status, default), ('dirty', 'main'))
        self.assertEqual(reset_called['n'], 0)

    @patch('dev_cli.dev.repo.get_current_branch', return_value='main')
    @patch('dev_cli.dev.repo.get_default_branch', return_value='main')
    def test_on_default_stale_dirty_is_stashed_then_reset(self, _d, _c):
        self.changes.side_effect = [['f.py'], []]
        calls = []

        def se(cmd, *a, **k):
            calls.append(cmd)
            return type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()

        with patch('subprocess.run', side_effect=se), \
             patch('dev_cli.dev.repo.get_dirty_age_days', return_value=dev_repo.STALE_DAYS), \
             patch('dev.run_git', side_effect=self._rungit(origin_sha='aaa', local_sha='bbb')):
            status, default = dev_repo._sync_repo_latest(Path('/tmp/repo'))
        self.assertEqual((status, default), ('reset', 'main'))
        stash = [c for c in calls if 'stash' in c]
        reset = [c for c in calls if 'reset' in c]
        self.assertEqual(len(stash), 1)
        self.assertIn('--include-untracked', stash[0])
        self.assertEqual(len(reset), 1)
        # The stash must happen before the reset, or the changes are gone.
        self.assertLess(calls.index(stash[0]), calls.index(reset[0]))

    @patch('dev_cli.dev.repo.get_current_branch', return_value='main')
    @patch('dev_cli.dev.repo.get_default_branch', return_value='main')
    def test_stale_dirty_at_origin_sha_is_stashed_without_reset(self, _d, _c):
        self.changes.side_effect = [['f.py'], []]
        calls = []

        def se(cmd, *a, **k):
            calls.append(cmd)
            return type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()

        with patch('subprocess.run', side_effect=se), \
             patch('dev_cli.dev.repo.get_dirty_age_days', return_value=99), \
             patch('dev.run_git', side_effect=self._rungit(origin_sha='aaa', local_sha='aaa')):
            status, default = dev_repo._sync_repo_latest(Path('/tmp/repo'))
        self.assertEqual((status, default), ('reset', 'main'))
        self.assertEqual(len([c for c in calls if 'stash' in c]), 1)
        self.assertEqual(len([c for c in calls if 'reset' in c]), 0)

    @patch('dev_cli.dev.repo.get_current_branch', return_value='main')
    @patch('dev_cli.dev.repo.get_default_branch', return_value='main')
    def test_stash_that_does_not_clean_tree_is_preserved(self, _d, _c):
        self.changes.side_effect = [['f.py'], ['still-dirty.py']]
        calls = []

        def se(cmd, *a, **k):
            calls.append(cmd)
            return type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()

        with patch('subprocess.run', side_effect=se), \
             patch('dev_cli.dev.repo.get_dirty_age_days', return_value=99), \
             patch('dev.run_git', side_effect=self._rungit(origin_sha='aaa', local_sha='bbb')):
            status, default = dev_repo._sync_repo_latest(Path('/tmp/repo'))

        self.assertEqual((status, default), ('stash-incomplete', 'main'))
        self.assertEqual(len([c for c in calls if 'stash' in c]), 1)
        self.assertEqual(len([c for c in calls if 'drop' in c]), 0)
        self.assertEqual(len([c for c in calls if 'reset' in c]), 0)

    @patch('dev_cli.dev.repo.get_current_branch', return_value='main')
    @patch('dev_cli.dev.repo.get_default_branch', return_value='main')
    def test_failed_inspection_never_resets_or_drops_stash(self, _d, _c):
        for changes in ([None], [['f.py'], None]):
            with self.subTest(changes=changes), \
                 patch('subprocess.run', side_effect=self._subproc()) as mock_run, \
                 patch('dev_cli.dev.repo.get_dirty_age_days', return_value=99), \
                 patch('dev.run_git', side_effect=self._rungit()):
                self.changes.side_effect = changes
                self.assertEqual(dev_repo._sync_repo_latest(Path('/tmp/repo')), ('failed', 'main'))
                self.assertFalse(any('reset' in c.args[0] or 'drop' in c.args[0]
                                     for c in mock_run.call_args_list))

    @patch('dev_cli.dev.repo.get_current_branch', return_value='main')
    @patch('dev_cli.dev.repo.get_default_branch', return_value='main')
    def test_failed_stash_does_not_reset(self, _d, _c):
        self.changes.return_value = ['f.py']
        calls = []

        def se(cmd, *a, **k):
            calls.append(cmd)
            rc = 1 if 'stash' in cmd else 0
            return type('R', (), {'returncode': rc, 'stdout': '', 'stderr': ''})()

        with patch('subprocess.run', side_effect=se), \
             patch('dev_cli.dev.repo.get_dirty_age_days', return_value=99), \
             patch('dev.run_git', side_effect=self._rungit(origin_sha='aaa', local_sha='bbb')):
            status, default = dev_repo._sync_repo_latest(Path('/tmp/repo'))
        self.assertEqual((status, default), ('stash-failed', 'main'))
        self.assertEqual(len([c for c in calls if 'reset' in c]), 0)

    @patch('dev_cli.dev.repo.get_current_branch', return_value='main')
    @patch('dev_cli.dev.repo.get_default_branch', return_value='main')
    def test_undatable_dirty_tree_is_not_reset(self, _d, _c):
        self.changes.return_value = ['gone.py']
        calls = []

        def se(cmd, *a, **k):
            calls.append(cmd)
            return type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()

        with patch('subprocess.run', side_effect=se), \
             patch('dev_cli.dev.repo.get_dirty_age_days', return_value=None), \
             patch('dev.run_git', side_effect=self._rungit(origin_sha='aaa', local_sha='bbb')):
            status, default = dev_repo._sync_repo_latest(Path('/tmp/repo'))
        self.assertEqual((status, default), ('dirty-unknown', 'main'))
        self.assertEqual(len([c for c in calls if 'reset' in c or 'stash' in c]), 0)

    @patch('dev_cli.dev.repo.get_current_branch', return_value='user/x/feat')
    @patch('dev_cli.dev.repo.get_default_branch', return_value='main')
    def test_on_feature_fastforwards_default(self, _d, _c):
        with patch('subprocess.run', side_effect=self._subproc(ff=0)), \
             patch('dev.run_git', side_effect=self._rungit(origin_sha='aaa', local_sha='bbb')):
            status, default = dev_repo._sync_repo_latest(Path('/tmp/repo'))
        self.assertEqual((status, default), ('updated', 'main'))

    @patch('dev_cli.dev.repo.get_current_branch', return_value='user/x/feat')
    @patch('dev_cli.dev.repo.get_default_branch', return_value='main')
    def test_on_feature_nonff_is_diverged(self, _d, _c):
        with patch('subprocess.run', side_effect=self._subproc(ff=1)), \
             patch('dev.run_git', side_effect=self._rungit(origin_sha='aaa', local_sha='bbb')):
            status, default = dev_repo._sync_repo_latest(Path('/tmp/repo'))
        self.assertEqual((status, default), ('diverged', 'main'))

    @patch('dev_cli.dev.repo.get_default_branch', return_value='main')
    def test_fetch_failure_is_failed(self, _d):
        with patch('subprocess.run', side_effect=self._subproc(fetch=1)):
            status, default = dev_repo._sync_repo_latest(Path('/tmp/repo'))
        self.assertEqual(status, 'failed')

    @patch('dev_cli.dev.repo.get_current_branch', return_value='mirror/main')
    def test_configured_default_is_passed_through(self, _c):
        with patch('subprocess.run', side_effect=self._subproc()), \
             patch('dev.run_git', side_effect=self._rungit(origin_sha='aaa', local_sha='bbb')), \
             patch('dev_cli.dev.repo.get_default_branch', return_value='mirror/main') as mock_default:
            status, default = dev_repo._sync_repo_latest(Path('/tmp/repo'), 'mirror/main')
        self.assertEqual((status, default), ('updated', 'mirror/main'))
        self.assertEqual(mock_default.call_args[0][1], 'mirror/main')


class TestGetDirtyPaths(unittest.TestCase):
    def _inspect(self, status, raw_sha='abc'):
        result = subprocess.CompletedProcess([], 0, os.fsencode(status), b'')
        with patch('subprocess.run', return_value=result), \
             patch('dev.run_git', side_effect=lambda repo, *args:
                   (True, '' if args[0] == 'rev-parse' else raw_sha)):
            return dev_repo.get_dirty_paths(Path('/tmp/repo'))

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
            self.assertEqual(dev_repo.get_dirty_paths(Path('/tmp/repo')), [])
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
                self.assertIsNone(dev_repo.get_dirty_paths(Path('/tmp/repo')))
                self.assertIn('[X]', output.getvalue())
        for error in (OSError('cannot run git'), subprocess.TimeoutExpired('git', 30)):
            with self.subTest(error=error), patch('subprocess.run', side_effect=error), \
                 patch('sys.stderr', new_callable=StringIO):
                self.assertIsNone(dev_repo.get_dirty_paths(Path('/tmp/repo')))

    def test_hash_failure_is_not_treated_as_clean(self):
        result = subprocess.CompletedProcess(
            [], 0, b'1 .M N... 100644 100644 100644 abc abc file.cs\0', b'')
        with patch('subprocess.run', return_value=result), \
             patch('dev.run_git', side_effect=[(True, ''), (False, '')]), \
             patch('sys.stderr', new_callable=StringIO):
            self.assertIsNone(dev_repo.get_dirty_paths(Path('/tmp/repo')))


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
        self.assertEqual(dev_repo.get_dirty_paths(self.repo), [])
        self.assertEqual(dev_repo._sync_repo_latest(self.repo), ('updated', 'main'))
        self.assertEqual(self._git(self.repo, 'rev-parse', 'HEAD'),
                         self._git(self.upstream, 'rev-parse', 'HEAD'))
        mtime = (self.repo / 'sample.cs').stat().st_mtime_ns
        self.assertEqual(dev_repo._sync_repo_latest(self.repo), ('current', 'main'))
        self.assertEqual((self.repo / 'sample.cs').stat().st_mtime_ns, mtime)
        self.assertEqual(self._git(self.repo, 'stash', 'list'), b'')

    def test_renamed_remote_default_preserves_current_branch(self):
        self._git(self.upstream, 'branch', '-m', 'main', 'master')
        self.assertEqual(dev_repo._sync_repo_latest(self.repo), ('updated', 'master'))
        self.assertEqual(self._git(self.repo, 'rev-parse', 'HEAD'), self.initial)
        self.assertEqual(self._git(self.repo, 'branch', '--show-current'), b'main\n')
        self.assertEqual(self._git(self.repo, 'rev-parse', 'master'),
                         self._git(self.upstream, 'rev-parse', 'HEAD'))
        self.assertEqual(dev_repo._sync_repo_latest(self.repo), ('current', 'master'))

    def test_real_edits_including_line_endings_are_protected(self):
        for contents in (b'class Changed {}\r\n', b'class Sample {}\n', b'class Sample {} \r\n'):
            with self.subTest(contents=contents):
                (self.repo / 'sample.cs').write_bytes(contents)
                self.assertEqual(dev_repo._sync_repo_latest(self.repo), ('dirty', 'main'))
                self.assertEqual((self.repo / 'sample.cs').read_bytes(), contents)
                self.assertEqual(self._git(self.repo, 'rev-parse', 'HEAD'), self.initial)
                self.assertEqual(self._git(self.repo, 'stash', 'list'), b'')

    def test_staged_and_untracked_work_is_protected(self):
        self._git(self.repo, 'config', 'status.showUntrackedFiles', 'no')
        self._git(self.repo, 'add', '--renormalize', 'sample.cs')
        (self.repo / 'new.txt').write_bytes(b'untracked\n')
        self.assertEqual(set(dev_repo.get_dirty_paths(self.repo)), {'sample.cs', 'new.txt'})
        self.assertEqual(dev_repo._sync_repo_latest(self.repo), ('dirty', 'main'))
        self.assertEqual(self._git(self.repo, 'rev-parse', 'HEAD'), self.initial)
        self.assertEqual((self.repo / 'new.txt').read_bytes(), b'untracked\n')
        self.assertIn(b'sample.cs', self._git(self.repo, 'diff', '--cached', '--name-only'))

    def test_stale_real_work_ignores_recent_phantom_timestamp_and_keeps_stash(self):
        old_time = time.time() - 40 * 86400
        for name in ('notes.txt', 'new.txt'):
            (self.repo / name).write_bytes(b'local work\n')
            os.utime(self.repo / name, (old_time, old_time))
        self.assertEqual(dev_repo.get_dirty_age_days(self.repo), 40)
        self.assertEqual(dev_repo._sync_repo_latest(self.repo), ('reset', 'main'))
        self.assertEqual((self.repo / 'notes.txt').read_bytes(), b'upstream\n')
        self.assertFalse((self.repo / 'new.txt').exists())
        self.assertEqual(self._git(self.repo, 'show', 'stash@{0}:notes.txt'), b'local work\n')
        self.assertEqual(self._git(self.repo, 'show', 'stash@{0}^3:new.txt'), b'local work\n')
        stash = self._git(self.repo, 'rev-parse', 'refs/stash')
        self.assertEqual(dev_repo._sync_repo_latest(self.repo), ('current', 'main'))
        self.assertEqual(self._git(self.repo, 'rev-parse', 'refs/stash'), stash)

    def test_sync_from_subdirectory_uses_relative_paths_regardless_of_config(self):
        nested = self.repo / 'nested'
        nested.mkdir()
        self._git(self.repo, 'config', 'status.relativePaths', 'false')
        self.assertEqual(dev_repo.get_dirty_paths(nested), [])
        (self.repo / 'notes.txt').write_bytes(b'local work\n')
        self.assertEqual(dev_repo.get_dirty_paths(nested), ['../notes.txt'])
        self.assertEqual(dev_repo._sync_repo_latest(nested), ('dirty', 'main'))
        self.assertEqual(self._git(self.repo, 'rev-parse', 'HEAD'), self.initial)
        self.assertEqual((self.repo / 'notes.txt').read_bytes(), b'local work\n')

    def test_repo_sync_command_reports_success_and_specific_skip_reasons(self):
        config = {'repos': [{'path': 'repo', 'remoteUrl': str(self.upstream)}]}
        with patch('dev_cli.dev.repo._self_update'), patch('dev_cli.dev.repo.sync_rcfiles_push'), \
             patch('dev.load_config', return_value=config), \
             patch('dev.get_base_path', return_value=str(self.root)), \
             patch('dev_cli.dev.repo._report_background_sync_status', return_value=False), \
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
                     patch('dev_cli.dev.repo._sync_repo_latest', return_value=(status, 'main')):
                    output.seek(0)
                    output.truncate(0)
                    self.assertEqual(dev.main(), 0)
                    self.assertIn(f'[WARN] repo ({reason}; default not reset)', output.getvalue())
                    self.assertIn('Synced: 0 | Skipped: 1 | Failed: 0', output.getvalue())
                    if status != 'dirty':
                        self.assertNotIn('newer than', output.getvalue())

    def test_repo_sync_command_returns_failure_for_failed_update(self):
        config = {'repos': [{'path': 'repo', 'remoteUrl': str(self.upstream)}]}
        with patch('dev_cli.dev.repo.sync_rcfiles_push', return_value=True), \
             patch('dev.load_config', return_value=config), \
             patch('dev.get_base_path', return_value=str(self.root)), \
             patch('dev_cli.dev.repo._report_background_sync_status', return_value=False), \
             patch('dev_cli.dev.repo._sync_repo_latest', return_value=('failed', None)), \
             patch('dev_cli.dev.repo.check_stale_branch'), \
             patch('sys.stdout', new_callable=StringIO) as output:
            self.assertEqual(dev_repo.cmd_repo_sync(argparse.Namespace()), 1)
            self.assertIn('Synced: 0 | Skipped: 0 | Failed: 1', output.getvalue())

    def test_repo_sync_command_returns_failure_for_failed_clone(self):
        config = {'repos': [{'path': 'missing', 'remoteUrl': str(self.upstream)}]}
        with patch('dev_cli.dev.repo.sync_rcfiles_push', return_value=True), \
             patch('dev.load_config', return_value=config), \
             patch('dev.get_base_path', return_value=str(self.root)), \
             patch('dev_cli.dev.repo._report_background_sync_status', return_value=False), \
             patch('dev.confirm', return_value=True), \
             patch('dev.subprocess.run', return_value=subprocess.CompletedProcess([], 1)), \
             patch('sys.stdout', new_callable=StringIO) as output:
            self.assertEqual(dev_repo.cmd_repo_sync(argparse.Namespace()), 1)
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
        with patch('dev_cli.dev.repo.get_dirty_paths', return_value=[]):
            self.assertIsNone(dev_repo.get_dirty_age_days(Path(self.tmp)))

    def test_uses_newest_change(self):
        self._touch('old.py', 90)
        self._touch('new.py', 2)
        with patch('dev_cli.dev.repo.get_dirty_paths', return_value=['old.py', 'new.py']):
            self.assertEqual(dev_repo.get_dirty_age_days(Path(self.tmp)), 2)

    def test_supplied_paths_do_not_repeat_inspection(self):
        self._touch('old.py', 40)
        self._touch('other.py', 80)
        with patch('dev_cli.dev.repo.get_dirty_paths') as mock_paths:
            self.assertEqual(dev_repo.get_dirty_age_days(Path(self.tmp), ['old.py', 'other.py']), 40)
        mock_paths.assert_not_called()

    def test_stale_change_reports_its_age(self):
        self._touch('old.py', 40)
        with patch('dev_cli.dev.repo.get_dirty_paths', return_value=['old.py']):
            self.assertEqual(dev_repo.get_dirty_age_days(Path(self.tmp)), 40)

    def test_rename_uses_destination_path(self):
        self._touch('new.py', 30)
        with patch('dev_cli.dev.repo.get_dirty_paths', return_value=['new.py']):
            self.assertEqual(dev_repo.get_dirty_age_days(Path(self.tmp)), 30)

    def test_deletions_only_is_none(self):
        with patch('dev_cli.dev.repo.get_dirty_paths', return_value=['gone.py']):
            self.assertIsNone(dev_repo.get_dirty_age_days(Path(self.tmp)))

    def test_spaced_path(self):
        self._touch('spaced name.py', 25)
        with patch('dev_cli.dev.repo.get_dirty_paths', return_value=['spaced name.py']):
            self.assertEqual(dev_repo.get_dirty_age_days(Path(self.tmp)), 25)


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
            self.assertEqual(dev_repo.get_default_branch(Path('/tmp/repo'), 'mirror/main'), 'mirror/main')

    def test_missing_configured_branch_falls_back_to_origin_head(self):
        with patch('dev.run_git', side_effect=self._rungit({'master'})):
            self.assertEqual(dev_repo.get_default_branch(Path('/tmp/repo'), 'mirror/main'), 'master')

    def test_no_configured_branch_uses_origin_head(self):
        with patch('dev.run_git', side_effect=self._rungit({'master'})):
            self.assertEqual(dev_repo.get_default_branch(Path('/tmp/repo')), 'master')

    def test_falls_back_to_main_when_no_origin_head(self):
        with patch('dev.run_git', side_effect=self._rungit({'main'}, origin_head='')):
            self.assertEqual(dev_repo.get_default_branch(Path('/tmp/repo')), 'main')

    def test_stale_origin_head_falls_back_to_existing_branch(self):
        with patch('dev.run_git', side_effect=self._rungit(
                {'master'}, origin_head='refs/remotes/origin/main')):
            self.assertEqual(dev_repo.get_default_branch(Path('/tmp/repo')), 'master')

    def test_stale_origin_head_without_fallback_returns_none(self):
        with patch('dev.run_git', side_effect=self._rungit(set())):
            self.assertIsNone(dev_repo.get_default_branch(Path('/tmp/repo')))


class TestCheckStaleBranchConfiguredDefault(unittest.TestCase):
    """A mirror/* branch is only exempt from the stale prompt when it is not the default."""

    def setUp(self):
        for target, value in (('dev_cli.dev.repo._clear_pinned_index_bits', []),
                              ('dev_cli.dev.repo._stash_before_switch', None)):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @patch('dev_cli.dev.repo.get_branch_age_days', return_value=365)
    @patch('dev_cli.dev.repo.get_current_branch', return_value='mirror/main')
    @patch('builtins.input', return_value='y')
    @patch('subprocess.run')
    def test_configured_mirror_default_is_not_prompted(self, mock_run, _i, _c, _a):
        with patch('dev_cli.dev.repo.get_default_branch', return_value='mirror/main'):
            dev_repo.check_stale_branch(Path('/tmp/repo'), 'bigrepo.infra',
                                   default_branch='mirror/main')
        mock_run.assert_not_called()

    @patch('dev_cli.dev.repo.get_branch_age_days', return_value=365)
    @patch('dev_cli.dev.repo.get_current_branch', return_value='mirror/old')
    @patch('builtins.input', return_value='y')
    @patch('subprocess.run')
    def test_other_mirror_branch_still_exempt(self, mock_run, _i, _c, _a):
        with patch('dev_cli.dev.repo.get_default_branch', return_value='mirror/main'):
            dev_repo.check_stale_branch(Path('/tmp/repo'), 'bigrepo.infra',
                                   default_branch='mirror/main')
        mock_run.assert_not_called()

    @patch('dev_cli.dev.repo.get_branch_age_days', return_value=365)
    @patch('dev_cli.dev.repo.get_current_branch', return_value='user/x/old')
    @patch('builtins.input', return_value='y')
    @patch('subprocess.run')
    def test_feature_branch_switches_to_configured_default(self, mock_run, _i, _c, _a):
        mock_run.return_value = type('R', (), {'returncode': 0})()
        with patch('dev_cli.dev.repo.get_default_branch', return_value='mirror/main'):
            dev_repo.check_stale_branch(Path('/tmp/repo'), 'bigrepo.infra',
                                   default_branch='mirror/main')
        self.assertEqual(mock_run.call_count, 3)
        self.assertIn('mirror/main', mock_run.call_args_list[1].args[0])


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
            pr_commands._delete_pr_tag('http://x')  # an empty successful body is not an error
            self.assertTrue(dev_repo._abandon_ado_pr(('org', 'proj', 'repo'), 7))
        with patch('urllib.request.urlopen', side_effect=self.rejection(403)), \
                patch('dev.subprocess.run', return_value=subprocess.CompletedProcess([], 0, 'abc\n', '')):
            self.assertEqual(dev_repo._delete_ado_branch(('org', 'proj', 'repo'), 'b', '.'), (False, 'HTTP 403'))
        with patch('urllib.request.urlopen', side_effect=dev.urllib.error.URLError('down')):
            self.assertFalse(dev_repo._abandon_ado_pr(('org', 'proj', 'repo'), 7))
            with self.assertRaises(OSError):
                pr_commands._delete_pr_tag('http://x')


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


if __name__ == '__main__':
    unittest.main(verbosity=2, buffer=True)

"""Network-free tests for AI provider setup and the bundled skills link."""

from contextlib import redirect_stderr
from datetime import date
import http.client
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch
import urllib.error

from dev_cli.ai import cli
from dev_cli.core.config import expand_config_path
import dev
from tests.core.test_checkouts import CheckoutTestCase
from tests import ROOT
from dev_cli.core import dev_config
from dev_cli.core import terminal


class TestAI(unittest.TestCase):
    def setUp(self):
        fixtures = ROOT / '.dev_temp' / 'ai-tests'
        fixtures.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=fixtures)
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.dev = SimpleNamespace(
            get_base_path=Mock(return_value=self.home),
            emit_ok=Mock(), emit_info=Mock(), emit_warn=Mock(), emit_error=Mock())
        # The commands report and resolve the workspace through these, so each mock stands in where it lives.
        for name in ('emit_ok', 'emit_info', 'emit_warn', 'emit_error'):
            self.enterContext(patch.object(terminal, name, getattr(self.dev, name)))
        self.enterContext(patch.object(dev_config, 'get_base_path', self.dev.get_base_path))
        self.enterContext(patch.object(cli.Path, 'home', return_value=self.home))
        self.enterContext(patch.object(cli.checkouts, '_git', return_value=None))
        self.enterContext(patch.dict(os.environ, {
            'LOCALAPPDATA': str(self.home / 'local'),
            'ProgramFiles': str(self.home / 'programs'),
        }))
        self.enterContext(patch.object(cli.platform, 'system', return_value=cli.platform.system()))
        self.run = self.enterContext(patch.object(
            cli.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'Copilot 1.0', '')))
        self.which = self.enterContext(patch.object(cli.shutil, 'which', return_value=None))
        self.download = self.enterContext(patch.object(cli.urllib.request, 'urlopen'))
        self.download.return_value.__enter__.return_value.read.return_value = b'echo native installer'
        self.link = self.home / '.agents' / 'skills'
        self.personal = self.home / '.copilot' / 'skills'
        self.config = {'ai': {'provider': 'ghcopilot'}}

    def setup_existing(self):
        self.which.side_effect = lambda name: 'copilot' if name == 'copilot' else None
        return self.setup_ai(self.config)

    @staticmethod
    def process(status):
        """Return a fake Copilot process usable as a context manager."""
        process = MagicMock(returncode=status)
        process.__enter__.return_value = process
        process.wait.return_value = status
        return process

    def launched(self):
        """Return the last Copilot launch and its run options."""
        return self.run.call_args.args[0], self.run.call_args.kwargs

    def reset_launches(self):
        self.run.reset_mock()

    def setup_ai(self, config):
        return cli.setup_ai(config)

    def linked(self):
        return os.path.lexists(self.link)

    def bundles(self, *names):
        bundled = self.home / 'bundled'
        for name in names:
            directory = bundled / name
            directory.mkdir(parents=True)
            (directory / 'SKILL.md').write_text(f'# {name}\n', encoding='utf-8')
        self.enterContext(patch.object(cli, 'bundled_skills', return_value=bundled))
        return bundled

    def test_opt_out_does_not_touch_ai_files_or_download(self):
        for config in ({'ai': {'provider': 'none'}}, {'ai': {'provider': 'none', 'skills': True}}):
            with self.subTest(config=config), patch.object(cli.Path, 'home') as home:
                self.assertEqual(self.setup_ai(config), 0)
                home.assert_not_called()
        self.run.assert_not_called()
        self.which.assert_not_called()
        self.download.assert_not_called()
        self.assertEqual(list(self.home.iterdir()), [])

    def test_missing_provider_defaults_to_copilot(self):
        for config, skills in (({}, True), ({'ai': {}}, True), ({'ai': {'skills': False}}, False)):
            with self.subTest(config=config), patch.dict(
                    cli.PROVIDERS, {'ghcopilot': Mock()}) as providers:
                self.assertEqual(self.setup_ai(config), 0)
                providers['ghcopilot'].assert_called_once_with(skills)

    def test_claude_reaches_unimplemented_handler_without_copilot_side_effects(self):
        with patch.object(cli, 'bundled_skills') as bundled, patch.object(cli.Path, 'home') as home:
            self.assertEqual(self.setup_ai({'ai': {'provider': 'claude'}}), 1)
            bundled.assert_not_called()
            home.assert_not_called()
        self.assertIn('Claude setup is not implemented', self.dev.emit_error.call_args.args[0])
        self.run.assert_not_called()
        self.which.assert_not_called()
        self.download.assert_not_called()

    def test_disabled_skills_verify_copilot_without_touching_skill_files(self):
        self.config['ai']['skills'] = False
        with patch.object(cli, 'bundled_skills') as bundled, patch.object(cli.Path, 'home') as home:
            self.assertEqual(self.setup_existing(), 0)
            bundled.assert_not_called()
            home.assert_not_called()
        self.run.assert_called_once()
        self.assertEqual(list(self.home.iterdir()), [])

    def test_disabled_skills_still_install_selected_provider(self):
        self.config['ai']['skills'] = False
        with patch.object(cli, '_install_copilot', return_value='installed-copilot') as install:
            self.assertEqual(self.setup_ai(self.config), 0)
            install.assert_called_once_with()
        self.assertFalse(self.linked())

    def test_invalid_skills_values_fail_before_commands_or_file_writes(self):
        for provider in ('none', 'ghcopilot'):
            for value in (None, 'yes', 1, {}, 'dev-cli', ['dev-cli'], []):
                with self.subTest(provider=provider, value=value):
                    self.assertEqual(self.setup_ai({'ai': {'provider': provider, 'skills': value}}), 1)
                    self.assertIn('ai.skills must be', self.dev.emit_error.call_args.args[0])
        self.run.assert_not_called()
        self.which.assert_not_called()
        self.download.assert_not_called()
        self.assertEqual(list(self.home.iterdir()), [])

    def test_invalid_choices_are_explicit_errors(self):
        choices = [
            [], {'ai': None}, {'ai': 'ghcopilot'}, {'ai': []},
            {'ai': {'provider': 'other'}}, {'ai': {'provider': None}},
            {'ai': {'provider': []}}, {'ai': {'provider': 'none', 'unexpected': True}},
            {'ai': {'models': []}}, {'ai': {'models': {'high': ''}}}, {'ai': {'models': {'high': None}}},
            {'ai': {'defaultModel': 'missing'}}, {'ai': {'models': {'high': 'm'}, 'defaultModel': 'low'}},
            {'ai': {'continueModel': 'missing'}}, {'ai': {'chat': {'team': 'x'}}},
        ]
        for config in choices:
            with self.subTest(config=config):
                self.assertEqual(self.setup_ai(config), 1)
        self.assertEqual(self.dev.emit_error.call_count, len(choices))
        self.run.assert_not_called()
        self.download.assert_not_called()

    def test_existing_command_is_verified_without_installing(self):
        self.assertEqual(self.setup_existing(), 0)
        self.run.assert_called_once_with(
            ['copilot', '--version'], capture_output=True, text=True, timeout=30)
        self.download.assert_not_called()
        self.assertTrue(cli._same_path(self.link, cli.bundled_skills()))
        self.assertIn('Authentication was not changed', self.dev.emit_info.call_args.args[0])

    def test_non_runnable_existing_command_is_an_error(self):
        self.run.return_value.returncode = 7
        self.assertEqual(self.setup_existing(), 1)
        self.assertFalse(self.linked())
        self.download.assert_not_called()

    def test_windows_uses_winget_and_verifies_installed_command(self):
        self.which.side_effect = lambda name: 'winget.exe' if name == 'winget' else None
        with patch.object(cli.platform, 'system', return_value='Windows'), \
                patch.object(cli, '_copilot_command', side_effect=[None, 'installed-copilot.exe']):
            self.assertEqual(self.setup_ai(self.config), 0)
        install, verify = self.run.call_args_list
        self.assertEqual(install.args[0][:4], ['winget.exe', 'install', '--id', 'GitHub.Copilot'])
        self.assertIn('--disable-interactivity', install.args[0])
        self.assertEqual(verify.args[0], ['installed-copilot.exe', '--version'])
        self.download.assert_not_called()

    def test_windows_missing_winget_is_actionable(self):
        with patch.object(cli.platform, 'system', return_value='Windows'):
            self.assertEqual(self.setup_ai(self.config), 1)
        self.assertIn('WinGet is required', self.dev.emit_error.call_args.args[0])
        self.run.assert_not_called()

    def test_unix_uses_official_native_installer_without_node(self):
        self.which.side_effect = lambda name: name if name in ('bash', 'curl') else None
        for system in ('Linux', 'Darwin'):
            with self.subTest(system=system), \
                    patch.object(cli.platform, 'system', return_value=system), \
                    patch.object(cli, '_copilot_command', side_effect=[None, 'installed-copilot']):
                self.assertEqual(self.setup_ai(self.config), 0)
                install, verify = self.run.call_args_list[-2:]
                self.assertEqual(install.args[0], ['bash'])
                self.assertEqual(install.kwargs['input'], b'echo native installer')
                self.assertEqual(install.kwargs['env']['PREFIX'], str(self.home / '.local'))
                self.assertTrue(install.kwargs['env']['PATH'].startswith(str(self.home / '.local' / 'bin')))
                self.assertEqual(verify.args[0], ['installed-copilot', '--version'])
        self.download.assert_called_with(cli.COPILOT_INSTALL_URL, timeout=60)

    def test_unix_missing_prerequisite_fails_without_download(self):
        with patch.object(cli.platform, 'system', return_value='Linux'):
            self.assertEqual(self.setup_ai(self.config), 1)
        self.run.assert_not_called()
        self.download.assert_not_called()

    def test_installer_failure_and_missing_executable_are_not_success(self):
        self.which.side_effect = lambda name: 'winget' if name == 'winget' else None
        for failure in (subprocess.CalledProcessError(8, 'winget'), None):
            with self.subTest(failure=failure), \
                    patch.object(cli.platform, 'system', return_value='Windows'), \
                    patch.object(cli, '_copilot_command', return_value=None):
                self.run.side_effect = failure
                self.assertEqual(self.setup_ai(self.config), 1)
                self.assertFalse(self.linked())

    def test_installer_success_with_broken_executable_fails(self):
        self.which.side_effect = lambda name: 'winget' if name == 'winget' else None
        self.run.side_effect = [subprocess.CompletedProcess([], 0), subprocess.CompletedProcess([], 9)]
        with patch.object(cli.platform, 'system', return_value='Windows'), \
                patch.object(cli, '_copilot_command', side_effect=[None, 'broken-copilot']):
            self.assertEqual(self.setup_ai(self.config), 1)
        self.assertFalse(self.linked())

    def test_download_failure_is_reported(self):
        self.which.side_effect = lambda name: name if name in ('bash', 'wget') else None
        self.download.side_effect = urllib.error.URLError('offline fixture')
        with patch.object(cli.platform, 'system', return_value='Darwin'):
            self.assertEqual(self.setup_ai(self.config), 1)
        self.run.assert_not_called()
        self.assertIn('offline fixture', self.dev.emit_error.call_args.args[0])

    def test_incomplete_installer_download_does_not_execute(self):
        self.which.side_effect = lambda name: name if name in ('bash', 'curl') else None
        self.download.return_value.__enter__.return_value.read.side_effect = http.client.IncompleteRead(b'partial')
        with patch.object(cli.platform, 'system', return_value='Linux'):
            self.assertEqual(self.setup_ai(self.config), 1)
        self.run.assert_not_called()

    def test_timeout_and_launch_error_are_reported(self):
        for error in (subprocess.TimeoutExpired('copilot', 30), OSError('not executable')):
            with self.subTest(error=error):
                self.run.side_effect = error
                self.assertEqual(self.setup_existing(), 1)
        self.assertFalse(self.linked())

    def test_missing_path_entry_is_discovered(self):
        for system in ('Windows', 'Linux'):
            with self.subTest(system=system), \
                    patch.object(cli.platform, 'system', return_value=system), \
                    patch.dict(os.environ, {'LOCALAPPDATA': str(self.home / 'local')}):
                target = self.home / 'local' / 'Microsoft' / 'WinGet' / 'Links' / 'copilot.exe' \
                    if system == 'Windows' else self.home / '.local' / 'bin' / 'copilot'
                target.parent.mkdir(parents=True)
                target.write_bytes(b'fixture')
                self.assertEqual(cli._copilot_command(), str(target))

    def test_windows_winget_package_is_discovered_before_path_refresh(self):
        target = self.home / 'local' / 'Microsoft' / 'WinGet' / 'Packages' / \
            'GitHub.Copilot_Microsoft.Winget.Source_fixture' / 'copilot.exe'
        target.parent.mkdir(parents=True)
        target.write_bytes(b'fixture')
        with patch.object(cli.platform, 'system', return_value='Windows'):
            self.assertEqual(cli._copilot_command(), str(target))

    def test_links_bundled_skills_idempotently(self):
        bundled = self.bundles('dev-cli', 'release-notes')
        self.assertEqual(self.setup_existing(), 0)
        self.assertTrue(cli._is_link(self.link))
        self.assertTrue(cli._same_path(self.link, bundled))
        self.assertEqual((self.link / 'release-notes' / 'SKILL.md').read_text(), '# release-notes\n')
        (bundled / 'added').mkdir()
        (bundled / 'added' / 'SKILL.md').write_text('# added\n', encoding='utf-8')
        self.assertEqual(self.setup_existing(), 0)
        self.assertTrue((self.link / 'added' / 'SKILL.md').is_file())
        self.assertTrue(any('Bundled skills are linked' in call.args[0]
                            for call in self.dev.emit_ok.call_args_list))
        self.dev.emit_warn.assert_not_called()
        self.assertFalse(self.personal.exists())

    def test_existing_directory_is_preserved(self):
        self.bundles('dev-cli')
        (self.link / 'mine').mkdir(parents=True)
        (self.link / 'mine' / 'SKILL.md').write_text('mine', encoding='utf-8')
        self.assertEqual(self.setup_existing(), 0)
        self.assertFalse(cli._is_link(self.link))
        self.assertEqual((self.link / 'mine' / 'SKILL.md').read_text(), 'mine')
        self.assertIn('Preserving existing', self.dev.emit_warn.call_args.args[0])

    def test_link_to_another_directory_is_preserved(self):
        self.bundles('dev-cli')
        other = self.home / 'other skills'
        other.mkdir()
        self.link.parent.mkdir()
        cli._create_directory_link(self.link, other)
        self.assertEqual(self.setup_existing(), 0)
        self.assertTrue(cli._same_path(self.link, other))
        self.assertIn('links elsewhere', self.dev.emit_warn.call_args.args[0])

    def test_personal_skill_with_bundled_name_is_untouched(self):
        self.bundles('dev-cli')
        (self.personal / 'dev-cli').mkdir(parents=True)
        (self.personal / 'dev-cli' / 'SKILL.md').write_text('personal', encoding='utf-8')
        (self.personal / 'private').mkdir()
        self.assertEqual(self.setup_existing(), 0)
        self.assertEqual((self.personal / 'dev-cli' / 'SKILL.md').read_text(), 'personal')
        self.assertTrue((self.personal / 'private').is_dir())
        self.assertIn('takes precedence', self.dev.emit_warn.call_args.args[0])

    def test_profile_skill_hidden_by_a_bundled_skill_is_reported(self):
        self.bundles('dev-cli')
        for name in ('dev-cli', 'private'):
            skill = self.home / 'dev_ai' / 'default' / 'skills' / name
            skill.mkdir(parents=True)
            (skill / 'SKILL.md').write_text(name, encoding='utf-8')
        self.assertEqual(self.setup_existing(), 0)
        self.assertEqual(self.dev.emit_warn.call_count, 1)
        self.assertIn('Bundled dev-cli skill hides', self.dev.emit_warn.call_args.args[0])

    def test_default_profile_skills_are_linked_as_personal_skills(self):
        self.bundles('dev-cli')
        profile = self.home / 'dev_ai' / 'default' / 'skills'
        (profile / 'track-work').mkdir(parents=True)
        (profile / 'track-work' / 'SKILL.md').write_text('# track-work\n', encoding='utf-8')
        self.assertEqual(self.setup_existing(), 0)
        self.assertTrue(cli._is_link(self.personal))
        self.assertTrue(cli._same_path(self.personal, profile))
        self.assertEqual(self.setup_existing(), 0)
        self.assertTrue(any('Profile skills are linked' in call.args[0] for call in self.dev.emit_ok.call_args_list))
        self.dev.emit_warn.assert_not_called()

    def test_default_profile_extensions_are_linked_as_user_extensions(self):
        self.bundles('dev-cli')
        extensions = self.home / 'dev_ai' / 'default' / 'extensions'
        (extensions / 'guard').mkdir(parents=True)
        self.assertEqual(self.setup_existing(), 0)
        link = self.home / '.copilot' / 'extensions'
        self.assertTrue(cli._is_link(link) and cli._same_path(link, extensions))
        self.assertEqual(self.setup_existing(), 0)
        self.assertTrue(any('Profile extensions are linked' in call.args[0] for call in self.dev.emit_ok.call_args_list))

    def test_default_profile_agents_are_linked_and_an_empty_folder_gives_way(self):
        self.bundles('dev-cli')
        agents = self.home / 'dev_ai' / 'default' / '.github' / 'agents'
        agents.mkdir(parents=True)
        (agents / 'alfa.agent.md').write_text('---\nname: Alfa\n---\n', encoding='utf-8')
        link = self.home / '.copilot' / 'agents'
        link.mkdir(parents=True)  # an empty folder, as a new machine's app may leave
        self.assertEqual(self.setup_existing(), 0)
        self.assertTrue(cli._is_link(link) and cli._same_path(link, agents))
        self.assertTrue((link / 'alfa.agent.md').is_file())
        self.dev.emit_warn.assert_not_called()

    def test_link_failure_returns_error(self):
        with patch.object(cli, '_create_directory_link', side_effect=OSError('read-only fixture')):
            self.assertEqual(self.setup_existing(), 1)
        self.assertIn('read-only fixture', self.dev.emit_error.call_args.args[0])

    def test_auth_settings_are_not_modified(self):
        settings = self.home / '.copilot' / 'config.json'
        settings.parent.mkdir()
        settings.write_text('{"user_setting": "keep"}', encoding='utf-8')
        self.assertEqual(self.setup_existing(), 0)
        self.assertEqual(settings.read_text(), '{"user_setting": "keep"}')

    def test_chat_defaults_to_interactive_copilot_with_yolo_from_workspace_root(self):
        arguments = ['--resume', '-p', 'space and "quotes"', '', '--', '*']
        workspace = self.home / 'workspace root'
        workspace.mkdir()
        self.which.return_value = 'native-copilot'
        self.run.return_value.returncode = 23
        for config in ({}, self.config):
            with self.subTest(config=config):
                self.run.reset_mock()
                self.assertEqual(cli.run_chat(config, arguments, workspace), 23)
                self.run.assert_called_once_with(
                    ['native-copilot', '--allow-all', '--mode', 'interactive', '--add-dir', str(workspace), *arguments],
                    cwd=workspace, check=False)
        self.download.assert_not_called()

    def test_chat_resolves_model_tiers(self):
        self.which.return_value = 'native-copilot'
        self.run.return_value.returncode = 0
        tiered = {'models': {'high': 'strong-model'}, 'defaultModel': 'high'}
        split = {'models': {'fast': 'fast-model', 'high': 'strong-model'},
                 'defaultModel': 'fast', 'continueModel': 'high'}
        for options, arguments, model, rest in (
                ({}, ['auto', '-p', 'x'], ['--model', 'auto'], ['-p', 'x']),
                ({}, ['high'], [], ['high']),
                (tiered, [], ['--model', 'strong-model'], []),
                (tiered, ['-c'], [], ['--continue']),
                (tiered, ['high', '-c'], ['--model', 'strong-model'], ['--continue']),
                (tiered, ['-c', '--model', 'other'], [], ['--continue', '--model', 'other']),
                (tiered, ['-p', '-c'], ['--model', 'strong-model'], ['-p', '-c']),
                (tiered, ['--', '-c'], ['--model', 'strong-model'], ['--', '-c']),
                (tiered, ['auto', '--resume'], ['--model', 'auto'], ['--resume']),
                (tiered, ['high'], ['--model', 'strong-model'], []),
                (tiered, ['--model', 'other'], [], ['--model', 'other']),
                (tiered, ['--model=other'], [], ['--model=other']),
                ({'models': {'auto': 'pinned'}}, ['auto'], ['--model', 'pinned'], []),
                (split, [], ['--model', 'fast-model'], []),
                (split, ['-p', 'x'], ['--model', 'fast-model'], ['-p', 'x']),
                (split, ['-c'], [], ['--continue']),
                (split, ['--continue'], [], ['--continue']),
                (split, ['-c', '--agent', 'helper'], ['--model', 'strong-model'], ['--continue', '--agent', 'helper']),
                (split, ['fast', '-c'], ['--model', 'fast-model'], ['--continue']),
                (split, ['-c', '--model', 'other'], [], ['--continue', '--model', 'other']),
                ({'continueModel': 'auto'}, [], [], []),
                ({'continueModel': 'auto'}, ['-c'], [], ['--continue'])):
            with self.subTest(options=options, arguments=arguments):
                self.reset_launches()
                self.assertEqual(cli.run_chat({'ai': options}, arguments, self.home), 0)
                command, launch = self.launched()
                self.assertEqual(command, ['native-copilot', '--allow-all', '--mode', 'interactive', *model,
                                           '--add-dir', str(self.home), *rest])
                self.assertEqual(launch['cwd'], self.home)

    def test_chat_rejects_a_tier_with_an_explicit_model(self):
        self.which.return_value = 'native-copilot'
        self.assertEqual(cli.run_chat({}, ['auto', '--model', 'other'], self.home), 1)
        self.assertIn('not both', self.dev.emit_error.call_args.args[0])
        self.run.assert_not_called()

    def test_chat_keeps_an_explicit_mode(self):
        self.which.return_value = 'native-copilot'
        self.run.return_value.returncode = 0
        for arguments in (
                ['--mode', 'plan'], ['--mode=interactive'], ['--mode=autopilot'],
                ['--autopilot'], ['--plan']):
            with self.subTest(arguments=arguments):
                self.reset_launches()
                self.assertEqual(cli.run_chat({}, arguments, self.home), 0)
                self.assertEqual(self.launched()[0],
                                 ['native-copilot', '--allow-all', '--add-dir', str(self.home), *arguments])
        self.dev.emit_ok.assert_not_called()
        self.assertFalse(self.linked())

    def test_chat_bootstraps_missing_copilot_and_skills_then_launches(self):
        with patch.object(cli, '_install_copilot', return_value='installed-copilot') as install:
            self.assertEqual(cli.run_chat(self.config, [], self.home), 0)
        install.assert_called_once_with()
        self.assertTrue((self.link / 'dev-cli' / 'SKILL.md').is_file())
        self.run.assert_called_once()
        self.assertEqual(self.launched()[0],
                         ['installed-copilot', '--allow-all', '--mode', 'interactive', '--add-dir', str(self.home)])

    def test_chat_does_not_launch_after_failed_bootstrap(self):
        for error in (OSError('offline'), RuntimeError('installer failed'),
                      subprocess.CalledProcessError(7, 'installer')):
            with self.subTest(error=error), patch.object(cli, '_install_copilot', side_effect=error):
                self.assertEqual(cli.run_chat(self.config, [], self.home), 1)
        self.run.assert_not_called()
        self.assertEqual(self.dev.emit_error.call_count, 3)

    def test_chat_does_not_launch_after_failed_skill_setup(self):
        with patch.object(cli, '_install_copilot', return_value='installed-copilot'), \
                patch.object(cli, '_link_skills', side_effect=OSError('skill write failed')):
            self.assertEqual(cli.run_chat(self.config, [], self.home), 1)
        self.run.assert_not_called()
        self.assertIn('skill write failed', self.dev.emit_error.call_args.args[0])

    def test_chat_disabled_invalid_and_unimplemented_providers_do_not_fall_back(self):
        for config, message in (
                ({'ai': {'provider': 'none'}}, 'AI is disabled'),
                ({'ai': {'provider': 'claude'}}, 'Claude chat is not implemented'),
                ({'ai': {'provider': 'invalid'}}, 'ai.provider must be'),
                ({'ai': None}, 'ai must be')):
            with self.subTest(config=config):
                self.assertEqual(cli.run_chat(config, [], self.home), 1)
                self.assertIn(message, self.dev.emit_error.call_args.args[0])
        self.which.assert_not_called()
        self.run.assert_not_called()
        self.download.assert_not_called()

    def test_chat_launch_error_and_interrupt_propagate(self):
        self.which.return_value = 'native-copilot'
        for error, expected in ((OSError('not executable'), 1), (KeyboardInterrupt(), 130)):
            with self.subTest(error=error):
                self.run.side_effect = error
                self.assertEqual(cli.run_chat(self.config, [], self.home), expected)
        self.assertIn('not executable', self.dev.emit_error.call_args.args[0])

    def test_chat_rejects_missing_workspace_before_bootstrap(self):
        missing = self.home / 'missing workspace'
        self.assertEqual(cli.run_chat(self.config, [], missing), 1)
        self.assertIn('Workspace root does not exist', self.dev.emit_error.call_args.args[0])
        self.which.assert_not_called()
        self.run.assert_not_called()
        self.download.assert_not_called()

    def profile(self, name, skills=(), plugins=None):
        directory = self.home / 'dev_ai' / name
        directory.mkdir(parents=True, exist_ok=True)
        for skill in skills:
            (directory / 'skills' / skill).mkdir(parents=True)
            (directory / 'skills' / skill / 'SKILL.md').write_text(f'# {skill}\n', encoding='utf-8')
        if plugins is not None:
            (directory / 'plugins.json').write_text(json.dumps({'plugins': plugins}), encoding='utf-8')
        return directory

    def assert_profile_env(self, env, name):
        directory = self.home / 'dev_ai' / name
        self.assertEqual(env['DEV_AI_PROFILE'], name)
        self.assertEqual(env['COPILOT_SKILLS_DIRS'], str(directory / 'skills'))
        self.assertEqual(env['COPILOT_CUSTOM_INSTRUCTIONS_DIRS'], str(directory))
        self.assertEqual(env.get('COPILOT_HOME'), os.environ.get('COPILOT_HOME'))

    def flagged_config(self):
        return {'ai': {'models': {'high': 'strong-model'}, 'profiles': {
            'work': {'flags': ['-c', '--work'], 'addWorkspace': False, 'env': {'MODE': 'base'}},
            'work-alt': {'flags': ['--work-alt'], 'addWorkspace': False, 'env': {'MODE': 'alt'}}}}}

    def test_profile_flags_select_the_profile(self):
        self.which.return_value = 'native-copilot'
        for arguments, profile, mode, rest in (
                (['-c'], 'work', 'base', []),
                (['--work', 'high', '-p', 'x'], 'work', 'base', ['--model', 'strong-model', '-p', 'x']),
                (['--work-alt', '-p', 'x'], 'work-alt', 'alt', ['-p', 'x']),
                (['-c', '--work-alt'], 'work', 'base', ['--work-alt']),
                (['-c', '--continue'], 'work', 'base', ['--continue'])):
            with self.subTest(arguments=arguments):
                self.reset_launches()
                self.assertEqual(cli.run_chat(self.flagged_config(), arguments, self.home), 0)
                command, launch = self.launched()
                self.assertEqual(command, ['native-copilot', '--allow-all', '--mode', 'interactive', *rest])
                self.assert_profile_env(launch['env'], profile)
                self.assertEqual(launch['env']['MODE'], mode)
        self.assertFalse((self.home / 'dev_ai').exists())

    def test_continue_shorthand_without_profile_flags_is_unchanged(self):
        self.which.return_value = 'native-copilot'
        self.assertEqual(cli.run_chat(self.config, ['-c'], self.home), 0)
        self.assertEqual(self.launched()[0][-1], '--continue')

    def test_chat_uses_the_default_profile_folder_when_present(self):
        self.profile('default', skills=['mine'])
        self.which.return_value = 'native-copilot'
        self.assertEqual(cli.run_chat(self.config, [], self.home), 0)
        self.assertEqual(self.launched()[0],
                         ['native-copilot', '--allow-all', '--mode', 'interactive', '--add-dir', str(self.home)])
        self.assert_profile_env(self.launched()[1]['env'], 'default')

    def test_profile_agents_load_from_the_profile_folder(self):
        directory = self.profile('default')
        (directory / '.github' / 'agents').mkdir(parents=True)
        self.which.return_value = 'native-copilot'
        config = {'ai': {'profiles': {'default': {'agent': 'primary-agent'}}}}

        self.assertEqual(cli.run_chat(config, [], self.home), 0)

        self.assertEqual(self.launched()[0], [
            'native-copilot', '--allow-all', '--mode', 'interactive', '--agent', 'primary-agent',
            '--add-dir', str(self.home), '--add-dir', str(directory)])

    def test_chat_profile_from_folder_without_configuration(self):
        self.profile('scratch')
        self.which.return_value = 'native-copilot'
        for arguments in (['--profile', 'scratch'], ['--profile=scratch']):
            with self.subTest(arguments=arguments):
                self.assertEqual(cli.run_chat(self.config, arguments, self.home), 0)
                self.assert_profile_env(self.launched()[1]['env'], 'scratch')

    def test_default_profile_selects_its_native_agent(self):
        self.which.return_value = 'native-copilot'
        config = {'ai': {'profiles': {'default': {'agent': 'primary-agent'}}}}

        self.assertEqual(cli.run_chat(config, [], self.home), 0)

        self.assertEqual(self.launched()[0], [
            'native-copilot', '--allow-all', '--mode', 'interactive',
            '--agent', 'primary-agent', '--add-dir', str(self.home)])
        self.assert_profile_env(self.launched()[1]['env'], 'default')

    def test_explicit_agent_overrides_the_profile_default(self):
        self.which.return_value = 'native-copilot'
        config = {'ai': {'profiles': {'default': {'agent': 'primary-agent'}}}}
        for arguments in (['--agent', 'selected-agent'], ['--agent=selected-agent']):
            with self.subTest(arguments=arguments):
                self.assertEqual(cli.run_chat(config, arguments, self.home), 0)
                self.assertEqual(self.launched()[0], [
                    'native-copilot', '--allow-all', '--mode', 'interactive',
                    '--add-dir', str(self.home), *arguments])

    @staticmethod
    def write_agent(agents, name, front_matter):
        agents.mkdir(parents=True, exist_ok=True)
        (agents / f'{name}.agent.md').write_text(
            f'---\nname: {name}\n{front_matter}---\n\nmodel: body text is not front matter\n', encoding='utf-8')

    def test_agent_front_matter_model_replaces_the_default_tier(self):
        directory = self.profile('default')
        self.write_agent(directory / '.github' / 'agents', 'pinned', 'model: agent-model\n')
        self.write_agent(directory / '.github' / 'agents', 'unpinned', 'reasoning-effort: high\n')
        self.write_agent(self.home / '.copilot' / 'agents', 'personal', 'model: agent-model\n')
        # A personal agent takes precedence over a same-named profile agent, as in Copilot.
        self.write_agent(directory / '.github' / 'agents', 'personal', '')
        self.which.return_value = 'native-copilot'
        config = {'ai': {'models': {'fast': 'fast-model', 'high': 'strong-model'}, 'defaultModel': 'fast',
                         'continueModel': 'high', 'profiles': {'default': {'agent': 'pinned'}}}}
        for arguments, expected in (
                ([], None), (['-c'], None), (['--resume=s'], None),
                (['--agent=personal'], None),
                (['--agent', 'unpinned'], 'fast-model'), (['--resume=s', '--agent', 'unpinned'], 'strong-model'),
                (['high'], 'strong-model'), (['--model', 'chosen'], 'chosen')):
            with self.subTest(arguments=arguments):
                command = cli._launch_command(config, None, arguments, self.home)[0]
                models = [command[index + 1] for index, value in enumerate(command) if value == '--model']
                self.assertEqual(models, [] if expected is None else [expected])

    def test_resume_keeps_the_sessions_own_agent_and_model(self):
        self.which.return_value = 'native-copilot'
        config = {'ai': {'models': {'fast': 'fast-model', 'high': 'strong-model'}, 'defaultModel': 'fast',
                         'continueModel': 'high', 'profiles': {'default': {'agent': 'primary-agent'}}}}
        for arguments, models, agents in (
                (['--resume=session-1'], [], []),
                (['-r', 'session-1'], [], []),
                (['-c'], [], []),
                (['high', '--continue'], ['strong-model'], []),
                (['--resume=session-1', '--agent', 'other'], ['strong-model'], ['other']),
                (['-p', '-c'], ['fast-model'], ['primary-agent']),
                (['-p', '-r'], ['fast-model'], ['primary-agent']),
                (['-i', '--resume'], ['fast-model'], ['primary-agent']),
                (['-p', 'x', '--resume=session-1'], [], []),
                (['--', '--resume'], ['fast-model'], ['primary-agent']),
                ([], ['fast-model'], ['primary-agent'])):
            with self.subTest(arguments=arguments):
                command = cli._launch_command(config, None, arguments, self.home)[0]
                self.assertEqual([command[i + 1] for i, value in enumerate(command) if value == '--model'], models)
                self.assertEqual([command[i + 1] for i, value in enumerate(command) if value == '--agent'], agents)

    def test_agent_selection_belongs_to_the_selected_profile(self):
        self.which.return_value = 'native-copilot'
        config = {'ai': {'profiles': {'default': {'agent': 'primary-agent'},
                                     'review': {'agent': 'review-agent'}, 'plain': {}}}}
        for name, agent in (('review', ['--agent', 'review-agent']), ('plain', [])):
            with self.subTest(profile=name):
                self.assertEqual(cli.run_chat(config, ['--profile', name], self.home), 0)
                self.assertEqual(self.launched()[0], [
                    'native-copilot', '--allow-all', '--mode', 'interactive',
                    *agent, '--add-dir', str(self.home)])

    def test_chat_launches_a_configured_profile_with_its_command_env_and_model(self):
        workspace = self.home / 'workspace'
        workspace.mkdir()
        config = {'ai': {'models': {'fast': 'fast-model', 'high': 'strong-model'}, 'defaultModel': 'fast',
                         'profiles': {'conductor': {
                             'command': '$DEV/launch.cmd', 'addWorkspace': False, 'defaultModel': 'high',
                             'env': {'EXTRA': '$DEV/extra', 'DROPPED': None}}}}}
        with patch.dict(os.environ, {'DROPPED': 'yes'}):
            self.assertEqual(cli.run_chat(config, ['--profile', 'conductor', '-p', 'x'], workspace), 0)
        self.assertEqual(self.run.call_args.args[0], [
            os.path.normpath(str(workspace / 'launch.cmd')), '--allow-all', '--mode', 'interactive',
            '--model', 'strong-model', '-p', 'x'])
        env = self.run.call_args.kwargs['env']
        self.assert_profile_env(env, 'conductor')
        self.assertEqual(env['EXTRA'], os.path.normpath(str(workspace / 'extra')))
        self.assertNotIn('DROPPED', env)
        self.which.assert_not_called()

    def cache(self, *parts):
        return self.home.joinpath('.dev_temp', 'dev_cli', 'plugins', *parts)

    def fake_git(self, created=()):
        """Make git clone create the checkout (and listed subfolders) instead of downloading."""
        def run(command, **kwargs):
            if command[:2] == ['git', 'clone']:
                checkout = Path(command[-1])
                (checkout / '.git').mkdir(parents=True)
                for relative in created:
                    (checkout / relative).mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(command, 0)
        self.run.side_effect = run

    def test_local_and_git_plugins_become_plugin_dirs(self):
        local = self.home / 'local plugin'
        local.mkdir()
        self.profile('default', plugins=[str(local), {'repo': 'owner/repo', 'path': 'plugins/x'},
                                         {'repo': 'https://example.com/a/b.git'}])
        self.which.return_value = 'native-copilot'
        self.fake_git(created=['plugins/x'])
        self.assertEqual(cli.run_chat(self.config, ['-p', 'x'], self.home), 0)
        clones = [call.args[0] for call in self.run.call_args_list if call.args[0][:2] == ['git', 'clone']]
        self.assertEqual(clones, [
            ['git', 'clone', '--depth', '1', 'https://github.com/owner/repo.git', str(self.cache('github.com', 'owner', 'repo'))],
            ['git', 'clone', '--depth', '1', 'https://example.com/a/b.git', str(self.cache('example.com', 'a', 'b'))]])
        self.assertEqual(self.run.call_args.args[0], [
            'native-copilot', '--allow-all', '--mode', 'interactive', '--add-dir', str(self.home),
            '--plugin-dir', str(local),
            '--plugin-dir', str(self.cache('github.com', 'owner', 'repo', 'plugins', 'x')),
            '--plugin-dir', str(self.cache('example.com', 'a', 'b')), '-p', 'x'])
        self.run.reset_mock()
        self.assertEqual(cli.run_chat(self.config, [], self.home), 0)
        self.assertEqual([call.args[0][0] for call in self.run.call_args_list], ['native-copilot'])

    def test_update_plugins_refreshes_existing_checkouts_once_per_repository(self):
        self.profile('default', plugins=[{'repo': 'owner/repo', 'path': 'a'}, {'repo': 'owner/repo', 'path': 'b'}])
        self.profile('other', plugins=[])
        (self.home / 'dev_ai' / 'not a profile').mkdir()
        checkout = self.cache('github.com', 'owner', 'repo')
        for relative in ('.git', 'a', 'b'):
            (checkout / relative).mkdir(parents=True)
        self.assertEqual(self.setup_existing(), 0)
        git = [call.args[0] for call in self.run.call_args_list if call.args[0][0] == 'git']
        self.assertEqual(git, [
            ['git', '-C', str(checkout), 'fetch', '--depth', '1', 'origin', 'HEAD'],
            ['git', '-C', str(checkout), 'reset', '--hard', '--quiet', 'FETCH_HEAD']])
        self.assertIn('default plugin ready', self.dev.emit_ok.call_args.args[0])

    def test_invalid_plugin_manifests_fail_before_launch(self):
        self.which.return_value = 'native-copilot'
        for manifest in ('[]', '{"plugins": {}}', '{"plugins": [1]}', '{"plugins": [""]}',
                         '{"plugins": [{"repo": 1}]}', '{"plugins": [{"repo": "a/b", "extra": 1}]}',
                         '{"plugins": [{"repo": "a/b", "path": "../x"}]}',
                         '{"plugins": [{"repo": "a/b", "path": "/abs"}]}',
                         '{"plugins": [{"repo": "a/b", "path": "C:/abs"}]}',
                         '{"plugins": [{"repo": "https://host/../escape"}]}', '{"plugins": [{"repo": ""}]}',
                         '{"plugins": ["missing plugin folder"]}', '{broken'):
            with self.subTest(manifest=manifest):
                directory = self.profile('default')
                (directory / 'plugins.json').write_text(manifest, encoding='utf-8')
                self.assertEqual(cli.run_chat(self.config, [], self.home), 1)
        self.run.assert_not_called()
        self.assertFalse(self.cache().exists())

    def test_plugin_clone_failure_does_not_launch(self):
        self.profile('default', plugins=[{'repo': 'owner/repo'}])
        self.which.return_value = 'native-copilot'
        self.run.side_effect = subprocess.CalledProcessError(128, 'git clone')
        self.assertEqual(cli.run_chat(self.config, [], self.home), 1)
        self.assertEqual(self.run.call_count, 1)
        self.assertIn('AI chat failed', self.dev.emit_error.call_args.args[0])

    def test_plugin_folder_missing_from_checkout_is_an_error(self):
        self.profile('default', plugins=[{'repo': 'owner/repo', 'path': 'plugins/missing'}])
        self.which.return_value = 'native-copilot'
        self.fake_git()
        self.assertEqual(cli.run_chat(self.config, [], self.home), 1)
        self.assertIn('Plugin folder does not exist', self.dev.emit_error.call_args.args[0])

    def add(self, arguments, config=None, override=None):
        override_file = self.home / 'dev_config.json'
        if override is not None:
            override_file.write_text(json.dumps(override), encoding='utf-8')
        save = Mock(side_effect=lambda data: override_file.write_text(json.dumps(data), encoding='utf-8'))
        with patch.object(dev_config, 'OVERRIDE_CONFIG_FILE', override_file), patch.object(dev_config, 'save_config', save):
            result = cli.run_chat(config or self.config, arguments, self.home)
        saved = json.loads(override_file.read_text()) if override_file.is_file() else None
        return result, saved

    def test_add_registers_long_and_extra_flags_and_creates_the_folder(self):
        result, saved = self.add(['--add-env', 'conductor', '--add-flag', '-c', '--add-flag', '-k'],
                                 override={'ai': {'defaultModel': 'auto'}, 'repos': []})
        self.assertEqual(result, 0)
        self.assertEqual(saved, {'ai': {'defaultModel': 'auto', 'profiles': {
            'conductor': {'flags': ['--conductor', '-c', '-k']}}}, 'repos': []})
        directory = self.home / 'dev_ai' / 'conductor'
        self.assertTrue((directory / 'skills').is_dir())
        self.assertTrue((directory / '.github' / 'instructions').is_dir())
        self.assertIn('use --continue', self.dev.emit_warn.call_args.args[0])
        self.assertIn(str(directory), self.dev.emit_ok.call_args.args[0])
        self.assertIn('ai -c', self.dev.emit_ok.call_args.args[0])
        self.run.assert_not_called()

    def test_add_keeps_existing_profile_settings_and_is_idempotent(self):
        existing = {'command': 'launch', 'flags': ['--conductor', '-c']}
        config = {'ai': {'profiles': {'conductor': existing}}}
        result, saved = self.add(['--add-env', 'conductor', '--add-flag', '-c'], config=config,
                                 override={'ai': {'profiles': {'conductor': existing, 'other': {}}}})
        self.assertEqual(result, 0)
        self.assertEqual(saved['ai']['profiles'], {'conductor': existing, 'other': {}})

    def test_add_rejects_invalid_requests_without_writing(self):
        config = {'ai': {'profiles': {'taken': {'flags': ['-t']}}}}
        for arguments, message in ((['--add-env', 'default'], 'Invalid profile name'),
                                   (['--add-env', 'bad/name'], 'Invalid profile name'),
                                   (['--add-env', 'x', '--add-flag'], 'requires a flag'),
                                   (['--add-env', 'x', '--add-flag', '-t'], 'both use -t'),
                                   (['--add-env', 'x', '--add-flag', '-p'], 'already uses'),
                                   (['--add-env', 'x', '--add-flag', 'bad'], 'flags must be'),
                                   (['--add-env', 'x', 'y'], 'Unexpected argument'),
                                   (['--add-env', 'model'], 'already uses')):
            with self.subTest(arguments=arguments):
                result, saved = self.add(arguments, config=config)
                self.assertEqual(result, 1)
                self.assertIn(message, self.dev.emit_error.call_args.args[0])
                self.assertIsNone(saved)
        self.assertFalse((self.home / 'dev_ai').exists())

    def test_add_prompts_when_interactive_and_requires_a_name_otherwise(self):
        with patch.object(cli.sys.stdin, 'isatty', return_value=True), \
                patch('builtins.input', side_effect=['conductor', '-c']):
            result, saved = self.add(['--add-env'])
        self.assertEqual(result, 0)
        self.assertEqual(saved['ai']['profiles']['conductor']['flags'], ['--conductor', '-c'])
        (self.home / 'dev_config.json').unlink()
        for isatty, side_effect in ((False, []), (True, EOFError())):
            with self.subTest(isatty=isatty), patch.object(cli.sys.stdin, 'isatty', return_value=isatty), \
                    patch('builtins.input', side_effect=side_effect):
                result, saved = self.add(['--add-env'])
                self.assertEqual(result, 1)
                self.assertIn('Profile name required', self.dev.emit_error.call_args.args[0])
    def test_chat_rejects_unknown_or_invalid_profiles(self):
        self.which.return_value = 'native-copilot'
        for arguments, message in ((['--profile', 'missing'], 'Unknown AI profile'),
                                   (['--profile', '../escape'], 'Unknown AI profile'),
                                   (['--profile='], 'Unknown AI profile'),
                                   (['--profile'], 'requires a profile name')):
            with self.subTest(arguments=arguments):
                self.assertEqual(cli.run_chat(self.config, arguments, self.home), 1)
                self.assertIn(message, self.dev.emit_error.call_args.args[0])
        self.run.assert_not_called()
        self.assertFalse((self.home / 'dev_ai').exists())

    def test_invalid_profiles_are_explicit_errors(self):
        for profiles in ([], {'bad name': {}}, {'p': []}, {'p': {'unknown': 1}}, {'p': {'command': 1}},
                         {'p': {'addWorkspace': 'no'}}, {'p': {'defaultModel': 'missing'}},
                         {'p': {'agent': ''}}, {'p': {'agent': '  '}}, {'p': {'agent': None}},
                         {'p': {'agent': ['agent']}}, {'p': {'agent': False}},
                         {'p': {'env': {'PATH': 'x'}}}, {'p': {'env': {'X': 1}}},
                         {'p': {'flags': '-x'}}, {'p': {'flags': ['x']}}, {'p': {'flags': ['-xy']}},
                         {'p': {'flags': ['--profile']}}, {'p': {'flags': ['-p']}},
                         {'p': {'flags': ['-x']}, 'q': {'flags': ['-x']}}, {'p': {'options': {}}}):
            with self.subTest(profiles=profiles):
                self.dev.emit_error.reset_mock()
                self.assertEqual(self.setup_ai({'ai': {'provider': 'none', 'profiles': profiles}}), 1)
                self.dev.emit_error.assert_called_once()
        self.run.assert_not_called()


class TestCheckoutAI(CheckoutTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.checkout.copy_modules(cls.checkout.primary)
        cls.checkout.copy_modules(cls.checkout.paired)
        (cls.checkout.primary / 'skills').mkdir()

    def test_private_profiles_follow_parent_worktree_but_plugin_cache_stays_home(self):
        result = self.checkout.module_python(
            'from dev_cli.ai import cli as ai\nprint(json.dumps([str(ai.profiles_root()), str(ai.plugin_cache())]))\n',
            cwd=self.checkout.private)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [
            str(self.checkout.private / 'dev_ai'),
            str(self.checkout.home / '.dev_temp' / 'dev_cli' / 'plugins')])

    def test_bundled_skill_link_targets_stable_primary_from_linked_tool(self):
        result = self.checkout.module_python(
            'from dev_cli.ai import cli as ai\nfrom unittest.mock import Mock, patch\n'
            'with patch.object(ai, "_create_directory_link") as link, patch.object(ai.terminal, "emit_ok"), '
            'patch.object(ai.terminal, "emit_warn"):\n'
            '    ai._link_skills()\n'
            '    print(json.dumps([[str(path) for path in call.args] for call in link.call_args_list]))\n',
            tool=self.checkout.paired, cwd=self.checkout.private)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = json.loads(result.stdout)
        self.assertEqual(calls[0], [str(self.checkout.home / '.agents' / 'skills'), str(self.checkout.primary / 'skills')])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][0], str(self.checkout.home / '.copilot' / 'skills'))
        self.assertEqual(Path(calls[1][1]).parent, (self.checkout.private / 'dev_ai' / 'default').resolve())

    def test_managed_ai_launch_uses_private_profile_without_moving_copilot_home(self):
        copilot_home = self.checkout.home / 'custom copilot state'
        result = self.checkout.module_python(
            'import subprocess\nfrom dev_cli.ai import cli as ai\nfrom unittest.mock import Mock, patch\n'
            'real_run = subprocess.run\nlaunches = []\n'
            'def run(command, **kwargs):\n'
            '    if command[0] == "fixture-copilot":\n'
            '        keys = ("COPILOT_HOME", "COPILOT_SKILLS_DIRS", "COPILOT_CUSTOM_INSTRUCTIONS_DIRS")\n'
            '        launches.append({"command": command, "env": {key: kwargs["env"][key] for key in keys}})\n'
            '        return subprocess.CompletedProcess(command, 0)\n'
            '    if command[0] == "git":\n'
            '        return real_run(command, **kwargs)\n'
            '    raise AssertionError(command)\n'
            'with patch.object(ai, "_copilot_command", return_value="fixture-copilot"), '
            'patch.object(ai.subprocess, "run", side_effect=run):\n'
            '    status = ai.run_chat({"ai": {"provider": "ghcopilot"}}, '
            '["-p", "fixture only"], Path.cwd())\n'
            'print(json.dumps({"status": status, "launches": launches}))\n',
            cwd=self.checkout.private, environment={'COPILOT_HOME': str(copilot_home)})
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        self.assertEqual(output['status'], 0)
        self.assertEqual(len(output['launches']), 1)
        launch = output['launches'][0]
        self.assertEqual(launch['command'][-2:], ['-p', 'fixture only'])
        self.assertEqual(launch['env']['COPILOT_HOME'], str(copilot_home))
        self.assertEqual(launch['env']['COPILOT_SKILLS_DIRS'],
                         str(self.checkout.private / 'dev_ai' / 'default' / 'skills'))
        self.assertEqual(launch['env']['COPILOT_CUSTOM_INSTRUCTIONS_DIRS'],
                         str(self.checkout.private / 'dev_ai' / 'default'))


class TestChatCommand(unittest.TestCase):
    def test_dispatch_preserves_provider_arguments_without_claude_trust_changes(self):
        for arguments in ([], ['--', '--help'], ['--', '-p', 'quoted "prompt"', '', '--', '--version']):
            with self.subTest(arguments=arguments), \
                    patch('sys.argv', ['dev', 'ai', *arguments]), \
                    patch.object(dev_config, 'load_config', return_value={'ai': {'provider': 'ghcopilot'}}), \
                    patch.object(dev_config, 'get_base_path', return_value='configured workspace'), \
                    patch.object(dev, 'trust_claude_workspace') as trust, \
                    patch.object(cli, 'run_chat', return_value=27) as chat:
                self.assertEqual(dev.main(), 27)
                chat.assert_called_once_with(
                    {'ai': {'provider': 'ghcopilot'}}, arguments[1:] if arguments else [],
                    'configured workspace')
                trust.assert_not_called()

    def test_team_leaves_work_lists_to_stats_so_a_malformed_config_cannot_break_specs(self):
        config = {'ai': {'provider': 'ghcopilot', 'teamTables': ['team.md'], 'teamGreeting': {'message': 'hi'},
                         'teamTick': {'state': 's.md'}}, 'workLists': ['work.txt']}
        with patch.object(cli.teammate, 'main', return_value=0) as team_main:
            self.assertEqual(cli.run_chat(config, ['teammate', 'list'], str(Path.cwd())), 0)
        self.assertEqual(team_main.call_args.args[:2], ({}, ['list']))
        self.assertEqual(team_main.call_args.args[4:], (['work.txt'], expand_config_path, ['team.md'],
                                                        {'message': 'hi'}, dev_config.OVERRIDE_CONFIG_FILE))
        with patch('dev_cli.ai.work_monitor.main', return_value=0) as tick_main:
            self.assertEqual(cli.run_chat(config, ['work-monitor', 'status'], str(Path.cwd())), 0)
        self.assertEqual(tick_main.call_args.args[1], {'state': 's.md'})

    def test_an_old_team_command_runs_its_new_name_with_a_notice_on_stderr(self):
        # Inside the rename window; after it the old name is refused (tests.ai.test_commands).
        with patch.object(cli.teammate, 'main', return_value=0) as team_main, redirect_stderr(io.StringIO()) as err, \
                patch('dev_cli.ai._commands.RENAMED_UNTIL', date.max):
            self.assertEqual(cli.run_chat({'ai': {}}, ['team', 'set-session', 'alice-agent', 's1'], str(Path.cwd())),
                             0)
        self.assertEqual(team_main.call_args.args[:2], ({}, ['set', 'alice-agent', 's1']))
        self.assertEqual(err.getvalue(), 'renamed: use ai teammate set\n')

    def test_public_name_exemptions_are_a_list_of_roster_ids(self):
        self.assertEqual(cli.provider_name({'ai': {'publicNameExempt': ['harbor']}}), 'ghcopilot')
        for exempt in ('harbor', [''], [3]):
            with self.subTest(exempt=exempt), self.assertRaisesRegex(ValueError, 'publicNameExempt'):
                cli.provider_name({'ai': {'publicNameExempt': exempt}})

    def test_the_brief_lint_is_a_path(self):
        self.assertEqual(cli.provider_name({'ai': {'briefLint': '$DEV/guard.mjs'}}), 'ghcopilot')
        for lint in ('', 3, ['guard.mjs']):
            with self.subTest(lint=lint), self.assertRaisesRegex(ValueError, 'briefLint'):
                cli.provider_name({'ai': {'briefLint': lint}})

    def test_the_status_focus_is_a_command_and_a_roster_member(self):
        for focus in ({'command': ['read.ps1', 'branches'], 'member': 'alfa'}, {'command': ['read']}):
            self.assertEqual(cli.provider_name({'ai': {'statusFocus': focus}}), 'ghcopilot')
        for focus in ('read.ps1', {'command': []}, {'command': 'read.ps1'}, {'command': ['', 'x']},
                      {'command': ['read'], 'member': 3}, {'command': ['read'], 'extra': 1}):
            with self.subTest(focus=focus), self.assertRaisesRegex(ValueError, 'statusFocus'):
                cli.provider_name({'ai': {'statusFocus': focus}})

    def test_the_team_host_is_the_app_or_vscode(self):
        self.addCleanup(setattr, cli.teammate, 'HOST', cli.teammate.HOST)
        cli.provider_name({'ai': {'teamHost': 'vscode'}})
        self.assertEqual(cli.teammate.HOST, 'vscode')
        cli.provider_name({'ai': {}})
        self.assertEqual(cli.teammate.HOST, 'app')
        with self.assertRaisesRegex(ValueError, 'teamHost'):
            cli.provider_name({'ai': {'teamHost': 'cloud'}})

    def test_the_team_location_names_this_computer_and_a_member_elsewhere_is_remote(self):
        self.addCleanup(setattr, cli.teammate, 'HOME', cli.teammate.HOME)
        member = {'contextTier': 'default', 'kickoff': 'Start.'}
        cli.provider_name({'ai': {'teamLocation': 'pc', 'team': {'lena': {**member, 'location': 'pc'},
                                                                  'max': {**member, 'location': 'macbook'}}}})
        self.assertEqual((cli.teammate.HOME, cli.teammate.remote({'location': 'macbook'}),
                          cli.teammate.remote({})), ('pc', True, False))
        for home in ('cloud', 'The PC', 3):
            with self.subTest(home=home), self.assertRaisesRegex(ValueError, 'teamLocation'):
                cli.provider_name({'ai': {'teamLocation': home}})

    def test_configuration_error_is_reported_without_launching(self):
        with patch('sys.argv', ['dev', 'ai']), \
                patch.object(dev_config, 'load_config', side_effect=ValueError('invalid configuration')), \
                patch.object(terminal, 'emit_error') as error, patch.object(cli, 'run_chat') as chat:
            self.assertEqual(dev.main(), 1)
        error.assert_called_once_with('AI configuration failed: invalid configuration')
        chat.assert_not_called()


if __name__ == '__main__':
    unittest.main()

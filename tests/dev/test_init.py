"""`dev init` and the offline installer and shell integration tests."""

import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch

from dev_cli.core import checkouts
import dev
from dev_cli.dev import init
from tests import ROOT
from dev_cli.ai import cli as ai

SETUP_AI = ai.setup_ai  # the real setup, which TestInitAI replaces
from tests.dev.test_cli import _isolate_config
from dev_cli.core import dev_config
from dev_cli.core import terminal as core_terminal


POWERSHELL = shutil.which('pwsh') or shutil.which('powershell')


class TestInstaller(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='dev onboarding ')
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.home = self.base / 'new home'
        self.home.mkdir()
        self.source = self.base / 'source'
        self.source.mkdir()
        self.env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                        GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_ALLOW_PROTOCOL='file',
                        GIT_AUTHOR_NAME='Test', GIT_AUTHOR_EMAIL='test@example.com',
                        GIT_COMMITTER_NAME='Test', GIT_COMMITTER_EMAIL='test@example.com')
        (self.source / 'dev.py').write_text('# fixture\n', encoding='utf-8')
        (self.source / 'dev').write_text(
            '#!/bin/bash\nprintf "%s\\n" "$*" >> "$HOME/init-calls"\n',
            encoding='utf-8')
        (self.source / 'dev.ps1').write_text(
            '[System.IO.File]::AppendAllText((Join-Path $HOME "init-calls"), '
            '($args -join " ") + "`n")\nexit 0\n', encoding='utf-8')
        self.git(self.source, 'init')
        self.git(self.source, 'add', '.')
        self.git(self.source, 'commit', '-m', 'installer fixture')
        self.env['DEV_CLI_REPOSITORY'] = str(self.source)

    def git(self, path, *args):
        return subprocess.run(
            ['git', '-C', str(path), *args], env=self.env, check=True,
            text=True, capture_output=True).stdout.strip()

    def install(self):
        if os.name == 'nt':
            quoted_home = str(self.home).replace("'", "''")
            quoted_script = str(ROOT / 'install.ps1').replace("'", "''")
            command = [
                POWERSHELL, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                '-Command',
                f"Set-Variable HOME '{quoted_home}' -Force; & '{quoted_script}'"]
        else:
            command = ['/bin/bash', str(ROOT / 'install.sh')]
        return subprocess.run(command, env=self.env, text=True, capture_output=True)

    def test_fresh_install_and_repeat_preserve_existing_checkout(self):
        first = self.install()
        self.assertEqual(first.returncode, 0, first.stderr)
        checkout = self.home / 'dev_cli'
        custom = checkout / 'custom.txt'
        custom.write_text('keep\n', encoding='utf-8')
        self.env['DEV_CLI_REPOSITORY'] = str(self.base / 'unavailable')
        second = self.install()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(custom.read_text(), 'keep\n')
        self.assertEqual((self.home / 'init-calls').read_text().splitlines(), ['init', 'init'])

    def test_refuses_nonempty_destination_without_deleting_files(self):
        destination = self.home / 'dev_cli'
        destination.mkdir()
        (destination / 'keep.txt').write_text('keep', encoding='utf-8')
        result = self.install()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Refusing to overwrite', result.stderr)
        self.assertEqual((destination / 'keep.txt').read_text(), 'keep')
        self.assertFalse((self.home / 'init-calls').exists())

    def test_initializes_existing_unpopulated_submodule(self):
        self.git(self.home, 'init')
        self.git(self.home, 'submodule', 'add', str(self.source), 'dev_cli')
        self.git(self.home, 'commit', '-m', 'bootstrap parent')
        self.git(self.home, 'submodule', 'deinit', '-f', '--', 'dev_cli')
        self.env['DEV_CLI_REPOSITORY'] = str(self.base / 'unavailable')
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.home / 'dev_cli' / '.git').is_file())
        self.assertEqual((self.home / 'init-calls').read_text().strip(), 'init')
        self.assertEqual(self.git(self.home, 'diff', '--name-only'), '')

    def test_clone_failure_does_not_report_success(self):
        self.env['DEV_CLI_REPOSITORY'] = str(self.base / 'unavailable')
        result = self.install()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.home / 'init-calls').exists())

    def test_init_failure_is_propagated(self):
        first = self.install()
        self.assertEqual(first.returncode, 0, first.stderr)
        name = 'dev.ps1' if os.name == 'nt' else 'dev'
        (self.home / 'dev_cli' / name).write_text('exit 17\n', encoding='utf-8')
        result = self.install()
        self.assertNotEqual(result.returncode, 0)

    @unittest.skipIf(os.name == 'nt', 'requires native Unix shell')
    def test_root_can_bootstrap_git_without_sudo(self):
        tools = self.base / 'tools'
        tools.mkdir()
        commands = {
            'id': '#!/bin/sh\nprintf "0\\n"\n',
            'apt-get': '#!/bin/sh\nprintf "%s\\n" "$*" >> "$HOME/packages"\n'
                       'touch "$HOME/git-ready"\n',
            'git': '#!/bin/sh\n[ -f "$HOME/git-ready" ] || exit 1\n'
                   f'exec "{shutil.which("git")}" "$@"\n',
        }
        for name, content in commands.items():
            path = tools / name
            path.write_text(content, encoding='utf-8')
            path.chmod(0o755)
        for name in ('bash', 'touch'):
            (tools / name).symlink_to(shutil.which(name))
        self.env['PATH'] = str(tools)
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.home / 'packages').read_text().splitlines(),
                         ['update', 'install -y git'])

    @unittest.skipIf(os.name == 'nt', 'requires native Unix shell')
    def test_stock_macos_waits_for_command_line_tools_then_continues(self):
        tools = self.base / 'mac tools'
        tools.mkdir()
        commands = {
            'uname': '#!/bin/sh\nprintf "Darwin\\n"\n',
            'xcode-select': '#!/bin/sh\nprintf "%s\\n" "$*" >> "$HOME/xcode-calls"\n'
                            'if [ "$1" = --install ]; then exit 0; fi\n'
                            '[ -f "$HOME/git-ready" ]\n',
            'sleep': '#!/bin/sh\ntouch "$HOME/git-ready"\n',
            'git': '#!/bin/sh\n[ -f "$HOME/git-ready" ] || exit 1\n'
                   f'exec "{shutil.which("git")}" "$@"\n',
        }
        for name, content in commands.items():
            path = tools / name
            path.write_text(content, encoding='utf-8')
            path.chmod(0o755)
        for name in ('bash', 'touch'):
            (tools / name).symlink_to(shutil.which(name))
        self.env['PATH'] = str(tools)
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.home / 'xcode-calls').read_text().splitlines(),
                         ['--install', '-p', '-p'])
        self.assertEqual((self.home / 'init-calls').read_text().strip(), 'init')


@unittest.skipUnless(os.name == 'nt', 'requires Windows PowerShell')
class TestPowerShellProfile(unittest.TestCase):
    def test_managed_python_precedes_system_and_custom_hook_runs_last(self):
        with tempfile.TemporaryDirectory(prefix='dev profile ') as temp:
            home = Path(temp).resolve()
            tool = home / 'dev_cli'
            shell = tool / 'shell'
            shell.mkdir(parents=True)
            shutil.copy2(ROOT / 'shell' / 'profile.ps1', shell)
            setup = tool / 'setup'
            setup.mkdir()
            for original in (ROOT / 'setup').glob('install_*.ps1'):
                (setup / original.name).write_text('', encoding='utf-8')
            managed = home / 'managed python'
            override = home / 'custom python'
            managed.mkdir()
            override.mkdir()
            for directory in (managed, override):
                (directory / 'python.cmd').write_text('@echo off\n', encoding='utf-8')
            (tool / 'dev.ps1').write_text(
                'switch ($args[0]) {\n'
                '  python { Write-Output $env:MANAGED_TEST_BIN }\n'
                '  repo { Write-Output $HOME }\n'
                '  config { }\n'
                '}\nexit 0\n', encoding='utf-8')
            hooks = home / 'dev_env'
            hooks.mkdir()
            (hooks / 'env.ps1').write_text('throw "legacy hook must not also run"\n', encoding='utf-8')
            (hooks / 'env_windows.ps1').write_text(
                'if ((Get-Command python).Source -ne '
                '(Join-Path $env:MANAGED_TEST_BIN "python.cmd")) {\n'
                '  throw "Managed Python was not first before the custom hook"\n'
                '}\n'
                'if ($env:DEV -ne $HOME) { throw "Generic setup did not finish" }\n'
                '$env:PATH = "$env:OVERRIDE_TEST_BIN;$env:PATH"\n'
                '$env:HOOK_SEEN = "yes"\n', encoding='utf-8')
            env = dict(os.environ, USERPROFILE=str(home), MANAGED_TEST_BIN=str(managed),
                       OVERRIDE_TEST_BIN=str(override), DEVCONFIG='example-machine')
            for name in ('DEV_CONFIG_OVERRIDE', 'HOOK_SEEN', 'COPILOT_SKILLS_DIRS', 'COPILOT_CUSTOM_INSTRUCTIONS_DIRS'):
                env.pop(name, None)
            default_profile = home / 'dev_ai' / 'default'
            default_profile.mkdir(parents=True)
            quoted_home = str(home).replace("'", "''")
            command = [
                POWERSHELL, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                '-Command', f"$ErrorActionPreference='Stop'; Set-Variable HOME '{quoted_home}' -Force; "
                '. "$HOME\\dev_cli\\shell\\profile.ps1"; '
                '@($env:HOOK_SEEN, (Get-Command python).Source, $env:COPILOT_SKILLS_DIRS, '
                '$env:COPILOT_CUSTOM_INSTRUCTIONS_DIRS) | ConvertTo-Json -Compress']
            result = subprocess.run(command, env=env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), [
                'yes', str(override / 'python.cmd'), str(default_profile / 'skills'), str(default_profile)])
            (hooks / 'env_windows.ps1').unlink()
            default_profile.rmdir()
            result = subprocess.run(command, env=env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), [None, str(managed / 'python.cmd'), None, None])


@unittest.skipIf(os.name == 'nt', 'requires native Unix shells')
class TestUnixProfiles(unittest.TestCase):
    @staticmethod
    def bash_version():
        version = subprocess.check_output(
            ['/bin/bash', '--noprofile', '--norc', '-c',
             'printf "%s.%s" "${BASH_VERSINFO[0]}" "${BASH_VERSINFO[1]}"'], text=True)
        return tuple(int(part) for part in version.split('.'))

    def test_bash_editor_installer_is_offline_testable_and_idempotent(self):
        version = self.bash_version()
        for failure in ('', 'download', 'install', 'incomplete'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temp:
                home = Path(temp)
                tools = home / 'bin'
                tools.mkdir()
                archive = home / 'fixture.tar.xz'
                installer = (
                    '#!/bin/bash\nset -e\n'
                    '[[ ${INSTALL_FAILURE-} != install ]] || exit 9\n'
                    '[[ $1 == --install ]] || exit 10\n'
                    'mkdir -p "$2/blesh"\nprintf "# installed\\n" > "$2/blesh/ble.sh"\n')
                with tarfile.open(archive, 'w:xz') as bundle:
                    entry = tarfile.TarInfo('ble-nightly/ble.sh')
                    data = installer.encode('utf-8')
                    entry.size = len(data)
                    bundle.addfile(entry, io.BytesIO(data))
                (tools / 'curl').write_text(
                    '#!/bin/bash\nprintf "download\\n" >> "$HOME/downloads"\n'
                    '[[ ${INSTALL_FAILURE-} != download ]] || exit 22\n'
                    'cp "$HOME/fixture.tar.xz" "${@: -1}"\n')
                (tools / 'curl').chmod(0o755)
                environment = dict(os.environ, HOME=str(home), PATH=f'{tools}:/usr/bin:/bin',
                                   INSTALL_FAILURE=failure)
                installed = home / '.local' / 'share' / 'blesh' / 'ble.sh'
                if failure == 'incomplete':
                    installed.parent.mkdir(parents=True)
                command = ['/bin/bash', str(ROOT / 'setup' / 'install_blesh.sh')]
                result = subprocess.run(command, env=environment, capture_output=True,
                                        text=True, timeout=30)
                if version < (4, 0):
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn('require Bash 4 or newer', result.stdout)
                    self.assertFalse(installed.exists())
                    self.assertFalse((home / 'downloads').exists())
                    return
                if failure:
                    self.assertEqual(
                        result.returncode, {'download': 22, 'install': 9, 'incomplete': 1}[failure],
                        result.stdout + result.stderr)
                    self.assertFalse(installed.exists())
                    if failure == 'incomplete':
                        self.assertIn('Incomplete ble.sh installation', result.stderr)
                        self.assertFalse((home / 'downloads').exists())
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(installed.read_text(), '# installed\n')
                    result = subprocess.run(command, env=dict(environment, INSTALL_FAILURE='download'),
                                            capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual((home / 'downloads').read_text().splitlines(), ['download'])
                self.assertEqual(list((home / '.local' / 'share').glob('.blesh-install.*')), [])

    def test_bash_editor_defaults_allow_user_overrides(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            xdg = home / 'config' / 'blesh'
            xdg.mkdir(parents=True)
            (xdg / 'init.sh').write_text('bleopt complete_auto_complete=xdg\n')
            script = r'''
ble-import() { printf 'import %s\n' "$*"; }
bleopt() { printf 'option %s\n' "$*"; }
ble-face() { printf 'face %s\n' "$*"; }
fzf() { :; }
source "$TEST_BLERC"
'''
            environment = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(xdg.parent),
                               TEST_BLERC=str(ROOT / 'shell' / 'blerc.sh'))
            for override in ('xdg', 'home'):
                if override == 'home':
                    (home / '.blerc').write_text('bleopt complete_auto_complete=home\n')
                result = subprocess.run(['/bin/bash', '-c', script], env=environment,
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                lines = result.stdout.splitlines()
                self.assertEqual(lines[:3], [
                    'import config/readline',
                    'option complete_auto_complete=1 complete_auto_complete_opts=syntax-disabled',
                    'face -s auto_complete fg=8'])
                self.assertIn('import -d integration/fzf-key-bindings', lines)
                self.assertEqual(lines[-1], f'option complete_auto_complete={override}')

    def test_bash_starts_in_workspace_only_from_home(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            tool = home / 'dev_cli'
            (tool / 'shell').mkdir(parents=True)
            for name in ('bash.sh', 'context.sh'):
                shutil.copy2(ROOT / 'shell' / name, tool / 'shell')
            (tool / 'dev').write_text(
                '#!/bin/sh\ncase "$1" in\n'
                'python) printf "%s/dev_cli\\n" "$HOME";;\n'
                'repo) printf "%s\\n" "$HOME";;\n'
                'config) :;;\nesac\n')
            (tool / 'dev').chmod(0o755)
            workspace = home / 'workspace with spaces'
            workspace.mkdir()
            project = workspace / 'project'
            project.mkdir()
            hooks = home / 'dev_env'
            hooks.mkdir()
            hook = hooks / 'env_linux.sh'
            environment = dict(os.environ, HOME=str(home), DEVCONFIG='example-machine',
                               PATH='/usr/bin:/bin')
            command = ['/bin/bash', '--noprofile', '--norc', '-ic',
                       f'source "{tool / "shell" / "bash.sh"}" || exit $?; printf "%s\\n" "$PWD"']
            for start, hook_cd, expected in (
                    (home, '', workspace), (project, '', project),
                    (home, 'builtin cd "$DEV/project"\n', project)):
                with self.subTest(start=start, hook_cd=hook_cd):
                    hook.write_text('export DEV="$HOME/workspace with spaces"\n' + hook_cd)
                    result = subprocess.run(command, cwd=start, env=environment,
                                            capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.strip(), str(expected))
            alias = home / 'home-link'
            alias.symlink_to(home, target_is_directory=True)
            hook.write_text('export DEV="$HOME/workspace with spaces"\n')
            result = subprocess.run(command, cwd=home, env=dict(environment, HOME=str(alias)),
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(Path(result.stdout.strip()).resolve(), workspace)
            hook.write_text('return 23\n')
            result = subprocess.run(command, cwd=home, env=environment,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 23, result.stderr)

    def test_bash_prompt_matches_powershell_and_preserves_hooks(self):
        if self.bash_version() < (4, 4):
            self.skipTest('prompt expansion assertions require Bash 4.4 or newer')
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            tool = home / 'dev_cli'
            (tool / 'shell').mkdir(parents=True)
            shutil.copy2(ROOT / 'shell' / 'bash.sh', tool / 'shell')
            shutil.copy2(ROOT / 'shell' / 'context.sh', tool / 'shell')
            (tool / 'dev').write_text(
                '#!/bin/sh\ncase "$1" in\n'
                'python) printf "%s/dev_cli\\n" "$HOME";;\n'
                'repo) printf "%s\\n" "$HOME";;\n'
                'config) printf "prompt-user\\n";;\nesac\n')
            (tool / 'dev').chmod(0o755)
            (tool / 'zoxide').write_text('#!/bin/sh\nexit 0\n')
            (tool / 'zoxide').chmod(0o755)
            hooks = home / 'dev_env'
            hooks.mkdir()
            (hooks / 'env_linux.sh').write_text('export DEV_PROMPT_HOST=prompt-host\n')
            repo = home / r'project\n$(touch path-injected)'
            repo.mkdir()
            branch = 'topic/$(touch${IFS}branch-injected)'
            subprocess.run(['git', 'init', '-b', branch, str(repo)],
                           capture_output=True, check=True)
            environment = dict(os.environ, HOME=str(home), DEVCONFIG='example-machine',
                               PATH='/usr/bin:/bin', PROMPT_REPO=str(repo))
            environment.pop('DEV_PROMPT_USER', None)
            environment.pop('DEV_PROMPT_HOST', None)
            for platform, windows_path, expected_path in (
                    ('linux', '', str(repo)),
                    ('darwin', '', str(repo)),
                    ('mingw64_nt', 'D:/work/tools/settings', 'work/tools/settings'),
                    ('mingw64_nt', 'C:/work/project with spaces', 'work/project with spaces'),
                    ('mingw64_nt', 'C:/work/$(touch path-injected)', 'work/$(touch path-injected)'),
                    ('msys_nt', 'D:/', '/'),
                    ('cygwin_nt', '//server/share/project', '//server/share/project')):
                for array in (False, True):
                    with self.subTest(platform=platform, path=windows_path, array=array):
                        original = "('seen=$?')" if array else "'seen=$?'"
                        script = f'PROMPT_COMMAND={original}\n' + r'''
source "$HOME/dev_cli/shell/bash.sh" || exit $?
source "$HOME/dev_cli/shell/bash.sh" || exit $?
printf '%s\0' "${PROMPT_COMMAND[@]}"
platform="$PROMPT_PLATFORM"
cygpath()
{
    [[ "$1" == -m && "$2" == "$PWD" ]] || exit 23
    printf '%s' "$PROMPT_WINDOWS_PATH"
}
builtin cd "$PROMPT_REPO" || exit $?
true
eval "${PROMPT_COMMAND[0]}"
printf '%s\0' "${PS1@P}"
false
eval "${PROMPT_COMMAND[0]}"
''' + ('eval "${PROMPT_COMMAND[1]}"\n' if array else '') + r'''
printf '%s\0' "${PS1@P}" "$seen"
git symbolic-ref HEAD refs/heads/other || exit $?
_dev_prompt
printf '%s\0' "${PS1@P}"
builtin cd "$HOME" || exit $?
_dev_prompt
printf '%s\0' "${PS1@P}"
'''
                        subprocess.run(['git', '-C', str(repo), 'symbolic-ref',
                                        'HEAD', f'refs/heads/{branch}'],
                                       capture_output=True, check=True)
                        result = subprocess.run(
                            ['/bin/bash', '--noprofile', '--norc', '-ic', script],
                            env=dict(environment, PROMPT_PLATFORM=platform,
                                     PROMPT_WINDOWS_PATH=windows_path),
                            capture_output=True, text=True, timeout=30)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        parts = result.stdout.split('\0')
                        commands = ['_dev_prompt', 'seen=$?'] if array else ['_dev_prompt; seen=$?']
                        self.assertEqual(parts[:len(commands)], commands)
                        success, failure, status, switched, outside, end = parts[len(commands):]
                        self.assertEqual(end, '')
                        self.assertEqual(status, '1')
                        plain = re.sub(r'\x1b\[[0-9;]*m|[\x01\x02]', '', success)
                        self.assertEqual(
                            plain, f'prompt-user@prompt-host {expected_path} ({branch}) $ ')
                        self.assertIn('\x1b[32m', success)
                        self.assertIn('\x1b[96m', success)
                        self.assertIn('\x1b[33m', success)
                        self.assertNotIn('\x1b[31m', success)
                        self.assertIn('\x1b[31m', failure)
                        self.assertIn('(other)', switched)
                        self.assertNotIn('(other)', outside)
                        self.assertNotIn('\n', success)
                        self.assertFalse((repo / 'path-injected').exists())
                        self.assertFalse((repo / 'branch-injected').exists())

    def test_git_bash_uses_windows_launchers_and_hook(self):
        with tempfile.TemporaryDirectory(prefix='dev git bash ') as temp:
            home = Path(temp)
            tool = home / 'dev_cli'
            (tool / 'shell').mkdir(parents=True)
            shutil.copy2(ROOT / 'shell' / 'bash.sh', tool / 'shell')
            shutil.copy2(ROOT / 'shell' / 'context.sh', tool / 'shell')
            managed = home / 'managed'
            managed.mkdir()
            (managed / 'python').write_text('#!/bin/sh\nexit 0\n')
            (managed / 'python').chmod(0o755)
            tools = home / 'bin'
            tools.mkdir()
            (tools / 'uname').write_text('#!/bin/sh\nprintf "MINGW64_NT-test\\n"\n')
            (tools / 'uname').chmod(0o755)
            (tools / 'cygpath').write_text('#!/bin/sh\nprintf "%s\\n" "$2"\n')
            (tools / 'cygpath').chmod(0o755)
            (tool / 'dev.cmd').write_text(
                '#!/bin/sh\ncase "$1" in\n'
                'python) printf "%s\\n" "$MANAGED_TEST_BIN";;\n'
                'repo) printf "%s\\n" "$HOME";;\n'
                'config) :;;\nesac\n')
            (tool / 'dev.cmd').chmod(0o755)
            (tool / 'zoxide').write_text('#!/bin/sh\nprintf "%s\\n" "$ZOXIDE_TEST_INIT"\n')
            (tool / 'zoxide').chmod(0o755)
            hooks = home / 'dev_env'
            hooks.mkdir()
            (hooks / 'env_windows.sh').write_text('export WINDOWS_HOOK_SEEN=yes\n')
            command = [
                '/bin/bash', '--noprofile', '--norc', '-ic',
                f'source "{tool / "shell" / "bash.sh"}" || exit $?; '
                'printf "%s\\n" "$WINDOWS_HOOK_SEEN" "$(command -v python)" '
                '"$__zoxide_oldpwd" "$(__zoxide_pwd)"',
            ]
            for flag in ('-L', '-P'):
                for pwd_command in (
                        rf'\command cygpath -w "\builtin pwd {flag}"',
                        rf'\command cygpath -w "$(\builtin pwd {flag})"',
                        rf'\builtin pwd {flag}'):
                    with self.subTest(pwd_command=pwd_command):
                        init = (f'__zoxide_pwd() {{\n{pwd_command}\n}}\n'
                                '__zoxide_oldpwd="$(__zoxide_pwd)"\n')
                        result = subprocess.run(
                            command, cwd=home,
                            env=dict(os.environ, HOME=str(home), MANAGED_TEST_BIN=str(managed),
                                     DEVCONFIG='example-machine', PATH=f'{tools}:/usr/bin:/bin',
                                     ZOXIDE_TEST_INIT=init),
                            text=True, capture_output=True, timeout=30)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(result.stdout.splitlines(),
                                         ['yes', str(managed / 'python'), str(home), str(home)])

    def test_bash_profile_caches_dev_answers_and_loads_once(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            tool = home / 'dev_cli'
            (tool / 'shell').mkdir(parents=True)
            shutil.copy2(ROOT / 'shell' / 'bash.sh', tool / 'shell')
            shutil.copy2(ROOT / 'shell' / 'context.sh', tool / 'shell')
            (tool / 'dev').write_text(
                '#!/bin/sh\nprintf "%s\\n" "$1" >> "$HOME/dev-calls"\ncase "$1" in\n'
                'python) printf "%s/dev_cli\\n" "$HOME";;\n'
                'repo) printf "%s\\n" "$HOME";;\n'
                'config) printf "cached-user\\n";;\nesac\n')
            (tool / 'dev').chmod(0o755)
            hooks = home / 'dev_env'
            hooks.mkdir()
            (hooks / 'env_linux.sh').write_text('printf "hook\\n" >> "$HOME/hook-runs"\n')
            source = f'source "{tool / "shell" / "bash.sh"}" || exit $?; '
            command = ['/bin/bash', '--noprofile', '--norc', '-ic',
                       source + source + 'printf "%s\\n" "$DEV" "$DEV_PROMPT_USER"']
            env = dict(os.environ, HOME=str(home), DEVCONFIG='example-machine',
                       PATH='/usr/bin:/bin')
            env.pop('DEV_PROMPT_USER', None)
            calls = home / 'dev-calls'
            for expected_calls in (3, 3):
                result = subprocess.run(command, env=env, text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), [str(home), 'cached-user'])
                self.assertEqual(len(calls.read_text().splitlines()), expected_calls)
            self.assertEqual(len((home / 'hook-runs').read_text().splitlines()), 2)
            result = subprocess.run(command, env=dict(env, DEVCONFIG='other'),
                                    text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(len(calls.read_text().splitlines()), 6)

    def test_bash_loads_the_default_ai_profile_when_present(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            tool = home / 'dev_cli'
            (tool / 'shell').mkdir(parents=True)
            shutil.copy2(ROOT / 'shell' / 'bash.sh', tool / 'shell')
            shutil.copy2(ROOT / 'shell' / 'context.sh', tool / 'shell')
            (tool / 'dev').write_text(
                '#!/bin/sh\ncase "$1" in\n'
                'python) printf "%s/dev_cli\\n" "$HOME";;\n'
                'repo) printf "%s\\n" "$HOME";;\n'
                'config) printf "user\\n";;\nesac\n')
            (tool / 'dev').chmod(0o755)
            env = dict(os.environ, HOME=str(home), DEVCONFIG='example-machine', PATH=f'{tool}:/usr/bin:/bin')
            for name in ('COPILOT_SKILLS_DIRS', 'COPILOT_CUSTOM_INSTRUCTIONS_DIRS'):
                env.pop(name, None)
            report = 'printf "%s\\n" "${COPILOT_SKILLS_DIRS:-none}" "${COPILOT_CUSTOM_INSTRUCTIONS_DIRS:-none}"'
            command = ['/bin/bash', '--noprofile', '--norc', '-ic',
                       f'source "{tool / "shell" / "bash.sh"}" || exit $?; {report}']
            default = home / 'dev_ai' / 'default'
            for present in (True, False):
                if present:
                    default.mkdir(parents=True)
                else:
                    default.rmdir()
                expected = [str(default / 'skills'), str(default)] if present else ['none', 'none']
                with self.subTest(present=present):
                    result = subprocess.run(command, env=env, cwd=home, text=True, capture_output=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines()[-2:], expected)

    def test_legacy_hook_does_not_run_or_switch_shells(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            tool = home / 'dev_cli'
            (tool / 'shell').mkdir(parents=True)
            for name in ('bash.sh', 'context.sh'):
                shutil.copy2(ROOT / 'shell' / name, tool / 'shell')
            (tool / 'dev').write_text(
                '#!/bin/sh\ncase "$1" in\n'
                'python) printf "%s/dev_cli\\n" "$HOME";;\n'
                'repo) printf "%s\\n" "$HOME";;\n'
                'config) :;;\nesac\n')
            (tool / 'dev').chmod(0o755)
            (tool / 'zsh').write_text('#!/bin/sh\nprintf "legacy-zsh\\n"\n')
            (tool / 'zsh').chmod(0o755)
            hooks = home / 'dev_env'
            hooks.mkdir()
            (hooks / 'env.sh').write_text('echo "must not run zsh settings in bash"; return 42\n')
            result = subprocess.run(
                ['/bin/bash', '--noprofile', '--norc', '-ic',
                 f'source "{tool / "shell" / "bash.sh"}" || exit $?; printf "bash-retained\\n"'],
                env=dict(os.environ, HOME=str(home), DEVCONFIG='example-machine',
                         PATH='/usr/bin:/bin'), text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), 'bash-retained')

    def test_python_is_primary_and_hook_can_override_it(self):
        for shell_name, platform in (
                ('bash', 'Darwin'), ('bash', 'Linux'), ('zsh', 'Darwin'), ('zsh', 'Linux')):
            shell = shutil.which(shell_name)
            if not shell:
                continue
            with self.subTest(shell=shell_name, platform=platform), tempfile.TemporaryDirectory() as temp:
                home = Path(temp)
                tool = home / 'dev_cli'
                (tool / 'shell').mkdir(parents=True)
                shutil.copy2(ROOT / 'shell' / f'{shell_name}.sh', tool / 'shell')
                shutil.copy2(ROOT / 'shell' / 'context.sh', tool / 'shell')
                managed = home / 'managed python'
                override = home / 'custom python'
                tools = home / 'bin'
                for directory in (managed, override, tools):
                    directory.mkdir()
                for directory in (managed, override):
                    (directory / 'python').write_text('#!/bin/sh\nexit 0\n')
                    (directory / 'python').chmod(0o755)
                (tools / 'uname').write_text(f'#!/bin/sh\nprintf "{platform}\\n"\n')
                (tools / 'uname').chmod(0o755)
                for optional in ('zoxide', 'fzf'):
                    (tools / optional).write_text('#!/bin/sh\nexit 0\n')
                    (tools / optional).chmod(0o755)
                (tool / 'dev').write_text(
                    '#!/bin/sh\ncase "$1" in\n'
                    'python) printf "%s\\n" "$MANAGED_TEST_BIN";;\n'
                    'repo) printf "%s\\n" "$HOME";;\n'
                    'config) :;;\nesac\n')
                (tool / 'dev').chmod(0o755)
                hooks = home / 'dev_env'
                hooks.mkdir()
                (hooks / 'env.sh').write_text('echo "legacy hook must not also run"; return 25\n')
                hook_name = 'env_mac.sh' if platform == 'Darwin' else 'env_linux.sh'
                (hooks / hook_name).write_text(
                    '[[ "$(command -v python)" == "$MANAGED_TEST_BIN/python" ]] || return 23\n'
                    '[[ "$DEV" == "$HOME" ]] || return 24\n'
                    'export PATH="$OVERRIDE_TEST_BIN:$PATH"\nexport HOOK_SEEN=yes\n')
                env = dict(os.environ, HOME=str(home), MANAGED_TEST_BIN=str(managed),
                           OVERRIDE_TEST_BIN=str(override), DEVCONFIG='example-machine',
                           PATH=f'{tools}:/usr/bin:/bin')
                env.pop('HOOK_SEEN', None)
                flags = ['--noprofile', '--norc', '-ic'] if shell_name == 'bash' else ['-f', '-c']
                command = [shell, *flags, f'source "$HOME/dev_cli/shell/{shell_name}.sh" || exit $?; '
                           'printf "%s\\n" "$HOOK_SEEN" "$(command -v python)"']
                result = subprocess.run(command, env=env, text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), ['yes', str(override / 'python')])
                (hooks / hook_name).unlink()
                result = subprocess.run(command, env=env, text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), ['', str(managed / 'python')])


class TestCmdInit(unittest.TestCase):

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.home = self.tmpdir / 'home'
        self.home.mkdir()
        home_patch = patch('dev.Path.home', return_value=self.home)
        home_patch.start()
        self.addCleanup(home_patch.stop)
        shell_patch = patch('shutil.which', return_value='shell')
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
                    self.assertEqual(init._path_with_entry(current, link), expected)

    @patch.dict(os.environ, {'SHELL': '/bin/zsh'})
    def test_unix_zsh_already_default(self):
        self.assertEqual(init._init_unix(), 0)
        self.assertIn(init.ZSHRC_SOURCE_LINE, (self.home / '.zshrc').read_text())

    @patch.dict(os.environ, {'SHELL': '/bin/zsh'})
    def test_unix_preserves_existing_zshrc(self):
        profile = self.home / '.zshrc'
        profile.write_text('export MY_SETTING=1\n')
        self.assertEqual(init._init_unix(), 0)
        self.assertEqual(init._init_unix(), 0)
        self.assertTrue(profile.read_text().startswith('export MY_SETTING=1\n'))
        self.assertEqual(profile.read_text().count(init.ZSHRC_SOURCE_LINE), 1)

    @patch.dict(os.environ, {'SHELL': '/bin/bash'})
    def test_unix_creates_bashrc(self):
        bashrc = self.home / '.bashrc'
        self.assertEqual(init._init_unix(), 0)
        self.assertIn('shell/bash.sh', bashrc.read_text())

    @patch.dict(os.environ, {'SHELL': '/bin/bash'})
    def test_unix_appends_to_bashrc(self):
        bashrc = self.home / '.bashrc'
        bashrc.write_text('# existing\n')
        self.assertEqual(init._init_unix(), 0)
        content = bashrc.read_text()
        self.assertIn('# existing', content)
        self.assertIn('shell/bash.sh', content)

    @patch.dict(os.environ, {'SHELL': '/bin/bash'})
    def test_unix_bashrc_idempotent(self):
        bashrc = self.home / '.bashrc'
        original = f'{init.BASHRC_SOURCE_LINE}\n'
        bashrc.write_text(original)
        self.assertEqual(init._init_unix(), 0)
        self.assertEqual(bashrc.read_text(), original)

    def test_existing_legacy_redirects_are_not_duplicated(self):
        for source, redirects in init.LEGACY_PROFILE_SOURCES.items():
            for legacy in redirects:
                with self.subTest(source=source, legacy=legacy):
                    profile = self.home / 'legacy-profile'
                    original = f'# keep custom settings\n{legacy}\n'
                    profile.write_text(original, encoding='utf-8')
                    init._ensure_profile_source(profile, source)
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
        init._ensure_profile_source(profile, init.PSRC_SOURCE_LINE)
        self.assertEqual(profile.read_text(encoding='utf-8'), original)

    def test_windows_registers_source_when_only_commented(self):
        profile = self.home / '.psrc.ps1'
        profile.write_text('# . "$DevCliRoot\\shell\\profile.ps1"\n', encoding='utf-8')
        init._ensure_profile_source(profile, init.PSRC_SOURCE_LINE)
        self.assertIn(init.PSRC_SOURCE_LINE, profile.read_text(encoding='utf-8'))

    def test_tool_link_targets_selected_primary_checkout(self):
        self.assertEqual(init._init_tool_link(), 0)
        link = self.home / '.dev_cli'
        self.assertTrue(core_terminal.is_dir_link(link))
        expected = checkouts.resolve_context(dev_config.SCRIPT_DIR).primary_root.resolve()
        self.assertEqual(link.resolve(), expected)
        self.assertEqual(init._init_tool_link(), 0)

    def test_tool_link_refuses_unmanaged_directory(self):
        (self.home / '.dev_cli').mkdir()
        with patch('dev_cli.core.terminal.emit_error') as error:
            self.assertEqual(init._init_tool_link(), 1)
            error.assert_called_once()

    def _managed_tool_link(self, target):
        # Exercise the same junction fallback as installation on unprivileged Windows.
        with patch('dev_cli.dev.init.checkouts.resolve_context', return_value=Mock(primary_root=target)):
            self.assertEqual(init._init_tool_link(), 0)
        self.assertEqual((self.home / '.dev_cli').resolve(), target.resolve())

    def test_tool_link_retargets_managed_home_dev_cli_link(self):
        old_target = self.home / 'dev_cli'
        old_target.mkdir()
        self._managed_tool_link(old_target)
        self.assertEqual(init._init_tool_link(), 0)
        expected = checkouts.resolve_context(dev_config.SCRIPT_DIR).primary_root.resolve()
        self.assertEqual((self.home / '.dev_cli').resolve(), expected)

    def test_tool_link_repairs_broken_managed_link(self):
        old_target = self.home / 'missing-old-tool'
        old_target.mkdir()
        self._managed_tool_link(old_target)
        old_target.rmdir()
        self.assertFalse((self.home / '.dev_cli').exists())
        self.assertEqual(init._init_tool_link(), 0)
        self.assertEqual(
            (self.home / '.dev_cli').resolve(),
            checkouts.resolve_context(dev_config.SCRIPT_DIR).primary_root.resolve())

    @patch.dict(os.environ, {'SHELL': '/bin/bash'})
    @patch('subprocess.run')
    @patch('shutil.which', return_value=None)
    def test_unix_does_not_require_or_install_zsh(self, mock_which, mock_run):
        self.assertEqual(init._init_unix(), 0)
        mock_which.assert_not_called()
        mock_run.assert_not_called()
        self.assertIn(init.BASHRC_SOURCE_LINE, (self.home / '.bashrc').read_text())

    @patch('subprocess.run')
    def test_windows_profile_already_set(self, mock_run):
        profile = self.tmpdir / 'profile.ps1'
        profile.write_text('$profile = "$HOME\\.psrc.ps1"\n. $profile\n')
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=str(profile) + '\n', stderr='')
        self.assertEqual(init._init_windows(), 0)

    @patch('subprocess.run')
    def test_windows_creates_profile(self, mock_run):
        profile = self.tmpdir / 'Documents' / 'PowerShell' / 'Microsoft.PowerShell_profile.ps1'
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=str(profile) + '\n', stderr='')
        self.assertEqual(init._init_windows(), 0)
        self.assertTrue(profile.exists())
        self.assertIn('.psrc.ps1', profile.read_text())
        self.assertIn(init.PSRC_SOURCE_LINE, (self.home / '.psrc.ps1').read_text())

    @patch('subprocess.run')
    def test_windows_preserves_existing_profile(self, mock_run):
        profile = self.tmpdir / 'profile.ps1'
        profile.write_text('$env:MY_SETTING = "value"\n')
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=str(profile) + '\n', stderr='')
        self.assertEqual(init._init_windows(), 0)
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
        self.assertEqual(init._init_windows(), 0)
        self.assertEqual(init._init_windows(), 0)
        for profile in profiles.values():
            self.assertEqual(profile.read_text().count('.psrc.ps1'), 1)
        self.assertEqual(
            (self.home / '.psrc.ps1').read_text().count(init.PSRC_SOURCE_LINE), 1)

    @patch('subprocess.run')
    def test_windows_profile_discovery_failure_is_reported(self, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(
            [], 1, stdout='', stderr='profile discovery failed')
        with patch('dev_cli.core.terminal.emit_error') as error:
            self.assertEqual(init._init_windows(), 1)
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

        with patch('subprocess.run', side_effect=discover):
            self.assertEqual(init._init_windows(), 0)
        self.assertTrue(profile.exists())
        self.assertEqual(profile.read_text().count('.psrc.ps1'), 1)

    def test_unix_preserves_login_profile_and_does_not_change_shell(self):
        login = self.home / '.bash_login'
        login.write_text('export KEEP=1\n', encoding='utf-8')
        self.assertEqual(init._init_unix(), 0)
        self.assertEqual(init._init_unix(), 0)
        self.assertTrue(login.read_text().startswith('export KEEP=1\n'))
        self.assertEqual(login.read_text().count('. "$HOME/.bashrc"'), 1)
        self.assertFalse((self.home / '.bash_profile').exists())
        self.assertNotIn('exec zsh', (self.home / '.bashrc').read_text())

    def test_bash_keeps_existing_login_source_of_bashrc(self):
        login = self.home / '.bash_profile'
        original = 'test -f ~/.bashrc && . ~/.bashrc\n'
        login.write_text(original, encoding='utf-8')
        init._init_bash()
        self.assertEqual(login.read_text(), original)

    @patch('subprocess.run')
    def test_bash_tools_preserve_existing_installation(self, run):
        installed = self.home / '.local' / 'share' / 'blesh' / 'ble.sh'
        installed.parent.mkdir(parents=True)
        installed.write_text('# customized installation\n')
        self.assertEqual(init._init_bash_tools(), 0)
        run.assert_not_called()
        self.assertEqual(installed.read_text(), '# customized installation\n')

    @patch('subprocess.run')
    @patch('dev_cli.core.terminal.git_bash', return_value=Path('native-git-bash'))
    @patch('dev_cli.core.terminal.get_os_type', return_value='windows')
    def test_bash_tools_use_native_git_bash_without_profiles(self, _system, _bash, run):
        self.assertEqual(init._init_bash_tools(), 0)
        command = run.call_args.args[0]
        self.assertEqual(command[:3], ['native-git-bash', '--noprofile', '--norc'])
        self.assertEqual(command[3], (dev_config.SCRIPT_DIR / 'setup' / 'install_blesh.sh').as_posix())
        self.assertEqual(run.call_args.kwargs['env']['HOME'], self.home.as_posix())
        self.assertTrue(run.call_args.kwargs['check'])
        self.assertEqual(run.call_args.kwargs['timeout'], 180)

    @patch('dev_cli.core.terminal.get_os_type', return_value='linux')
    @patch('dev_cli.core.terminal.emit_error')
    @patch('subprocess.run')
    def test_bash_tools_report_missing_shell_and_installer_failures(self, run, error, _system):
        with patch('shutil.which', return_value=None):
            self.assertEqual(init._init_bash_tools(), 1)
        self.assertIn('Bash was not found', error.call_args.args[0])
        run.assert_not_called()
        for failure in (OSError('unavailable'), subprocess.CalledProcessError(7, 'bash'),
                        subprocess.TimeoutExpired('bash', 180)):
            with self.subTest(failure=failure):
                run.side_effect = failure
                self.assertEqual(init._init_bash_tools(), 1)
                self.assertIn('setup failed', error.call_args.args[0])


class TestInitJq(unittest.TestCase):

    def setUp(self):
        self.which = self.enterContext(patch('shutil.which', return_value='existing-jq'))
        self.run = self.enterContext(patch('subprocess.run', side_effect=self.run_command))
        self.error = self.enterContext(patch('dev_cli.core.terminal.emit_error'))
        self.enterContext(patch('dev_cli.core.terminal.emit_ok'))

    @staticmethod
    def run_command(command, **_kwargs):
        output = 'jq-1.8.2\n' if command[-1] == '--version' else 'true\n'
        return subprocess.CompletedProcess(command, 0, stdout=output, stderr='')

    def test_existing_jq_is_verified_without_installing(self):
        self.assertEqual(init._init_jq(), 0)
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
                    patch('dev_cli.core.terminal.get_os_type', return_value=system), \
                    patch('os.geteuid', return_value=uid, create=True):
                installations = iter((None, 'installed-jq'))
                self.which.side_effect = lambda name, **_kwargs: (
                    next(installations) if name == 'jq' else name if name == manager else None)
                self.run.reset_mock()
                self.assertEqual(init._init_jq(), 0)
                self.assertEqual([entry.args[0] for entry in self.run.call_args_list], [
                    *commands, ['installed-jq', '--version'],
                    ['installed-jq', '-e', '.value == 42']])
        self.error.assert_not_called()

    @patch('dev_cli.core.terminal.get_os_type', return_value='windows')
    def test_windows_finds_winget_links_before_installing(self, _system):
        local = str(Path(tempfile.gettempdir()) / 'jq-local-app-data')
        links = str(Path(local) / 'Microsoft' / 'WinGet' / 'Links')
        with patch.dict(os.environ, {'LOCALAPPDATA': local}):
            self.which.side_effect = lambda _name, path: (
                'linked-jq' if links in path.split(os.pathsep) else None)
            self.assertEqual(init._init_jq(), 0)
        self.assertEqual(self.run.call_args_list[0].args[0], ['linked-jq', '--version'])
        self.assertEqual(self.run.call_count, 2)

    def test_missing_package_manager_fails_without_installing_other_tools(self):
        self.which.return_value = None
        for system in ('windows', 'darwin', 'linux'):
            with self.subTest(system=system), patch('dev_cli.core.terminal.get_os_type', return_value=system):
                self.assertEqual(init._init_jq(), 1)
                self.assertIn('package manager', self.error.call_args.args[0])
        self.run.assert_not_called()

    @patch('dev_cli.core.terminal.get_os_type', return_value='darwin')
    def test_successful_installer_must_make_jq_available(self, _system):
        self.which.side_effect = (None, 'brew', None)
        self.assertEqual(init._init_jq(), 1)
        self.assertIn('not available', self.error.call_args.args[0])
        self.assertEqual([entry.args[0] for entry in self.run.call_args_list], [
            ['brew', 'install', 'jq']])

    @patch('dev_cli.core.terminal.get_os_type', return_value='darwin')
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
                self.assertEqual(init._init_jq(), 1)
                self.assertIn('jq', self.error.call_args.args[0])


class TestInitConfig(unittest.TestCase):

    def setUp(self):
        self.temp_dir = _isolate_config(self, 'dev_config.json')

    def test_errors_when_sample_missing(self):
        self.assertEqual(init._init_config(), 1)
        self.assertFalse(dev_config.OVERRIDE_CONFIG_FILE.exists())

    def test_creates_override_from_sample(self):
        dev_config.SAMPLE_CONFIG_FILE.write_text(json.dumps({
            'workspaceRoots': {'example-machine': '$HOME'},
            'identity': {'username': ''}}))
        with patch('sys.stdin.isatty', return_value=False):
            self.assertEqual(init._init_config(), 0)
        saved = json.loads(dev_config.OVERRIDE_CONFIG_FILE.read_text())
        self.assertEqual(saved['workspaceRoots']['example-machine'], '$HOME')

    def test_skips_when_override_already_exists(self):
        dev_config.SAMPLE_CONFIG_FILE.write_text(json.dumps({'identity': {'username': ''}}))
        dev_config.OVERRIDE_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        dev_config.OVERRIDE_CONFIG_FILE.write_text(json.dumps({'identity': {'username': 'kept'}}))
        with patch('sys.stdin.isatty', return_value=True):
            self.assertEqual(init._init_config(), 0)
        saved = json.loads(dev_config.OVERRIDE_CONFIG_FILE.read_text())
        self.assertEqual(saved['identity']['username'], 'kept')

    def test_prompts_for_blank_username_when_interactive(self):
        dev_config.SAMPLE_CONFIG_FILE.write_text(json.dumps({'identity': {'username': ''}}))
        with patch('sys.stdin.isatty', return_value=True), \
             patch('builtins.input', return_value='alice'):
            self.assertEqual(init._init_config(), 0)
        saved = json.loads(dev_config.OVERRIDE_CONFIG_FILE.read_text())
        self.assertEqual(saved['identity']['username'], 'alice')

    def test_does_not_prompt_when_username_already_set(self):
        dev_config.SAMPLE_CONFIG_FILE.write_text(json.dumps({'identity': {'username': 'bob'}}))
        with patch('sys.stdin.isatty', return_value=True), \
             patch('builtins.input', side_effect=AssertionError('should not prompt')):
            self.assertEqual(init._init_config(), 0)
        saved = json.loads(dev_config.OVERRIDE_CONFIG_FILE.read_text())
        self.assertEqual(saved['identity']['username'], 'bob')


class TestInitAI(unittest.TestCase):
    def setUp(self):
        self.config = {'ai': {'provider': 'ghcopilot', 'skills': True}, 'repos': []}
        self.enterContext(patch('dev_cli.core.dev_config.load_config', side_effect=lambda: self.config))
        self.enterContext(patch('dev_cli.core.dev_config.OVERRIDE_CONFIG_FILE'))
        self.enterContext(patch('dev_cli.dev.init.load_jsonc', side_effect=lambda _: dict(self.config)))
        self.save = self.enterContext(patch('dev_cli.core.dev_config.save_config'))
        self.setup = self.enterContext(patch('dev.ai.setup_ai', return_value=0))
        self.interactive = self.enterContext(patch('sys.stdin.isatty', return_value=True))
        self.answer = self.enterContext(patch('builtins.input', return_value=''))
        self.error = self.enterContext(patch('dev_cli.core.terminal.emit_error'))

    def test_enter_accepts_suggested_copilot(self):
        self.assertEqual(init._init_ai(), 0)
        self.assertIn('[ghcopilot]', self.answer.call_args.args[0])
        self.assertEqual(self.setup.call_args.args[0], self.config)
        self.save.assert_not_called()

    def test_claude_choice_is_saved_and_dispatched(self):
        self.answer.return_value = 'claude'
        self.setup.return_value = 1
        self.assertEqual(init._init_ai(), 1)
        selected = self.save.call_args.args[0]
        self.assertEqual(selected['ai'], {'provider': 'claude', 'skills': True})
        self.assertEqual(self.setup.call_args.args[0], selected)
        self.assertEqual(self.config['ai']['provider'], 'ghcopilot')

    def test_none_choice_disables_setup_and_is_saved(self):
        self.answer.return_value = 'none'
        self.assertEqual(init._init_ai(), 0)
        self.assertEqual(self.save.call_args.args[0]['ai']['provider'], 'none')
        self.assertEqual(self.setup.call_args.args[0]['ai']['provider'], 'none')

    def test_existing_choice_is_suggested_without_overwriting_it(self):
        self.config['ai']['provider'] = 'none'
        self.assertEqual(init._init_ai(), 0)
        self.assertIn('[none]', self.answer.call_args.args[0])
        self.assertEqual(self.setup.call_args.args[0]['ai']['provider'], 'none')
        self.save.assert_not_called()

    def test_noninteractive_uses_default_without_prompt(self):
        self.config = {}
        self.interactive.return_value = False
        self.assertEqual(init._init_ai(), 0)
        self.answer.assert_not_called()
        self.assertEqual(self.save.call_args.args[0]['ai']['provider'], 'ghcopilot')

    def test_noninteractive_preserves_saved_opt_out(self):
        self.config['ai']['provider'] = 'none'
        self.interactive.return_value = False
        self.assertEqual(init._init_ai(), 0)
        self.answer.assert_not_called()
        self.save.assert_not_called()
        self.assertEqual(self.setup.call_args.args[0]['ai']['provider'], 'none')

    def test_invalid_choice_does_not_save_or_install(self):
        self.answer.return_value = 'unknown'
        self.assertEqual(init._init_ai(), 1)
        self.save.assert_not_called()
        self.setup.assert_not_called()
        self.error.assert_called_once()

    def test_the_provider_setup_reports_through_the_dev_module_it_is_handed(self):
        self.config['ai']['provider'] = 'none'
        self.interactive.return_value = False
        self.setup.side_effect = SETUP_AI
        with patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(init._init_ai(), 0)
        self.assertIn('AI setup disabled (ai.provider: none).', out.getvalue())

    def test_closed_prompt_uses_suggested_provider(self):
        self.answer.side_effect = EOFError
        self.assertEqual(init._init_ai(), 0)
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
        runtime_patch = patch('dev_cli.dev.init.runtime.ensure_python', return_value=Path(sys.executable))
        runtime_patch.start()
        self.addCleanup(runtime_patch.stop)
        ai_patch = patch('dev.ai.setup_ai', return_value=0)
        ai_patch.start()
        self.addCleanup(ai_patch.stop)
        tools_patch = patch('dev_cli.dev.init._init_bash_tools', return_value=0)
        self.bash_tools = tools_patch.start()
        self.addCleanup(tools_patch.stop)
        self.jq_setup = self.enterContext(patch('dev_cli.dev.init._init_jq', return_value=0))
        self.user_path = self.enterContext(patch('dev_cli.dev.init._init_user_path', return_value=0))
        self.markdownlint = self.enterContext(patch('dev_cli.dev.init._init_markdownlint'))

        self.orig_script_dir = dev_config.SCRIPT_DIR
        self.orig_config_dir = dev_config.CONFIG_DIR
        self.orig_override_config_file = dev_config.OVERRIDE_CONFIG_FILE
        self.orig_sample_config_file = dev_config.SAMPLE_CONFIG_FILE
        dev_config.SCRIPT_DIR = self.tmpdir / 'dev_cli'  # no real python3 shim here
        dev_config.CONFIG_DIR = self.home
        dev_config.OVERRIDE_CONFIG_FILE = self.home / 'dev_config.json'
        dev_config.SAMPLE_CONFIG_FILE = self.tmpdir / 'dev_cli' / 'dev_config.json'
        dev_config.SAMPLE_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        dev_config.SAMPLE_CONFIG_FILE.write_text(json.dumps({
            'workspaceRoots': {'example-machine': '$HOME'}, 'identity': {'username': ''}}))

    def tearDown(self):
        dev_config.SCRIPT_DIR = self.orig_script_dir
        dev_config.CONFIG_DIR = self.orig_config_dir
        dev_config.OVERRIDE_CONFIG_FILE = self.orig_override_config_file
        dev_config.SAMPLE_CONFIG_FILE = self.orig_sample_config_file
        shutil.rmtree(self.tmpdir)

    @patch.dict(os.environ, {'SHELL': '/bin/zsh'})
    @patch('dev_cli.core.terminal.get_os_type', return_value='linux')
    @patch('sys.stdin')
    def test_restores_deleted_artifacts(self, mock_stdin, _mock_os):
        mock_stdin.isatty.return_value = False
        self.assertEqual(init.cmd_init(None), 0)
        zshrc = self.home / '.zshrc'
        env_path = init._env_path()
        self.assertTrue(zshrc.is_file())
        self.assertTrue(dev_config.OVERRIDE_CONFIG_FILE.is_file())
        self.assertTrue(env_path.is_file())

        # Simulate loss of each artifact independently of the others.
        zshrc.unlink()
        dev_config.OVERRIDE_CONFIG_FILE.unlink()
        env_path.unlink()

        self.assertEqual(init.cmd_init(None), 0)
        self.assertIn(init.ZSHRC_SOURCE_LINE, zshrc.read_text())
        self.assertTrue(dev_config.OVERRIDE_CONFIG_FILE.is_file())
        self.assertTrue(env_path.is_file())

    @patch.dict(os.environ, {'SHELL': '/bin/zsh'})
    @patch('dev_cli.core.terminal.get_os_type', return_value='linux')
    @patch('sys.stdin')
    def test_does_not_clobber_customizations(self, mock_stdin, _mock_os):
        mock_stdin.isatty.return_value = False
        self.assertEqual(init.cmd_init(None), 0)
        dev_config.OVERRIDE_CONFIG_FILE.write_text(json.dumps({'identity': {'username': 'kept'}}))
        env_path = init._env_path()
        env_path.write_text('export CUSTOM=1\n')
        (self.home / '.zshrc').write_text(
            f'export CUSTOM_RC=1\n{init.ZSHRC_SOURCE_LINE}\n')

        self.assertEqual(init.cmd_init(None), 0)
        self.assertEqual(json.loads(dev_config.OVERRIDE_CONFIG_FILE.read_text()),
                         {'identity': {'username': 'kept'}, 'ai': {'provider': 'ghcopilot'}, 'repos': []})
        self.assertEqual(env_path.read_text(), 'export CUSTOM=1\n')
        self.assertIn('export CUSTOM_RC=1', (self.home / '.zshrc').read_text())

    def test_python_failure_does_not_register_broken_profiles(self):
        with patch('dev_cli.dev.init.runtime.ensure_python', side_effect=RuntimeError('download failed')):
            with self.assertRaisesRegex(RuntimeError, 'download failed'):
                init.cmd_init(None)
        self.assertFalse((self.home / '.zshrc').exists())
        self.assertFalse((self.home / '.psrc.ps1').exists())
        self.assertFalse(dev_config.OVERRIDE_CONFIG_FILE.exists())

    @patch('dev_cli.dev.init._init_ai', return_value=0)
    @patch('dev_cli.dev.init._init_windows', return_value=0)
    @patch('dev_cli.core.terminal.setup_windows_terminal', return_value=0)
    @patch('sys.stdin')
    def test_bash_tools_are_provisioned_only_for_registered_platforms(
            self, stdin, _terminal, _windows, _ai):
        stdin.isatty.return_value = False
        for system, shell, expected in (
                ('windows', 'system', 0), ('windows', 'bash', 1),
                ('linux', 'system', 1), ('darwin', 'system', 1)):
            with self.subTest(system=system, shell=shell), \
                    patch('dev_cli.core.terminal.get_os_type', return_value=system), \
                    patch('dev_cli.core.dev_config.load_config', return_value={'defaultShell': shell}):
                self.bash_tools.reset_mock()
                self.user_path.reset_mock()
                self.assertEqual(init.cmd_init(None), 0)
                self.assertEqual(self.bash_tools.call_count, expected)
                self.assertEqual(self.user_path.call_count, int(system == 'windows'))

    @patch('dev_cli.dev.init._init_ai')
    @patch('dev_cli.core.terminal.get_os_type', return_value='linux')
    @patch('sys.stdin')
    def test_bash_install_failure_stops_init(self, stdin, _system, ai_setup):
        stdin.isatty.return_value = False
        self.bash_tools.return_value = 1
        self.assertEqual(init.cmd_init(None), 1)
        ai_setup.assert_not_called()

    @patch('dev_cli.dev.init._init_ai')
    @patch('sys.stdin.isatty', return_value=False)
    def test_jq_failure_stops_init_before_registering_profiles(self, _stdin, ai_setup):
        self.jq_setup.return_value = 1
        self.assertEqual(init.cmd_init(None), 1)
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
            with self.subTest(system=system), patch('dev_cli.core.terminal.get_os_type', return_value=system):
                hooks = self.home / 'dev_env'
                hooks.mkdir(exist_ok=True)
                original = hooks / legacy
                original.write_text('# custom settings\n', encoding='utf-8')
                self.assertEqual(init._init_env_stub(), 0)
                hook = hooks / name
                self.assertEqual(init._env_path(), hook)
                self.assertNotIn(legacy, hook.read_text())
                self.assertNotIn('exec zsh', hook.read_text())
                self.assertNotIn('# custom settings', hook.read_text())
                self.assertEqual(original.read_text(), '# custom settings\n')
                hook.write_text('# customized platform hook\n', encoding='utf-8')
                self.assertEqual(init._init_env_stub(), 0)
                self.assertEqual(hook.read_text(), '# customized platform hook\n')


if __name__ == '__main__':
    unittest.main()

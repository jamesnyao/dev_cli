"""Tests for resolving and rendering named shell environments."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from dev_cli.core import environments
from tests import ROOT

POWERSHELL = shutil.which('pwsh') or shutil.which('powershell')
BASH = None if os.name == 'nt' else shutil.which('bash')


class TestResolve(unittest.TestCase):
    def test_expands_workspace_and_home(self):
        resolved = environments.resolve({
            'path': ['$DEV/tools', '$HOME/bin'],
            'env': {'TOOLS': '$DEV/tools', 'MODE': 'fast', 'GONE': None},
            'cwd': '$DEV/src',
        }, Path('/work'))
        self.assertEqual(resolved['path'], [os.path.normpath('/work/tools'),
                                            os.path.normpath(str(Path.home() / 'bin'))])
        self.assertEqual(resolved['env'], {
            'TOOLS': os.path.normpath('/work/tools'), 'MODE': 'fast', 'GONE': None})
        self.assertEqual(resolved['cwd'], os.path.normpath('/work/src'))

    def test_does_not_leak_dev_variable(self):
        with patch.dict(os.environ, {'DEV': 'original'}):
            environments.resolve({'path': ['$DEV']}, Path('/work'))
            self.assertEqual(os.environ['DEV'], 'original')

    def test_rejects_invalid_entries(self):
        for entry in ({'path': 'not-a-list'}, {'env': {'BAD NAME': 'x'}},
                      {'env': {'PATH': 'x'}}, {'env': {'N': 1}}, {'cwd': 5}, []):
            with self.assertRaises(ValueError):
                environments.resolve(entry, Path('/work'))

    def test_git_bash_paths(self):
        self.assertEqual(environments.posix_path('C:\\Users\\me\\tools'), '/c/Users/me/tools')
        self.assertEqual(environments.posix_path('D:\\'), '/d')
        self.assertEqual(environments.posix_path('/usr/bin'), '/usr/bin')


@unittest.skipUnless(POWERSHELL, 'requires PowerShell')
class TestPowerShellRender(unittest.TestCase):
    def test_switching_rebuilds_path_and_clears_previous_variables(self):
        with tempfile.TemporaryDirectory(prefix="dev set '") as temp:
            target = Path(temp).resolve()
            first = environments.render('first', {
                'path': [str(target / 'a')], 'env': {'ONLY_FIRST': "it's", 'SHARED': 'one'},
                'cwd': str(target)}, 'pwsh')
            second = environments.render('second', {
                'path': [str(target / 'b')], 'env': {'SHARED': 'two', 'EMPTY': ''},
                'cwd': str(target / 'missing')}, 'pwsh')
            script = target / 'apply.ps1'
            script.write_text(
                f"$env:PATH = 'base'\n{first}"
                "$after1 = @($env:PATH, $env:ONLY_FIRST, (Get-Location).Path)\n"
                f"{second}"
                "@($after1 + @($env:PATH, \"$env:ONLY_FIRST\", $env:SHARED, $env:DEV_ENV,"
                " \"$env:EMPTY\")) | ConvertTo-Json -Compress\n", encoding='utf-8')
            env = {k: v for k, v in os.environ.items()
                   if k not in ('DEV_BASE_PATH', 'DEV_SET_VARS', 'DEV_ENV')}
            result = subprocess.run(
                [POWERSHELL, '-NoProfile', '-NonInteractive', '-File', str(script)],
                env=env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            values = json.loads(result.stdout.strip().splitlines()[-1])
            sep = os.pathsep
            self.assertEqual(values[:3], [f'{target / "a"}{sep}base', "it's", str(target)])
            self.assertEqual(values[3:], [f'{target / "b"}{sep}base', '', 'two', 'second', ''])
            self.assertIn('Directory does not exist', result.stdout + result.stderr)

    def test_a_typographic_quote_stays_inside_the_value(self):
        # PowerShell ends a single-quoted string at U+2018 to U+201B as well as ', so this value ran its middle as code.
        value = 'x\u2019; $env:INJECTED = 1; \u2018'
        with tempfile.TemporaryDirectory() as temp:
            script = Path(temp) / 'apply.ps1'
            # A byte order mark, so Windows PowerShell reads the quotes as UTF-8.
            script.write_text(environments.render('quoted', {'path': [], 'env': {'QUOTED': value}, 'cwd': ''}, 'pwsh')
                              + '@($env:QUOTED, "$env:INJECTED") | ConvertTo-Json -Compress\n', encoding='utf-8-sig')
            env = {k: v for k, v in os.environ.items() if k not in ('DEV_BASE_PATH', 'DEV_SET_VARS', 'INJECTED')}
            result = subprocess.run([POWERSHELL, '-NoProfile', '-NonInteractive', '-File', str(script)],
                                    env=env, text=True, capture_output=True, encoding='utf-8')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout.strip().splitlines()[-1]), [value, ''])


@unittest.skipUnless(BASH, 'requires a native bash')
class TestPosixRender(unittest.TestCase):
    def test_switching_rebuilds_path_and_clears_previous_variables(self):
        with tempfile.TemporaryDirectory(prefix="dev set '") as temp:
            target = Path(temp)
            first = environments.render('first', {
                'path': [str(target / 'a')], 'env': {'ONLY_FIRST': "it's", 'GONE': None},
                'cwd': str(target)}, 'bash', windows=False)
            second = environments.render('second', {
                'path': [], 'env': {'SHARED': 'two'}, 'cwd': None}, 'bash', windows=False)
            result = subprocess.run(
                [BASH, '--noprofile', '--norc', '-c',
                 f'export GONE=x; {first} printf "%s\\n" "$PATH" "$ONLY_FIRST" "$PWD" "${{GONE:-unset}}"; '
                 f'{second} printf "%s\\n" "$PATH" "${{ONLY_FIRST:-unset}}" "$SHARED" "$DEV_ENV"'],
                env={'PATH': '/usr/bin:/bin', 'HOME': str(target)}, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), [
                f'{target / "a"}:/usr/bin:/bin', "it's", str(target), 'unset',
                '/usr/bin:/bin', 'unset', 'two', 'second'])


@unittest.skipUnless(os.name == 'nt' and POWERSHELL, 'requires Windows PowerShell')
class TestPowerShellDevFunction(unittest.TestCase):
    def test_set_is_evaluated_in_session_and_cached(self):
        with tempfile.TemporaryDirectory(prefix='dev set ') as temp:
            home = Path(temp).resolve()
            tool = home / 'dev_cli'
            (tool / 'shell').mkdir(parents=True)
            shutil.copy2(ROOT / 'shell' / 'profile.ps1', tool / 'shell')
            (tool / 'setup').mkdir()
            for original in (ROOT / 'setup').glob('install_*.ps1'):
                (tool / 'setup' / original.name).write_text('', encoding='utf-8')
            (tool / 'dev.ps1').write_text(
                'switch ($args[0]) {\n'
                '  python { Write-Output $HOME }\n'
                '  repo { Write-Output $HOME }\n'
                '  set { Add-Content "$HOME\\calls" ($args -join " "); '
                "Write-Output \"`$env:SET_TEST = '$($args[1])'\" }\n"
                '  default { Write-Output "passthrough $args" }\n'
                '}\nexit 0\n', encoding='utf-8')
            quoted_home = str(home).replace("'", "''")
            command = [
                POWERSHELL, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                '-Command', f"$ErrorActionPreference='Stop'; Set-Variable HOME '{quoted_home}' -Force; "
                '. "$HOME\\dev_cli\\shell\\profile.ps1"; dev set alpha; dev set alpha; '
                '@($env:SET_TEST, (dev pr list)) | ConvertTo-Json -Compress']
            env = dict(os.environ, USERPROFILE=str(home), DEVCONFIG='example-machine')
            env.pop('DEV_CONFIG_OVERRIDE', None)
            result = subprocess.run(command, env=env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), ['alpha', 'passthrough pr list'])
            self.assertEqual((home / 'calls').read_text(encoding='utf-8').split(),
                             ['set', 'alpha', '--shell', 'pwsh'])


@unittest.skipUnless(os.name == 'nt' and POWERSHELL, 'requires Windows PowerShell')
class TestPowerShellDevShim(unittest.TestCase):
    def test_set_applies_in_a_session_without_the_dev_function(self):
        with tempfile.TemporaryDirectory(prefix='dev shim ') as temp:
            tool = Path(temp).resolve()
            target = tool / "it's here"
            target.mkdir()
            shutil.copy2(ROOT / 'dev.ps1', tool)
            (tool / 'runtime.ps1').write_text(
                'Add-Content "$PSScriptRoot\\calls" ($args -join " ")\n'
                "if ($args -contains '--shell') { Get-Content \"$PSScriptRoot\\switch.ps1\" } "
                "else { Write-Output 'listed' }\nexit 0\n", encoding='utf-8')
            quoted_target = str(target).replace("'", "''")
            (tool / 'switch.ps1').write_text(
                f"$env:SET_TEST = 'alpha'\nSet-Location -LiteralPath '{quoted_target}'\n", encoding='utf-8')
            shim = str(tool / 'dev.ps1').replace("'", "''")
            command = [
                POWERSHELL, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-Command',
                f"$ErrorActionPreference='Stop'; & '{shim}' set alpha; $Code = $LASTEXITCODE; "
                f"$Listed = & '{shim}' set; "
                '@($env:SET_TEST, (Get-Location).Path, $Code, $Listed) | ConvertTo-Json -Compress']
            env = dict(os.environ)
            env.pop('SET_TEST', None)
            result = subprocess.run(command, env=env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), ['alpha', str(target), 0, 'listed'])
            self.assertEqual((tool / 'calls').read_text(encoding='utf-8').splitlines(),
                             ['--dev set alpha --shell pwsh', '--dev set'])


if __name__ == '__main__':
    unittest.main()

"""Tests for the parallel unittest runner and dev test dispatch."""

import argparse
from contextlib import redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import dev
from dev_cli.dev import test as runner
from dev_cli.core import dev_config


class TestParallelRunner(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def write(self, name, source):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding='utf-8')

    def run_suite(self):
        output = StringIO()
        with redirect_stdout(output):
            status = runner.run(self.root, workers=2)
        return status, output.getvalue()

    def test_counts_cases_and_prints_full_failing_module_output(self):
        self.write('test_good.py', '''
import unittest
class Good(unittest.TestCase):
    def test_pass(self):
        print("passing output must stay quiet")
    @unittest.skip("fixture skip")
    def test_skip(self):
        pass
''')
        self.write('test_bad.py', '''
import unittest
class Bad(unittest.TestCase):
    def test_subtests(self):
        print("failure output marker")
        for n in range(2):
            with self.subTest(n=n):
                self.assertEqual(n, 9)
''')
        status, output = self.run_suite()
        self.assertEqual(status, 1)
        self.assertIn('--- test_bad.Bad failed ---', output)
        self.assertIn('failure output marker', output)
        self.assertIn('Traceback', output)
        self.assertIn('AssertionError', output)
        self.assertNotIn('passing output must stay quiet', output)
        self.assertIn('1 passed, 1 failed, 1 skipped (3 total)', output)

    def test_import_error_is_reported_as_failure(self):
        self.write('test_broken.py', 'raise RuntimeError("import marker")\n')
        status, output = self.run_suite()
        self.assertEqual(status, 1)
        self.assertIn('test_broken.py failed', output)
        self.assertIn('RuntimeError: import marker', output)
        self.assertIn('0 passed, 1 failed, 0 skipped', output)

    def test_crashed_worker_reports_incomplete_counts(self):
        self.write('test_crash.py', 'import os\nos._exit(7)\n')
        status, output = self.run_suite()
        self.assertEqual(status, 1)
        self.assertIn('test_crash.py failed', output)
        self.assertIn('incomplete: worker failed', output)

    def test_multiple_failed_modules_each_report_output(self):
        for name in ('first', 'second'):
            self.write(f'test_{name}.py', f'''
import unittest
class Broken(unittest.TestCase):
    def test_failure(self):
        self.fail("{name} failure marker")
''')
        status, output = self.run_suite()
        self.assertEqual(status, 1)
        for name in ('first', 'second'):
            self.assertIn(f'--- test_{name}.Broken failed ---', output)
            self.assertIn(f'{name} failure marker', output)
        self.assertIn('0 passed, 2 failed, 0 skipped (2 total)', output)

    def test_class_fixture_failure_is_counted(self):
        self.write('test_fixture.py', '''
import unittest
class Broken(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raise RuntimeError("fixture marker")
    def test_not_run(self): pass
''')
        status, output = self.run_suite()
        self.assertEqual(status, 1)
        self.assertIn('fixture marker', output)
        self.assertIn('0 passed, 1 failed, 0 skipped (1 total)', output)

    def test_expected_failure_and_unexpected_success_are_counted(self):
        self.write('test_expected.py', '''
import unittest
class Expected(unittest.TestCase):
    @unittest.expectedFailure
    def test_expected_failure(self): self.fail("expected")
    @unittest.expectedFailure
    def test_unexpected_success(self): pass
''')
        status, output = self.run_suite()
        self.assertEqual(status, 1)
        self.assertIn('UNEXPECTED SUCCESS', output)
        self.assertIn('1 passed, 1 failed, 0 skipped (2 total)', output)

    def test_skipped_class_fixture_is_counted(self):
        self.write('test_skipped_fixture.py', '''
import unittest
class Skipped(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raise unittest.SkipTest("fixture unavailable")
    def test_not_run(self): pass
''')
        status, output = self.run_suite()
        self.assertEqual(status, 0)
        self.assertIn('0 passed, 0 failed, 1 skipped (1 total)', output)

    def test_classes_in_one_module_run_in_separate_processes(self):
        self.write('test_split.py', '''
import os, unittest
from pathlib import Path
class First(unittest.TestCase):
    def test_pid(self): Path(__file__).with_name("first.pid").write_text(str(os.getpid()))
class Second(unittest.TestCase):
    def test_pid(self): Path(__file__).with_name("second.pid").write_text(str(os.getpid()))
''')
        status, output = self.run_suite()
        self.assertEqual(status, 0, output)
        self.assertIn('2 passed, 0 failed, 0 skipped (2 total)', output)
        self.assertNotEqual((self.root / 'first.pid').read_text(), (self.root / 'second.pid').read_text())

    def test_module_load_tests_runs_the_whole_module(self):
        self.write('test_custom.py', '''
import unittest
class Hidden(unittest.TestCase):
    def test_hidden(self): self.fail("load_tests must choose the cases")
class Chosen(unittest.TestCase):
    def test_chosen(self): self.fail("chosen marker")
def load_tests(loader, tests, pattern):
    return loader.loadTestsFromTestCase(Chosen)
''')
        status, output = self.run_suite()
        self.assertEqual(status, 1)
        self.assertIn('--- test_custom.py failed ---', output)
        self.assertIn('chosen marker', output)
        self.assertIn('0 passed, 1 failed, 0 skipped (1 total)', output)

    def test_output_after_the_result_line_does_not_break_the_run(self):
        self.write('test_late.py', '''
import atexit, unittest
atexit.register(lambda: print("late output"))
class Late(unittest.TestCase):
    def test_pass(self): pass
''')
        status, output = self.run_suite()
        self.assertEqual(status, 0, output)
        self.assertIn('1 passed, 0 failed, 0 skipped (1 total)', output)

    def test_nested_packages_run_each_class_by_its_dotted_name(self):
        # tests/ mirrors the code, so two packages can each hold a module with the same name.
        for package in ('tests', 'tests/alfa', 'tests/beta'):
            self.write(f'{package}/__init__.py', '')
        for package in ('alfa', 'beta'):
            self.write(f'tests/{package}/test_same.py', f'''
import sys, unittest
class Same(unittest.TestCase):
    def test_imported_by_its_dotted_name(self):
        self.assertEqual(__name__, "tests.{package}.test_same")
        self.assertNotIn({str(Path(runner.__file__).parent)!r}, sys.path)
    def test_fails(self): self.fail("{package} marker")
''')
        status, output = self.run_suite()
        self.assertEqual(status, 1)
        for package in ('alfa', 'beta'):
            self.assertIn(f'--- tests.{package}.test_same.Same failed ---', output)
            self.assertIn(f'{package} marker', output)
        self.assertIn('2 passed, 2 failed, 0 skipped (4 total)', output)

    def test_package_load_tests_and_modules_are_discovered_once(self):
        self.write('test_top.py', '''
import unittest
class Top(unittest.TestCase):
    def test_top(self): pass
''')
        self.write('pkg/__init__.py', '''
import unittest
def load_tests(loader, tests, pattern):
    assert pattern == "test_*.py"
    return loader.loadTestsFromName("pkg.chosen")
''')
        self.write('pkg/chosen.py', '''
import unittest
class Chosen(unittest.TestCase):
    def test_chosen(self): pass
''')
        self.write('pkg/test_not_chosen.py', 'raise RuntimeError("should not be discovered")\n')
        status, output = self.run_suite()
        self.assertEqual(status, 0, output)
        self.assertIn('2 passed, 0 failed, 0 skipped (2 total)', output)


class TestDevTestCommand(unittest.TestCase):
    def setUp(self):
        self.names = self.enterContext(patch('dev_cli.dev.test._check_public_names', return_value=0))

    def test_teammate_names_fail_an_otherwise_clean_run(self):
        self.names.return_value = 1
        with patch('dev_cli.dev.test.run', return_value=0), \
             patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0)):
            self.assertEqual(runner.cmd_test(argparse.Namespace(serial=False, wsl=False)), 1)
        self.names.assert_called_once_with(dev_config.SCRIPT_DIR)

    def test_parallel_failure_still_runs_pylint(self):
        with patch('dev_cli.dev.test.run', return_value=1) as run, \
             patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0)) as lint:
            self.assertEqual(runner.cmd_test(argparse.Namespace(serial=False, wsl=False)), 1)
        run.assert_called_once_with(dev_config.SCRIPT_DIR)
        self.assertIn('pylint', lint.call_args.args[0])

    def test_lint_failure_is_reported_after_successful_parallel_suite(self):
        with patch('dev_cli.dev.test.run', return_value=0), \
             patch('subprocess.run', return_value=subprocess.CompletedProcess([], 7)):
            self.assertEqual(runner.cmd_test(argparse.Namespace(serial=False, wsl=False)), 7)

    def test_serial_uses_existing_discovery_and_still_runs_lint(self):
        with patch('subprocess.run', side_effect=[
                subprocess.CompletedProcess([], 3), subprocess.CompletedProcess([], 0)]) as run:
            self.assertEqual(runner.cmd_test(argparse.Namespace(serial=True, wsl=False)), 3)
        self.assertEqual(run.call_args_list[0].args[0][1:],
                         ['-u', '-m', 'unittest', 'discover', '-p', 'test_*.py', '-b'])
        self.assertIn('pylint', run.call_args_list[1].args[0])

    def test_serial_argument_is_dispatched(self):
        with patch('sys.argv', ['dev', 'test', '--serial']), \
             patch('dev.trust_claude_workspace'), patch('dev_cli.core.dev_config.get_base_path', return_value='.'), \
             patch('dev_cli.dev.test.cmd_test', return_value=0) as command:
            self.assertEqual(dev.main(), 0)
        self.assertTrue(command.call_args.args[0].serial)

    def test_wsl_runs_after_a_windows_failure_and_lint_still_runs(self):
        with patch('dev_cli.dev.test.run', return_value=1), patch('dev_cli.dev.test._test_wsl', return_value=2) as wsl, \
             patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0)) as lint:
            self.assertEqual(runner.cmd_test(argparse.Namespace(serial=False, wsl=True)), 1)
        wsl.assert_called_once_with()
        self.assertIn('pylint', lint.call_args.args[0])
        with patch('dev_cli.dev.test.run', return_value=0), patch('dev_cli.dev.test._test_wsl', return_value=2), \
             patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0)):
            self.assertEqual(runner.cmd_test(argparse.Namespace(serial=False, wsl=True)), 2)

    def test_wsl_copy_is_the_working_tree_with_git_modes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(['git', 'init', '-q', str(root)], check=True)
            (root / '.gitignore').write_text('ignored.txt\n')
            (root / 'tool').write_text('old\n')
            subprocess.run(['git', '-C', str(root), 'add', '.'], check=True)
            subprocess.run(['git', '-C', str(root), 'update-index', '--chmod=+x', 'tool'], check=True)
            (root / 'tool').write_bytes(b'edited\n')
            (root / 'new.py').write_text('new\n')
            (root / 'ignored.txt').write_text('scratch\n')
            with tarfile.open(fileobj=BytesIO(runner._working_tree_tar(root))) as archive:
                members = {member.name: member for member in archive.getmembers()}
                self.assertEqual(sorted(members), ['.gitignore', 'new.py', 'tool'])
                self.assertEqual((members['tool'].mode, members['new.py'].mode), (0o755, 0o644))
                self.assertEqual(archive.extractfile('tool').read(), b'edited\n')

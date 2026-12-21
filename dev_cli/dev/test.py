"""`dev test`: run discovered unittest classes in separate processes, then lint.

Each worker runs this file by its path, in checkouts and fixtures without dev_cli on sys.path, so the module imports
nothing from dev_cli at the top; the `dev test` command's own functions import what they use when called.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
import fnmatch
import importlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import unittest


_PATTERN = 'test_*.py'
_RESULT = '\n__DEV_TEST_RESULT__'
_CLASSES = '\n__DEV_TEST_CLASSES__'
_MAX_WORKERS = 8


class _CountingResult(unittest.TextTestResult):
    """Count test cases, treating failed subtests as a single failed case."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.counts = {'passed': 0, 'failed': 0, 'skipped': 0}
        self.current = None
        self.outcome = None

    def startTest(self, test):
        super().startTest(test)
        self.current = test
        self.outcome = 'passed'

    def stopTest(self, test):
        self.counts[self.outcome] += 1
        self.current = None
        super().stopTest(test)

    def addError(self, test, err):
        if self.current is None:
            self.counts['failed'] += 1
        else:
            self.outcome = 'failed'
        super().addError(test, err)

    def addFailure(self, test, err):
        self.outcome = 'failed'
        super().addFailure(test, err)

    def addSubTest(self, test, subtest, err):
        if err is not None:
            self.outcome = 'failed'
        super().addSubTest(test, subtest, err)

    def addSkip(self, test, reason):
        if self.current is None:
            self.counts['skipped'] += 1
        elif test is self.current and self.outcome != 'failed':
            self.outcome = 'skipped'
        super().addSkip(test, reason)

    def addUnexpectedSuccess(self, test):
        self.outcome = 'failed'
        super().addUnexpectedSuccess(test)


def _partitions(root, folder=None):
    """Mirror unittest's discovery: each test module, by its path from `root`, through nested packages, and each
    package whose `__init__` defines `load_tests`, which then chooses its own tests."""
    partitions = []
    for path in sorted((folder or root).iterdir()):
        relative = path.relative_to(root).as_posix()
        if (path.is_file() and unittest.loader.VALID_MODULE_NAME.match(path.name)
                and fnmatch.fnmatch(path.name, _PATTERN)):
            partitions.append(('module', relative))
        elif path.is_dir() and (path / '__init__.py').is_file():
            if 'load_tests' in (path / '__init__.py').read_text(encoding='utf-8', errors='replace'):
                partitions.append(('package', relative))
            else:
                partitions.extend(_partitions(root, path))
    return partitions


def _module(name):
    """The dotted module name for a partition's path, such as `tests.ai.test_cli` for `tests/ai/test_cli.py`."""
    return name.removesuffix('.py').replace('/', '.')


def _import_root():
    """Import from the checkout (the working directory) only: run by its path, this file's own folder would be first
    on sys.path, where its sibling modules could shadow the ones a test means."""
    sys.path[0] = str(Path.cwd())


def _list_classes(name):
    """Print a module's TestCase classes and their case counts."""
    _import_root()
    module = importlib.import_module(_module(name))
    loader = unittest.TestLoader()
    classes = {} if hasattr(module, 'load_tests') else {
        attribute: loader.loadTestsFromTestCase(value).countTestCases()
        for attribute, value in vars(module).items()
        if isinstance(value, type) and issubclass(value, unittest.TestCase)}
    print(_CLASSES + json.dumps(classes), flush=True)
    return 0


def _worker(kind, name, test_class=None):
    root = Path.cwd()
    _import_root()
    loader = unittest.TestLoader()
    if kind == 'package':
        suite = loader.discover(str(root / name), pattern=_PATTERN, top_level_dir=str(root))
    else:
        suite = loader.loadTestsFromName(f'{_module(name)}.{test_class}' if test_class else _module(name))
    result = unittest.TextTestRunner(buffer=True, resultclass=_CountingResult).run(suite)
    print(_RESULT + json.dumps(result.counts), flush=True)
    return 0 if result.wasSuccessful() else 1


def _python(root, *arguments):
    return subprocess.run([sys.executable, '-u', str(Path(__file__).resolve()), *arguments],
                          cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                          encoding='utf-8', errors='replace', check=False)


def _units(root, kind, name):
    """Split a module into its TestCase classes; anything unusual runs whole."""
    whole = [(0, kind, name, None)]
    if kind != 'module':
        return whole
    result = _python(root, '--list', kind, name)
    _, separator, metadata = result.stdout.rpartition(_CLASSES)
    try:
        classes = json.loads(metadata.partition('\n')[0]) if separator and not result.returncode else {}
    except ValueError:
        return whole
    units = [(count, kind, name, test_class) for test_class, count in classes.items() if count]
    return units or whole


def _run_unit(root, kind, name, test_class):
    label = f'{_module(name)}.{test_class}' if test_class else name
    failed = {'passed': 0, 'failed': 1, 'skipped': 0}
    arguments = ['--worker', kind, name] + ([test_class] if test_class else [])
    try:
        result = _python(root, *arguments)
    except OSError as error:
        return label, failed, str(error), True
    output, separator, metadata = result.stdout.rpartition(_RESULT)
    # Output printed after the result line (for example by an atexit handler) is not part of it.
    metadata, _, late = metadata.partition('\n')
    output += late
    try:
        counts = json.loads(metadata) if separator else None
        if (not isinstance(counts, dict) or set(counts) != {'passed', 'failed', 'skipped'}
                or any(not isinstance(value, int) or isinstance(value, bool) or value < 0
                       for value in counts.values())):
            raise ValueError('invalid test result')
    except (ValueError, TypeError):
        return label, failed, result.stdout, True
    incomplete = bool(result.returncode and not counts['failed'])
    if incomplete:
        counts['failed'] += 1
    return label, counts, output if result.returncode or counts['failed'] else '', incomplete


def run(root, workers=None):
    """Run discovered test classes in parallel and report failures and aggregate counts."""
    root = Path(root)
    counts = {'passed': 0, 'failed': 0, 'skipped': 0}
    incomplete = False
    workers = workers or min(os.cpu_count() or 1, _MAX_WORKERS)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        listed = pool.map(lambda partition: _units(root, *partition), _partitions(root))
        # Larger classes start first so they are less likely to finish last.
        units = sorted((unit for units in listed for unit in units), key=lambda unit: -unit[0])
        futures = [pool.submit(_run_unit, root, *unit[1:]) for unit in units]
        for future in as_completed(futures):
            label, result, output, missing = future.result()
            for key in counts:
                counts[key] += result[key]
            if output or missing:
                print(f'\n--- {label} failed ---\n{output}', flush=True)
            incomplete |= missing
    total = sum(counts.values())
    print(f"\nTests: {counts['passed']} passed, {counts['failed']} failed, "
          f"{counts['skipped']} skipped ({total} total)"
          f"{' (incomplete: worker failed)' if incomplete else ''}", flush=True)
    return int(counts['failed'] > 0 or incomplete)


def _working_tree_tar(root):
    """Tar the checkout as tests see it: tracked files with git's modes, plus untracked unignored files."""
    def git_paths(*arguments):
        listing = subprocess.run(['git', '-C', str(root), 'ls-files', '-z', *arguments],
                                 capture_output=True, check=True).stdout
        return [entry.decode('utf-8') for entry in listing.split(b'\0') if entry]

    modes = {}
    for entry in git_paths('-s'):
        info, path = entry.split('\t', 1)
        modes[path] = int(info.split()[0], 8) & 0o777
    for path in git_paths('-o', '--exclude-standard'):
        modes.setdefault(path, 0o644)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w') as archive:
        for path, mode in sorted(modes.items()):
            source = root / path
            if source.is_file():
                member = archive.gettarinfo(str(source), arcname=path)
                member.mode = mode
                with source.open('rb') as content:
                    archive.addfile(member, content)
    return buffer.getvalue()


def _test_wsl():
    """Run the unit suite in WSL against a throwaway copy of this checkout's working tree."""
    from dev_cli.core import dev_config, terminal  # pylint: disable=import-outside-toplevel
    if terminal.get_os_type() != 'windows' or not shutil.which('wsl'):
        terminal.emit_error("dev test --wsl needs Windows with WSL installed")
        return 1
    print(f"\n{terminal.Colors.BLUE}Running tests in WSL...{terminal.Colors.NC}", flush=True)
    script = ('dir=$(mktemp -d) && trap \'rm -rf "$dir"\' EXIT && cd "$dir" && tar -x && '
              'python3 -u -m unittest discover -p "test_*.py" -b')
    return subprocess.run(['wsl', '-e', 'bash', '-c', script],
                          input=_working_tree_tar(dev_config.SCRIPT_DIR), check=False).returncode


def register(subparsers):
    test_parser = subparsers.add_parser('test', help='Run unit tests and pylint')
    test_parser.add_argument('--serial', action='store_true',
                             help='Run unittest discovery in a single process')
    test_parser.add_argument('--wsl', action='store_true',
                             help='Also run the unit suite in WSL on a copy of this working tree (Windows)')


def cmd_test(args):
    """Run the full unit suite and lint the production Python modules."""
    from dev_cli.core import dev_config, terminal  # pylint: disable=import-outside-toplevel
    if not (dev_config.SCRIPT_DIR / 'tests').is_dir():
        terminal.emit_error("tests/ not found")
        return 1

    print(f"{terminal.Colors.BLUE}Running tests...{terminal.Colors.NC}", flush=True)
    if args.serial:
        result = subprocess.run(
            [sys.executable, '-u', '-m', 'unittest', 'discover', '-p', 'test_*.py', '-b'],
            cwd=str(dev_config.SCRIPT_DIR))
        test_status = result.returncode
    else:
        test_status = run(dev_config.SCRIPT_DIR)
    if args.wsl:
        wsl_status = _test_wsl()
        test_status = test_status or wsl_status

    print(f"\n{terminal.Colors.BLUE}Running pylint...{terminal.Colors.NC}", flush=True)
    lint = subprocess.run(
        [sys.executable, '-u', '-m', 'pylint', 'dev_cli',
         *sorted(path.name for path in dev_config.SCRIPT_DIR.glob('*.py') if not path.name.startswith('test_'))],
        cwd=str(dev_config.SCRIPT_DIR))
    names_status = _check_public_names(dev_config.SCRIPT_DIR)
    return test_status or lint.returncode or names_status


def _public_name_findings(root, names):
    """`path:line: name` for each roster name in tracked files, the branch name, or unpublished commit messages."""
    from dev_cli.core import public_names  # pylint: disable=import-outside-toplevel
    def git(*command):
        result = subprocess.run(['git', '-C', str(root), *command], capture_output=True, text=True,
                                encoding='utf-8', errors='replace', check=False)
        return result.stdout if result.returncode == 0 else None

    findings = []
    for relative in (git('ls-files', '-z') or '').split('\0'):
        try:
            lines = (root / relative).read_text(encoding='utf-8').splitlines() if relative else []
        except (OSError, UnicodeDecodeError):
            continue
        findings += [f'{relative}:{number}: {", ".join(found)}' for number, line in enumerate(lines, 1)
                     if (found := public_names.named_teammates(line, names))]
    for label, text in (('branch', git('rev-parse', '--abbrev-ref', 'HEAD')),
                        ('unpublished commit messages', git('log', '--format=%B', '@{upstream}..HEAD')
                         or git('log', '--format=%B', 'origin/main..HEAD'))):
        if found := public_names.named_teammates(text, names):
            findings.append(f'{label}: {", ".join(found)}')
    return findings


def _check_public_names(root):
    """Fail when dev_cli's public files, branch or unpublished messages name a teammate from the private roster."""
    from dev_cli.core import public_names, terminal  # pylint: disable=import-outside-toplevel
    names = public_names.teammate_names()
    if not names:
        return 0
    print(f"\n{terminal.Colors.BLUE}Checking public text for teammate names...{terminal.Colors.NC}", flush=True)
    findings = _public_name_findings(Path(root), names)
    for finding in findings:
        terminal.emit_error(f'Teammate name in public text: {finding}')
    return 1 if findings else 0


if __name__ == '__main__':
    if sys.argv[1] == '--list':
        sys.exit(_list_classes(sys.argv[3]))
    sys.exit(_worker(*sys.argv[2:5]))

"""Run discovered unittest classes in separate processes."""

from concurrent.futures import ThreadPoolExecutor, as_completed
import fnmatch
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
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


if __name__ == '__main__':
    if sys.argv[1] == '--list':
        sys.exit(_list_classes(sys.argv[3]))
    sys.exit(_worker(*sys.argv[2:5]))

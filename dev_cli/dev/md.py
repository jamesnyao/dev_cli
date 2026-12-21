"""`dev md`: offline Markdown lint."""

import glob
from pathlib import Path
import subprocess

from dev_cli.dev import cli  # pylint: disable=cyclic-import
# The helpers every family shares stay in cli, some with private names, until they move to dev_cli.core.
# pylint: disable=protected-access


def register(subparsers):
    md_parser = subparsers.add_parser('md', help='Lint Markdown offline with markdownlint')
    md_sub = md_parser.add_subparsers(dest='md_command', required=True)
    md_lint_p = md_sub.add_parser(
        'lint', help='Lint files, directories, or globs; exit 0 clean, 1 violations, 2 not linted')
    md_lint_p.add_argument('paths', nargs='+', help='Markdown files, directories, or globs')
    md_lint_p.add_argument('--config', help='markdownlint config (default: markdown.lintConfig in dev_config.json)')


def run(args):
    return cmd_md(args)


def cmd_md(args):
    """Lint Markdown offline. Exit 0 clean, 1 violations, 2 when nothing could be linted."""
    config_path = args.config or (cli.load_config().get('markdown') or {}).get('lintConfig')
    if config_path:
        config_path = cli.expand_config_path(config_path)
        if not Path(config_path).is_file():
            cli.emit_error(f"Markdown lint config not found: {config_path}")
            return 2
    paths = []
    for pattern in args.paths:
        # markdownlint prints usage and exits 0 for a missing path or an unmatched glob.
        matches = sorted(glob.glob(pattern, recursive=True)) if glob.has_magic(pattern) else (
            [pattern] if Path(pattern).exists() else [])
        if not matches:
            cli.emit_error(f"No Markdown files match: {pattern}")
            return 2
        paths.extend(matches)
    command = cli._markdownlint_command()
    if command is None:
        cli.emit_error("Markdown lint unavailable: no installed markdownlint and none cached for npm offline use. "
                       "Run dev init online to cache it; until then this is not a pass.")
        return 2
    config_args = ['--config', config_path] if config_path else []
    rc = subprocess.run([*command, *config_args, *paths]).returncode
    if rc not in (0, 1):
        cli.emit_error(f"markdownlint failed (exit {rc}); nothing was linted")
        return 2
    return rc

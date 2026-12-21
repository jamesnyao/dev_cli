"""
Dev CLI - Cross-platform development workflow tool. The checkout's dev.py runs it and registers it as `dev`.
"""

import argparse
import json
from pathlib import Path
import sys

from dev_cli.ai import cli as ai
from dev_cli.ai import _commands as team_commands
from dev_cli.ai import teammate
from dev_cli.core import dev_config
from dev_cli.core import terminal
from dev_cli.dev import ado
from dev_cli.dev import build
from dev_cli.dev import config as config_command
from dev_cli.dev import diff
from dev_cli.dev import init
from dev_cli.dev import md
from dev_cli.dev import pipeline
from dev_cli.dev import pr as pr_commands
from dev_cli.dev import python as python_cmd
from dev_cli.dev import repo as dev_repo
from dev_cli.dev import set as set_command
from dev_cli.dev import team as team_dispatch
from dev_cli.dev import test
from dev_cli.dev import work
from dev_cli.dev import wt
from dev_cli.dev.work import board as work_board, join as work_join

# Ensure stdout/stderr can print unicode (e.g. arrows, checkmarks) on Windows
# consoles where the default codec is cp1252.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, 'reconfigure'):
        try:
            _stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass

__version__ = '2.0.0'


CLAUDE_CONFIG_FILE = Path.home() / '.claude.json'


def trust_claude_workspace(base_path):
    """Mark the workspace root trusted in ~/.claude.json so Claude Code
    doesn't prompt for it (or any repo underneath it) on this machine."""
    if not CLAUDE_CONFIG_FILE.exists():
        return
    key = str(Path(base_path))
    try:
        with open(CLAUDE_CONFIG_FILE, 'r', encoding='utf-8') as f:
            claude_config = json.load(f)
    except (json.JSONDecodeError, OSError):
        return
    project = claude_config.setdefault('projects', {}).setdefault(key, {})
    if project.get('hasTrustDialogAccepted'):
        return
    project['hasTrustDialogAccepted'] = True
    with open(CLAUDE_CONFIG_FILE, 'w', encoding='utf-8') as f:
        json.dump(claude_config, f, indent=2)



def main():
    """Run one `dev` command; a missing workspace root is one line on stderr and exit 1, never a traceback."""
    try:
        return _dispatch()
    except dev_config.WorkspaceRootError as error:
        terminal.emit_error(str(error))
        return 1


def _dispatch():
    parser = argparse.ArgumentParser(
        prog='dev',
        description='Dev CLI - cross-platform development workflow tool.',
        epilog=(
            'Examples:\n'
            '  dev repo status               Show which tracked repositories exist here (read-only)\n'
            '  dev repo sync --tooling       Fast-forward only this tool; never commits or pushes\n'
            '  dev repo sync                 Update tracked repos; can commit and push the bootstrap repo\n'
            '  dev repo old --days 30        List stale user branches (add --delete to prune)\n'
            '  dev pr create -t "Title"      Open a draft PR from the current branch\n'
            '  dev pr list                   List your active PRs in an Azure DevOps project\n'
            '  dev pr show --id 12345        Print live PR state, refs, reviewers, work items\n'
            '  dev pr diff --id 12345        Show a PR diff by id\n'
            '  dev diff --review-file review.json  Open isolated VS Code diffs\n'
            '  dev pr comments --active      List only unresolved PR threads\n'
            '  dev pr policy --id 12345       Print pending or failed policy run links\n'
            '  dev pr tag --id 12345          List PR tags\n'
            '  dev build show 12345          Read build status and failed timeline records\n'
            '  dev build progress 12345      Show how much longer a running build needs, and its step\n'
            '  dev ado token                 Print a cached Azure DevOps access token\n'
            '  dev ado file REPO PATH        Read an Azure Repos file without a checkout\n'
            '\n'
            'Run `dev <command> -h` for command-specific help.'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument('--version', '-V', action='version', version=f'dev {__version__}')
    parser.add_argument('--no-color', action='store_true', help='Disable colored output')
    subparsers = parser.add_subparsers(dest='command', help='Available commands')

    diff.register(subparsers)

    repo_parser = dev_repo.register(subparsers)

    ado.register(subparsers)

    pr_commands.register(subparsers)

    pipeline.register(subparsers)
    build.register(subparsers)
    config_command.register(subparsers)
    set_command.register(subparsers)

    init.register(subparsers)

    team_parser = subparsers.add_parser('team', allow_abbrev=False, help='Run a team command for the active app')
    team_parser.add_argument('--app', choices=('codex', 'ghcopilot'), help='Override session detection')
    team_parser.add_argument('team_args', nargs=argparse.REMAINDER,
                             help='A team command, as `ai -h` lists them (teammate, stats, session-heartbeat, '
                                  'work-monitor, ...); the old `ai team` names work until 2026-12-25. Codex also '
                                  'has roster, queue, status and watchdog.')

    ai_parser = subparsers.add_parser('ai', help='Launch the configured AI with full permissions in interactive mode')
    ai_parser.add_argument('ai_args', nargs=argparse.REMAINDER,
                           help='AI CLI arguments (use -- before flags)')

    python_cmd.register(subparsers)

    md.register(subparsers)

    test.register(subparsers)

    wt.register(subparsers)

    work.register(subparsers)

    dev_repo.register_background(subparsers)

    args = parser.parse_args()

    if args.command == 'ado':
        ado.git_help(args)

    if getattr(args, 'no_color', False):
        terminal.Colors.configure(False)

    if args.command == 'team':
        try:
            if team_dispatch.use_codex(args.app, args.team_args):
                return team_dispatch.run(args.team_args)
        except (ValueError, OSError) as error:
            terminal.emit_error(str(error))
            return 1
        args.ai_args = team_commands.dev_team(args.team_args)

    if args.command in ('ai', 'team'):
        arguments = args.ai_args[1:] if args.ai_args[:1] == ['--'] else args.ai_args
        try:
            config = dev_config.load_config()
            workspace = dev_config.get_base_path(config)
        except (OSError, ValueError) as error:
            terminal.emit_error(f"AI configuration failed: {error}")
            return 1
        return ai.run_chat(config, arguments, workspace)

    try:
        trust_claude_workspace(dev_config.get_base_path())
    except (ValueError, KeyError):
        pass

    if args.command == 'init':
        return init.run(args)
    elif args.command == 'test':
        return test.cmd_test(args)
    elif args.command == 'work':
        return work.run(args, ai, teammate, work_board, work_join)
    elif args.command == 'wt':
        return wt.run(args)
    elif args.command == 'diff':
        return diff.run(args)
    elif args.command == 'python':
        return python_cmd.run(args)
    elif args.command == 'md':
        return md.run(args)
    elif args.command == 'config':
        return config_command.run(args)
    elif args.command == 'set':
        return set_command.run(args)
    elif args.command == 'ado':
        return ado.run(args)
    elif args.command == 'pr':
        return pr_commands.run(args)
    elif args.command == 'pipeline':
        return pipeline.run(args)
    elif args.command == 'build':
        return build.run(args)
    elif args.command in ('repo', '__bg_sync__'):
        return dev_repo.run(args, repo_parser)
    else:
        parser.print_help()

    return 0

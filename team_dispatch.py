"""Local team directory and explicit project checks."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import UUID


def use_codex(app, arguments):
    """Prefer an explicit app, then the active session, then the command's native app."""
    if app:
        return app == 'codex'
    codex = os.environ.get('CODEX_THREAD_ID')
    copilot = os.environ.get('COPILOT_AGENT_SESSION_ID')
    if codex and copilot:
        raise ValueError('Both sessions detected. Choose --app codex or --app ghcopilot.')
    if codex or copilot:
        return bool(codex)
    return bool(arguments) and (arguments[0] in ('roster', 'queue', 'status') or
                                (arguments[0] == 'check' and any(
                                    arg.split('=', 1)[0] == '--shift' for arg in arguments[1:])))


def run(arguments):
    """Run one Codex command without starting a new interactive session."""
    parser = argparse.ArgumentParser(prog='dev team --app codex', allow_abbrev=False)
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('roster', help='List names and roles from the private team file')
    queue = actions.add_parser('queue', help='Queue one message without resuming a session', allow_abbrev=False)
    queue.add_argument('role')
    queue.add_argument('--message', required=True)
    for action in ('check', 'status'):
        project = actions.add_parser(action, help=f'Run scripts/team.py {action} in the current directory')
        project.add_argument('--shift', required=True)
    return _dispatch(parser.parse_args(arguments))


def _members():
    path = Path(os.environ.get('DEV_TEAM_FILE', Path.home() / 'dev_env' / 'team.json')).expanduser()
    if not path.is_absolute():
        raise ValueError('DEV_TEAM_FILE must be an absolute path.')
    try:
        members = json.loads(path.read_text(encoding='utf-8-sig'))['members']
        if not isinstance(members, list):
            raise ValueError
        roles = {}
        threads = set()
        for member in members:
            role, name, thread = (member[key] for key in ('role', 'name', 'thread_id'))
            if not all(isinstance(value, str) and value.strip() == value and value.isprintable() and value
                       for value in (role, name, thread)):
                raise ValueError
            if role.casefold() in roles or str(UUID(thread)) != thread.lower():
                raise ValueError
            if thread.lower() in threads:
                raise ValueError
            threads.add(thread.lower())
            roles[role.casefold()] = member
        return roles
    except OSError as error:
        raise ValueError('Cannot read ~/dev_env/team.json or the configured DEV_TEAM_FILE.') from error
    except (ValueError, KeyError, TypeError) as error:
        raise ValueError('Invalid team file. Supply names, unique roles, and session UUIDs.') from error


def _dispatch(args):
    if args.action in ('check', 'status'):
        script = Path.cwd() / 'scripts' / 'team.py'
        if not script.is_file():
            raise ValueError('Run this command from a trusted project root containing scripts/team.py.')
        return subprocess.run([sys.executable, str(script), args.action, '--shift', args.shift]).returncode

    members = _members()
    if args.action == 'roster':
        for member in members.values():
            print(f"{member['role']}\t{member['name']}")
        return 0

    recipient = members.get(args.role.casefold())
    if not recipient:
        raise ValueError('Unknown team role. Run dev team roster to see available roles.')
    if not args.message.strip():
        raise ValueError('A message is required.')
    # Use only explicit PATH directories, avoiding implicit current-directory lookup on Windows.
    binary = 'codex.exe' if os.name == 'nt' else 'codex'
    for directory in os.get_exec_path():
        executable = Path(directory) / binary
        if executable.is_absolute() and executable.is_file() and os.access(executable, os.X_OK):
            return subprocess.run([str(executable), 'queue', '--thread', recipient['thread_id'],
                                   '--message', args.message], cwd=Path.home()).returncode
    raise ValueError('Codex CLI was not found on PATH.')

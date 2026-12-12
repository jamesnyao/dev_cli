"""Message GitHub Copilot app sessions by name through the app's own `github` command."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


def _github():
    """The app's command-line tool: `github` on PATH, else the Windows install location."""
    found = shutil.which('github')
    if found:
        return found
    installed = Path(os.environ.get('LOCALAPPDATA', '')) / 'Programs' / 'GitHub Copilot' / 'github.exe'
    if os.name == 'nt' and installed.is_file():
        return str(installed)
    raise ValueError('The GitHub Copilot app command `github` was not found; install or start the app.')


def _sessions(github):
    listing = subprocess.run([github, 'session', 'list', '--json'], capture_output=True, text=True,
                             encoding='utf-8', timeout=60, check=False)
    if listing.returncode:
        raise ValueError(f"github session list failed: {(listing.stderr or listing.stdout).strip()}")
    sessions = json.loads(listing.stdout)
    if not isinstance(sessions, list):
        raise ValueError('github session list returned unexpected JSON.')
    return [entry for entry in sessions if isinstance(entry, dict) and entry.get('id')]


def _label(entry):
    """Sessions carry a `name`; chats carry a `title`."""
    return entry.get('name') or entry.get('title') or ''


def resolve(github, target):
    """Return the ID of the session or chat whose ID, name, or title is `target` (case-insensitive).

    Without an exact match, a "Title - Name" label also matches its Name.
    """
    sessions = _sessions(github)
    if any(entry['id'] == target for entry in sessions):
        return target
    wanted = target.casefold()
    matches = [entry for entry in sessions if _label(entry).casefold() == wanted] or [
        entry for entry in sessions if _label(entry).rpartition(' - ')[2].casefold() == wanted]
    if len(matches) == 1:
        return matches[0]['id']
    names = ', '.join(sorted({_label(entry) for entry in (matches or sessions) if _label(entry)}))
    problem = 'Several app sessions are' if matches else 'No app session is'
    raise ValueError(f"{problem} named {target!r}. Use a session ID or one of: {names or 'none'}.")


def main(arguments, dev):
    """Run `ai app list|send|log`."""
    parser = argparse.ArgumentParser(prog='ai app', description='Message GitHub Copilot app sessions by name.')
    actions = parser.add_subparsers(dest='action', required=True)
    listing = actions.add_parser('list', help='List app sessions and chats with their names')
    listing.add_argument('--json', action='store_true', help="Print the app's JSON")
    send = actions.add_parser('send', help='Send a message to an app session or chat')
    send.add_argument('target', help='Session or chat name, title, or ID')
    send.add_argument('message', nargs='+', help='Message text')
    send.add_argument('--mode', choices=['plan', 'interactive', 'autopilot'], help='Switch mode before sending')
    log = actions.add_parser('log', help="Print an app session's recent messages")
    log.add_argument('target', help='Session or chat name, title, or ID')
    log.add_argument('--last', type=int, help='How many messages to print (the app allows up to 100)')
    args = parser.parse_args(arguments)
    github = _github()
    if args.action == 'list':
        sessions = _sessions(github)
        if args.json:
            print(json.dumps(sessions, indent=2))
        for entry in [] if args.json else sessions:
            print(f"{entry['id']}  {entry.get('type', '')}  {_label(entry)}")
        return 0
    session = resolve(github, args.target)
    if args.action == 'send':
        command = [github, 'session', 'send', *(['--mode', args.mode] if args.mode else []),
                   session, ' '.join(args.message)]
    else:
        command = [github, 'session', 'log', *(['--last', str(args.last)] if args.last else []), session]
    # github.exe is a GUI-subsystem binary: it gets no std handles unless they are redirected, so relay its output.
    result = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', errors='replace', check=False)
    print(result.stdout, end='')
    print(result.stderr, end='', file=sys.stderr)
    status = result.returncode
    if args.action == 'send' and status == 0:
        dev.emit_ok(f'Sent to {args.target} ({session}).')
    return status

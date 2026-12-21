"""Message GitHub Copilot app sessions by name through the app's own `github` command."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile

from dev_cli.ai import _commands as team_commands


def github_command():
    """The app's command-line tool: `github` on PATH, else the Windows install location."""
    found = shutil.which('github')
    if found:
        return found
    installed = Path(os.environ.get('LOCALAPPDATA', '')) / 'Programs' / 'GitHub Copilot' / 'github.exe'
    if os.name == 'nt' and installed.is_file():
        return str(installed)
    raise ValueError('The GitHub Copilot app command `github` was not found; install or start the app.')


def list_sessions(github):
    listing = subprocess.run([github, 'session', 'list', '--json'], capture_output=True, text=True,
                             encoding='utf-8', timeout=60, check=False)
    if listing.returncode:
        raise ValueError(f"github session list failed: {(listing.stderr or listing.stdout).strip()}")
    sessions = json.loads(listing.stdout)
    if not isinstance(sessions, list):
        raise ValueError('github session list returned unexpected JSON.')
    return [entry for entry in sessions if isinstance(entry, dict) and entry.get('id')]


def label(entry):
    """Sessions carry a `name`; chats carry a `title`."""
    return entry.get('name') or entry.get('title') or ''


def session_status(github, session):
    """The app's `session status --json` for one session: activity, awaiting input, and interruption."""
    result = subprocess.run([github, 'session', 'status', session, '--json'], capture_output=True, text=True,
                            encoding='utf-8', timeout=60, check=False)
    if result.returncode:
        raise ValueError(f"github session status {session} failed: {(result.stderr or result.stdout).strip()}")
    return json.loads(result.stdout)


def _schedule(row):
    """A session automation as short text, such as `every 5m`, `daily 09:00`, or `cron 0 9 * * 1`."""
    interval, hour, minute = row['interval'], row['schedule_hour'], row['schedule_minute'] or 0
    text = {'minutes': f"every {row['every_minutes']}m", 'daily': f'daily {hour:02}:{minute:02}',
            'weekly': f"weekly {'sun mon tue wed thu fri sat'.split()[row['schedule_day'] % 7]} {hour:02}:{minute:02}",
            'cron': f"cron {row['cron_expression']}"}.get(interval, interval)
    return text + (' paused' if row['paused_at'] else '')


@contextmanager
def _snapshot(database):
    """A read-only connection to a copy of the app's database and its WAL; the app owns the original. The -shm
    index isn't copied: SQLite rebuilds it from the WAL, and the app locks its bytes while it writes, so reading it
    then fails with Errno 13 on Windows. A copy that still fails raises ValueError, like a torn one."""
    with tempfile.TemporaryDirectory() as folder:
        for suffix in ('', '-wal'):
            source = database.with_name(database.name + suffix)
            try:
                if source.is_file():
                    shutil.copyfile(source, Path(folder) / f'data.db{suffix}')
            except OSError as error:
                raise ValueError(f'Could not copy {source.name} to read app settings: {error}') from error
        connection = sqlite3.connect(Path(folder) / 'data.db')
        try:
            connection.row_factory = sqlite3.Row
            yield connection
        except sqlite3.Error as error:
            # The app's schema is private, and a copy taken mid-write can be torn; the next run reads it again.
            raise ValueError(f"Could not read app settings from {database}: {error}") from error
        finally:
            connection.close()


def routes_naming(session, database=None):
    """Every stored prompt that names `session`: session automations, as `automation of <session ID>`, and enabled
    workflows, as `workflow <name>`."""
    database = Path(database or Path.home() / '.copilot' / 'data.db')
    if not database.is_file():
        return []
    pattern = f'%{session}%'
    with _snapshot(database) as connection:
        found = [f"automation of {row['session_id']}" for row in connection.execute(
            'SELECT session_id FROM session_automations WHERE prompt LIKE ?', [pattern])]
        found += [f"workflow {row['name']}" for row in connection.execute(
            'SELECT name FROM workflows WHERE enabled AND prompt LIKE ?', [pattern])]
    return found


def settings(sessions, database=None):
    """Read the app's per-session settings the `github` command does not print, from a copy of its database.

    Returns {session ID: {agent, model, reasoning_effort, context_tier, auto_approve, remote_control_enabled,
    execution_location, schedules}}.
    The app owns data.db, so it is copied (with its WAL files) and only the copy is opened.
    """
    database = Path(database or Path.home() / '.copilot' / 'data.db')
    if not database.is_file() or not sessions:
        return {}
    with _snapshot(database) as connection:
        marks = ','.join('?' * len(sessions))
        found = {row['id']: {**dict(row), 'schedules': []} for row in connection.execute(
            'SELECT id, agent, model, reasoning_effort, context_tier, mode, auto_approve, remote_control_enabled, '
            'interruption_reason, execution_location '
            f'FROM sessions WHERE id IN ({marks})', list(sessions))}
        for row in connection.execute(f'SELECT * FROM session_automations WHERE session_id IN ({marks}) '
                                      'ORDER BY session_id, updated_at', list(sessions)):
            found[row['session_id']]['schedules'].append(_schedule(row))
    for entry in found.values():
        del entry['id']
    return found


def send_message(github, session, text, mode=None):
    """Send a message to an app session; output is captured because github.exe gets no handles otherwise."""
    return subprocess.run([github, 'session', 'send', *(['--mode', mode] if mode else []), session, text],
                          capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=60, check=False)


def set_mode(github, session, mode):
    """Set a session's mode (interactive, plan, or autopilot)."""
    return subprocess.run([github, 'session', 'set', '--mode', mode, session], capture_output=True, text=True,
                          encoding='utf-8', errors='replace', timeout=60, check=False)


def resume(github, session):
    """Start a session that isn't running, without sending it anything."""
    return subprocess.run([github, 'session', 'resume', session], capture_output=True, text=True, encoding='utf-8',
                          errors='replace', timeout=60, check=False)


def archive(github, session):
    return subprocess.run([github, 'session', 'archive', session], capture_output=True, text=True,
                          encoding='utf-8', timeout=60, check=False)


def resolve(github, target, members=None):
    """Return the ID of the session or chat whose ID is `target`, else the one it names (case-insensitive).

    `members` maps a team member's ID or first name to her agent ID, and her session is the one running her agent,
    never one found by its name: session names are labels the user chooses. Other names match a session's name or a
    chat's title, and without an exact match, a "Title - Name" label's Name.
    """
    sessions = list_sessions(github)
    if any(entry['id'] == target for entry in sessions):
        return target
    wanted = target.casefold()
    if wanted in (members or {}):
        stored = settings([entry['id'] for entry in sessions])
        mine = sorted(entry['id'] for entry in sessions if stored.get(entry['id'], {}).get('agent') == members[wanted])
        if len(mine) == 1:
            return mine[0]
        problem = f"Several app sessions run agent {members[wanted]!r}: {', '.join(mine)}" if mine else (
            f'No app session runs agent {members[wanted]!r}')
        raise ValueError(f'{problem}. Use a session ID.')
    matches = [entry for entry in sessions if label(entry).casefold() == wanted] or [
        entry for entry in sessions if label(entry).rpartition(' - ')[2].casefold() == wanted]
    if len(matches) == 1:
        return matches[0]['id']
    names = ', '.join(sorted({label(entry) for entry in (matches or sessions) if label(entry)}))
    problem = 'Several app sessions are' if matches else 'No app session is'
    raise ValueError(f"{problem} named {target!r}. Use a session ID or one of: {names or 'none'}.")


def main(arguments, dev, members=None):
    """Run `ai app list|send|log`; `members` maps a team member's ID or first name to her agent ID."""
    parser = argparse.ArgumentParser(prog='ai app', description='Message GitHub Copilot app sessions by name.')
    actions = parser.add_subparsers(dest='action', required=True)
    listing = actions.add_parser('list', help='List app sessions and chats with their names')
    listing.add_argument('--json', action='store_true', help="Print the app's JSON")
    send = actions.add_parser('send', help='Send a message to an app session or chat')
    send.add_argument('target', help='Session or chat ID, team member, or name')
    send.add_argument('message', nargs='+', help='Message text')
    send.add_argument('--mode', choices=['plan', 'interactive', 'autopilot'], help='Switch mode before sending')
    log = actions.add_parser('log', help="Print an app session's recent messages")
    log.add_argument('target', help='Session or chat ID, team member, or name')
    log.add_argument('--last', type=int, help='How many messages to print (the app allows up to 100)')
    args = parser.parse_args(arguments)
    session = os.environ.get(team_commands.SESSION_ENV)
    if args.action == 'send' and session:
        # The app's command line carries no sender, so a message sent here reads as the user's own.
        raise ValueError(f"ai app send's message reads as the user's own, so an agent session ({session}) can't send "
                         'one; message a teammate with send_session_message, which carries your session')
    github = github_command()
    if args.action == 'list':
        sessions = list_sessions(github)
        if args.json:
            print(json.dumps(sessions, indent=2))
        for entry in [] if args.json else sessions:
            print(f"{entry['id']}  {entry.get('type', '')}  {label(entry)}")
        return 0
    session = resolve(github, args.target, members)
    if args.action == 'send':
        result = send_message(github, session, ' '.join(args.message), args.mode)
    else:
        command = [github, 'session', 'log', *(['--last', str(args.last)] if args.last else []), session]
        # github.exe is a GUI-subsystem binary: it gets no std handles unless they are redirected, so relay its output.
        result = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', errors='replace',
                                check=False)
    print(result.stdout, end='')
    print(result.stderr, end='', file=sys.stderr)
    status = result.returncode
    if args.action == 'send' and status == 0:
        dev.emit_ok(f'Sent to {args.target} ({session}).')
    return status

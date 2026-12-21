"""Local team directory and explicit project checks."""

import argparse
import base64
import hashlib
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
import sys
from uuid import UUID

from dev_cli.ai import stats
from dev_cli.ai import teammate as team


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


def _project(arguments):
    script = Path.cwd() / 'scripts' / 'team.py'
    if not script.is_file():
        raise ValueError('Run this command from a trusted project root containing scripts/team.py.')
    return subprocess.run([sys.executable, str(script), *arguments]).returncode


def run(arguments):
    """Handle session commands here. Leave project policies and their arguments to the project."""
    if arguments == ['watchdog', 'status']:
        arguments = ['check']
    elif arguments and (arguments[0] in ('ack', 'status', 'watchdog') or
                        (arguments[0] == 'check' and len(arguments) > 1 and arguments[1] not in ('-h', '--help'))):
        return _project(arguments)
    parser = argparse.ArgumentParser(prog='dev team --app codex', allow_abbrev=False)
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('roster', help='List names and roles from the private team file')
    enqueue = actions.add_parser('queue', help='Queue one message without resuming a session', allow_abbrev=False)
    enqueue.add_argument('role')
    source = enqueue.add_mutually_exclusive_group(required=True)
    source.add_argument('--message')
    source.add_argument('--msg-path', type=Path, help='Read one UTF-8 message from this file')
    specs = actions.add_parser('specs', help='Describe existing role bindings without exposing session IDs')
    specs.add_argument('--json', action='store_true')
    actions.add_parser('check', help='Inspect sessions. Additional project options go to scripts/team.py.')
    for name in ('ack', 'status', 'watchdog'):
        actions.add_parser(name, help='Project command. Run from a trusted project root.')
    actions.add_parser('stats').add_argument('--since', default='1d')
    present = actions.add_parser('presence', help='Inspect thread state, not human presence')
    present.add_argument('member')
    present.add_argument('--via', action='append', default=[])
    greet = actions.add_parser('greet', allow_abbrev=False)
    greet.add_argument('--dry-run', action='store_true')
    greet.add_argument('--msg-path', type=Path, help='Use this UTF-8 message and preserve roster exclusions')
    return _dispatch(parser.parse_args(arguments))


def _roster_path():
    path = Path(os.environ.get('DEV_TEAM_FILE', Path.home() / 'dev_env' / 'team.json')).expanduser()
    if not path.is_absolute():
        raise ValueError('DEV_TEAM_FILE must be an absolute path.')
    return path


def _members(path):
    try:
        config = json.loads(path.read_text(encoding='utf-8-sig'))
        members = config['members']
        if not isinstance(members, list) or not members:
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
        return roles, config.get("teamGreeting")
    except OSError as error:
        raise ValueError('Cannot read ~/dev_env/team.json or the configured DEV_TEAM_FILE.') from error
    except (ValueError, KeyError, TypeError) as error:
        raise ValueError('Invalid team file. Supply names, unique roles, and session UUIDs.') from error


def _command():
    # Use only explicit PATH directories, avoiding implicit current-directory lookup on Windows.
    binary = 'codex.exe' if os.name == 'nt' else 'codex'
    for directory in os.get_exec_path():
        executable = Path(directory) / binary
        if executable.is_absolute() and executable.is_file() and os.access(executable, os.X_OK):
            return [str(executable)]
    raise ValueError('Codex CLI was not found on PATH.')


def _read_message(path):
    path = path.expanduser()
    if not path.is_file():
        raise ValueError('Expected an existing message file.')
    with path.open('rb') as source:
        data = source.read(65537)
    if len(data) > 65536:
        raise ValueError('Message files are limited to 64 KiB.')
    try:
        message = data.decode('utf-8-sig')
    except UnicodeDecodeError:
        raise ValueError('Message files must be UTF-8.') from None
    if not message.strip() or '\0' in message:
        raise ValueError('Expected nonempty text without NUL characters.')
    return message


def _queue(member, message):
    if not message.strip():
        raise ValueError('A message is required.')
    try:
        return subprocess.run([*_command(), 'queue', '--thread', member['thread_id'], '--message', message],
                              cwd=Path.home(), timeout=30).returncode
    except subprocess.TimeoutExpired:
        raise ValueError('Queue result unknown. Reconcile before retrying.') from None


def _upgrade(proc):
    """The local CLI proxy transports WebSocket bytes, not line-delimited JSON."""
    key = base64.b64encode(os.urandom(16))
    proc.stdin.write(b'GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                     b'Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: ' + key + b'\r\n\r\n')
    proc.stdin.flush()
    if proc.stdout.readline(1024).split()[:2] != [b'HTTP/1.1', b'101']:
        raise ValueError('Codex socket upgrade refused.')
    headers = {}
    for _ in range(64):
        line = proc.stdout.readline(4096)
        if line == b'\r\n':
            break
        name, value = line.split(b':', 1)
        headers[name.lower()] = value.strip()
    else:
        raise ValueError('Excessive socket headers.')
    challenge = hashlib.sha1(key + b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11', usedforsecurity=False)
    if (headers.get(b'upgrade', b'').lower() != b'websocket'
            or headers.get(b'sec-websocket-accept') != base64.b64encode(challenge.digest())):
        raise ValueError('Invalid proxy handshake.')


def _frame(payload, opcode=1):
    size = len(payload)
    if size > 65535:
        raise ValueError('Oversize proxy request.')
    length = bytes([128 + size]) if size < 126 else b'\xfe' + size.to_bytes(2, 'big')
    mask = os.urandom(4)
    return bytes([128 + opcode]) + length + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))


def _messages(stream, write):
    def read(size):
        data = stream.read(size)
        if len(data) != size:
            raise ValueError('Truncated proxy frame.')
        return data

    parts = None
    while True:
        first, size = read(2)
        final, opcode = first & 128, first & 15
        if first & 112 or size & 128 or (opcode >= 8 and (not final or size > 125)):
            raise ValueError('Invalid proxy frame.')
        if size >= 126:
            size = int.from_bytes(read(2 if size == 126 else 8), 'big')
        if size + len(parts or b'') > 8 * 1024 * 1024:
            raise ValueError('Oversize proxy response.')
        data = read(size)
        if opcode == 8:
            return
        if opcode == 9:
            write(_frame(data, 10))
            continue
        if opcode == 10:
            continue
        if opcode == 1 and parts is None:
            parts = bytearray()
        elif opcode != 0 or parts is None:
            raise ValueError('Unexpected proxy frame.')
        parts.extend(data)
        if final:
            yield json.loads(parts)
            parts = None


@contextmanager
def _proxy():
    """Read through the running app. Never start a standalone server or resume a thread."""
    with subprocess.Popen([*_command(), 'app-server', 'proxy'], cwd=Path.home(),
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        replies = queue.Queue()
        sequence = 0

        lock = threading.Lock()

        def write(data):
            with lock:
                proc.stdin.write(data)
                proc.stdin.flush()

        def receive():
            try:
                _upgrade(proc)
                replies.put('connected')
                for row in _messages(proc.stdout, write):
                    if isinstance(row, dict) and 'id' in row and 'method' not in row:
                        replies.put(row)
            except (OSError, ValueError):
                pass
            finally:
                replies.put(None)

        def send(row):
            write(_frame(json.dumps(row).encode()))

        def request(method, params):
            nonlocal sequence
            sequence += 1
            send({'id': sequence, 'method': method, 'params': params})
            deadline = time.monotonic() + 10
            while True:
                try:
                    row = replies.get(timeout=max(0, deadline - time.monotonic()))
                except queue.Empty:
                    raise ValueError('Codex proxy timed out.') from None
                if row is None:
                    raise ValueError('Codex proxy unavailable. Check the running app.')
                if row['id'] == sequence:
                    if 'error' in row or not isinstance(row.get('result'), dict):
                        raise ValueError(f'Codex rejected {method}.')
                    return row['result']

        reader = threading.Thread(target=receive, daemon=True)
        reader.start()
        try:
            try:
                if replies.get(timeout=5) != 'connected':
                    raise ValueError('Codex proxy unavailable. Check the running daemon.')
            except queue.Empty:
                raise ValueError('Codex proxy handshake timed out.') from None
            request('initialize', {'clientInfo': {'name': 'dev_team', 'version': '1.0'}})
            send({'method': 'initialized', 'params': {}})
            yield request
        finally:
            proc.kill()
            reader.join(timeout=2)


def _state(request, member):
    key = member['thread_id']
    thread = request('thread/read', {'threadId': key, 'includeTurns': False}).get('thread')
    if not isinstance(thread, dict) or thread.get('id') != key or not isinstance(thread.get('status'), dict):
        return 'unknown'
    state = thread['status'].get('type')
    return state if state in ('idle', 'active', 'notLoaded', 'systemError') else 'unknown'


def _timestamp(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _stats(request, member, start, now):
    spans = []
    params = {'threadId': member['thread_id'], 'itemsView': 'notLoaded', 'limit': 100, 'sortDirection': 'desc'}
    seen = set()
    for _ in range(100):
        page = request('thread/turns/list', params)
        rows = page.get('data')
        if not isinstance(rows, list):
            return 'unknown'
        for row in rows:
            if not isinstance(row, dict) or not _timestamp(row.get('startedAt')):
                return 'unknown'
            first = row['startedAt']
            last = row.get('completedAt')
            if last is None and row.get('status') == 'inProgress':
                last = int(now.timestamp())
            if not _timestamp(last) or last < first or first > now.timestamp():
                return 'unknown'
            spans.append((first, last))
        cursor = page.get('nextCursor')
        if cursor is None or (rows and rows[-1]['startedAt'] < start.timestamp()):
            break
        if not isinstance(cursor, str) or cursor in seen:
            return 'unknown'
        seen.add(cursor)
        params['cursor'] = cursor
    else:
        return 'unknown'
    intervals = stats._merged(spans, start.timestamp(), now.timestamp())  # pylint: disable=protected-access
    busy = round(sum(b - a for a, b in intervals))
    return f'busy {busy}s  idle {round((now - start).total_seconds()) - busy}s'


def _member(members, name):
    if name.casefold() not in members:
        raise ValueError('Unknown team role. Run dev team roster to see available roles.')
    return members[name.casefold()]


def _inspect(args, members, greeting):
    now = datetime.now(timezone.utc)
    start = None
    if args.action == 'stats':
        try:
            start = stats._since(args.since, now)  # pylint: disable=protected-access
        except OverflowError:
            raise ValueError('Invalid stats window.') from None
    if args.action == 'presence':
        members = {name.casefold(): _member(members, name) for name in [args.member, *args.via]}
    if args.action == 'greet':
        if args.msg_path is not None:
            if greeting is not None and not isinstance(greeting, dict):
                raise ValueError('Invalid teamGreeting configuration.')
            greeting = {**(greeting or {}), 'message': _read_message(args.msg_path)}
        team._check_greeting(members, greeting)  # pylint: disable=protected-access
        members = {k: v for k, v in members.items() if k not in greeting.get('except', [])
                   and v['thread_id'] != os.getenv('CODEX_THREAD_ID')}
    failed = False
    with _proxy() as request:
        for role, member in members.items():
            try:
                state = _stats(request, member, start, now) if start else _state(request, member)
            except (ValueError, OSError):
                state = 'unknown'
            failed |= state in ('unknown', 'notLoaded', 'systemError')
            if args.action == 'greet' and state == 'idle':
                if args.dry_run:
                    state = 'would queue'
                elif _queue(member, greeting['message']):
                    print(f'{role}  queue unconfirmed, reconcile before retrying')
                    return 1
                else:
                    state = 'queued'
            print(f'{role}  {state}')
    return int(failed)


def _dispatch(args):
    members, greeting = _members(_roster_path())
    if args.action in ('roster', 'specs'):
        specs = [{'role': row['role'], 'name': row['name']} for row in members.values()]
        if getattr(args, 'json', False):
            print(json.dumps(specs))
        else:
            for row in specs:
                print(f"{row['role']}\t{row['name']}")
        return 0
    if args.action == 'queue':
        member = _member(members, args.role)
        return _queue(member, _read_message(args.msg_path) if args.msg_path is not None else args.message)
    return _inspect(args, members, greeting)

"""Read-only views of the VS Code agent host: its sessions (through `code agent ps`) and each session's stored
settings, such as its tool approval. Nothing here writes to the host."""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile

# `code agent ps` status bits.
IDLE, IN_PROGRESS, INPUT_NEEDED, READ, ARCHIVED = 1, 8, 16, 32, 64


def code_command():
    return shutil.which('code.cmd') or shutil.which('code') or 'code'


def sessions(code=None):
    """{session ID: {'title', 'status'}} for every session on the running local agent host, archived included."""
    result = subprocess.run([code or code_command(), 'agent', 'ps', '--json', '--all'], capture_output=True,
                            text=True, encoding='utf-8', errors='replace', timeout=120, check=False)
    text = result.stdout or ''
    if result.returncode or '{' not in text:
        raise ValueError(f"code agent ps failed: {(result.stderr or text).strip() or result.returncode}")
    found, _ = json.JSONDecoder().raw_decode(text[text.index('{'):])
    return {item['resource'].rsplit('/', 1)[-1]: {'title': item.get('title'), 'status': item.get('status', 0)}
            for item in found.get('sessions', []) if str(item.get('resource', '')).startswith('ahp-session:/')}


def state(status):
    """One word for a session's status bits."""
    if status & ARCHIVED:
        return 'archived'
    if status & INPUT_NEEDED:
        return 'input-needed'
    if status & IN_PROGRESS:
        return 'busy'
    return 'idle' if status & IDLE else 'unknown'





def metadata(session, data=None):
    """The session's stored metadata, read from a copy of its database (with its WAL files); the host owns the
    original. Raises ValueError when it cannot be read."""
    folder = Path(data or Path(os.environ.get('APPDATA', Path.home())) / 'Code' / 'agentSessionData') / session
    copy = Path(tempfile.mkdtemp())
    try:
        for name in ('session.db', 'session.db-wal', 'session.db-shm'):
            if (folder / name).is_file():
                shutil.copyfile(folder / name, copy / name)
        if not (copy / 'session.db').is_file():
            raise ValueError(f'no session database for {session}')
        connection = sqlite3.connect(copy / 'session.db')
        try:
            return dict(connection.execute('SELECT key, value FROM session_metadata').fetchall())
        except sqlite3.Error as error:
            raise ValueError(f'could not read {session} metadata: {error}') from error
        finally:
            connection.close()
    finally:
        shutil.rmtree(copy, ignore_errors=True)


def _json(text):
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def mode(meta):
    """The session's mode, such as interactive or autopilot."""
    return (_json(meta.get('configValues')) or {}).get('mode')


def approval(meta):
    """The session's tool approval: its chat's setting when set, else the session's."""
    chat = ((_json(meta.get('agentHost.chatConfigValues')) or {}).get('values') or {}).get('autoApprove')
    return chat or (_json(meta.get('configValues')) or {}).get('autoApprove')

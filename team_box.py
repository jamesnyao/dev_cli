"""`ai team box`: James's approval box, the first line of a review doc that he ticks in the editor canvas.

`dev pr push-review` starts its doc with `- [ ] James approves: <action>`. `arm` copies the doc into the calling
session's files, where the editor canvas opens it, records the copy's SHA-256 and the size of every local session
log, and starts a watcher that messages the arming session within seconds of a save. A box counts as James's approval
only when all of these hold:

- its line reads `[x]`;
- the copy with that line set back to `[ ]` still has the recorded SHA-256;
- no session log written since arming shows a tool call that wrote the copy: an `edit` or `create` of its path, a
  canvas action on a canvas opened over it, or any other call naming its file, except reads and messages, that was
  running when the copy was written (its last write, and each write the watcher saw). A call that only mentions the
  file, before or after the writes, is not a touch.

A shell write that never names the file can't be seen, so the box catches accidental writes, not deliberate ones. A log
that is gone, shrank, or can't be read makes the result unknown, never an approval. `verify` binds one approval to
one push, once, and re-checks the doc and the logs first.
"""

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

RECORD = Path.home() / '.dev_temp' / 'dev_cli' / 'approval-boxes.json'
SESSIONS = Path.home() / '.copilot' / 'session-state'
BOX = re.compile(r'- \[([ xX])\] James approves: (.+)')
PIN = re.compile(r'^Pin: `([0-9a-f]{40}\.\.(?:[0-9a-f]{40}:)?[0-9a-f]{40})`$', re.MULTILINE)
# Tools that only read or message, never a touch.
READS = frozenset({'view', 'open_canvas', 'grep', 'rg', 'glob', 'send_session_message', 'write_agent', 'ask_user'})
# Tools whose `path` names the one file they write.
WRITERS = frozenset({'edit', 'create'})
SLACK = timedelta(seconds=2)  # between a log's timestamps and the file system's write time
FINAL = ('changed', 'touched', 'used', 'superseded')
WATCH_FOR = timedelta(hours=24)
NOTE = 'Watchdog: '  # the watchdog's prefix, so the lead's presence check never reads the message as James's


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _read(path=None):
    try:
        data = json.loads(Path(path or RECORD).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f'{path or RECORD} is not a JSON object')
    return data


def _write(boxes, path=None):
    path = Path(path or RECORD)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False) as stream:
        json.dump(boxes, stream, indent=1, sort_keys=True)
    os.replace(stream.name, path)


def _logs(sessions):
    return {str(log): log for log in Path(sessions).glob('*/events.jsonl')}


def arm(source, folder, path=None, sessions=SESSIONS, now=None):
    """Copy `source` into `folder` and start watching its box; returns (box ID, copy path)."""
    data = Path(source).read_bytes()
    first = data.partition(b'\n')[0].decode('utf-8', 'replace').rstrip('\r')
    match = BOX.fullmatch(first)
    if not match or match[1] != ' ':
        raise ValueError(f'{source} does not start with an unticked "- [ ] James approves: <action>" line')
    copy = Path(folder) / Path(source).name
    boxes = _read(path)
    for box in boxes.values():
        if box['doc'] == str(copy) and box['state'] not in FINAL:
            box.update(state='superseded', logs={})
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_bytes(data)
    pin = PIN.search(data.decode('utf-8', 'replace'))
    number = str(max(map(int, boxes), default=0) + 1)
    boxes[number] = {'doc': str(copy), 'action': match[2], 'pin': pin[1] if pin else None, 'sha256': _sha(data),
                     'armed': (now or datetime.now(timezone.utc)).isoformat(timespec='seconds'), 'state': 'open',
                     'logs': {key: log.stat().st_size for key, log in _logs(sessions).items()}}
    _write(boxes, path)
    return number, copy


def _when(stamp):
    return datetime.fromisoformat(stamp.replace('Z', '+00:00'))


def _written(doc):
    """The copy's last write time, in UTC."""
    return datetime.fromtimestamp(Path(doc).stat().st_mtime, timezone.utc)


def _same(path, doc):
    path = str(path or '').removeprefix('\\\\?\\')
    return bool(path) and os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(doc))


def _touch(doc, offsets, sessions, writes):
    """(touch, unknown, logs read): the first tool call since arming that wrote the file `doc` at one of the times
    `writes`, or why the logs can't show there was none."""
    needle, logs = Path(doc).name.casefold(), _logs(sessions)
    gone = [key for key in offsets if key not in logs]
    if gone:
        return None, f'{len(gone)} session log(s) present at arming are gone', 0

    def during(start, end=None):
        return any(start - SLACK <= write and (end is None or write <= end + SLACK) for write in writes)

    for key, log in logs.items():
        canvases, running = set(), {}
        try:
            with open(log, 'rb') as stream:
                start = offsets.get(key, 0)
                if stream.seek(0, os.SEEK_END) < start:
                    return None, f'session log {log.parent.name} shrank', 0
                stream.seek(start)
                for raw in stream:
                    if b'"tool.execution_start"' not in raw and b'"tool.execution_complete"' not in raw:
                        continue
                    if not raw.endswith(b'\n'):
                        break
                    event = json.loads(raw)
                    data = event.get('data') or {}
                    if event.get('type') == 'tool.execution_complete':
                        call = running.pop(data.get('toolCallId'), None)
                        if call and during(call[1], _when(event['timestamp'])):
                            return call[0], None, 0
                        continue
                    if event.get('type') != 'tool.execution_start':
                        continue
                    tool = data.get('toolName')
                    arguments = data.get('arguments') or {}
                    named = needle in json.dumps(arguments).casefold()
                    found = f"{tool} in session {log.parent.name[:8]} at {event.get('timestamp', '?')}"
                    if tool == 'open_canvas' and named:
                        canvases.add(arguments.get('instanceId'))
                    elif (tool == 'invoke_canvas_action' and arguments.get('instanceId') in canvases
                          or tool in WRITERS and _same(arguments.get('path'), doc)):
                        return found, None, 0
                    elif named and tool not in READS | WRITERS:
                        running[data.get('toolCallId')] = (found, _when(event['timestamp']))
        except (OSError, ValueError, KeyError, AttributeError, TypeError) as error:
            return None, f'session log {log.parent.name} unreadable: {error}', 0
        # A call with no completion is still running, or was cut; either way it may have written since it started.
        for found, began in running.values():
            if during(began):
                return found, None, 0
    return None, None, len(logs)


def status(box, sessions=SESSIONS):
    """(state, detail): open, approved, changed, touched, or unknown, from the doc and the session logs."""
    doc = Path(box['doc'])
    try:
        data = doc.read_bytes()
    except OSError as error:
        return 'unknown', f'cannot read {doc}: {error}'
    first = data.partition(b'\n')[0].decode('utf-8', 'replace').rstrip('\r')
    match = BOX.fullmatch(first)
    if not match:
        return 'changed', 'its first line is no longer the box'
    if match[1] == ' ':
        return 'open', None
    restored = re.sub(rb'^- \[[xX]\]', b'- [ ]', data, count=1)
    if _sha(restored) != box['sha256']:
        return 'changed', 'ticked, but the doc changed besides the box'
    last = _written(doc)
    writes = {last, *(_when(stamp) for stamp in box.get('writes', []))}
    touch, unknown, read = _touch(doc, box['logs'], sessions, writes)
    if unknown:
        return 'unknown', unknown
    if touch:
        return 'touched', f'touched by {touch}'
    return 'approved', f'ticked {last.astimezone():%H:%M}; {read} session logs read, no tool wrote it'


def check(path=None, sessions=SESSIONS, record=True, only=None):
    """Lines for boxes whose state changed (all live boxes when not recording), recording the changes; `only` limits
    it to that box number."""
    boxes, lines = _read(path), []
    for number, box in boxes.items():
        if only is not None and number != only:
            continue
        if box['state'] in FINAL or box['state'] == 'approved' and record:
            continue
        state, detail = status(box, sessions)
        if record and (state, detail) == (box['state'], box.get('detail')):
            continue
        if state != 'open' or not record:
            verdict = {'approved': 'APPROVED by James', 'unknown': 'unknown'}.get(state, f'{state}, not an approval')
            lines.append(f"box {number} {verdict}: {box['action']}" + (f' ({detail})' if detail else ''))
        if record:
            box.update(state=state, detail=detail, **({'logs': {}} if state in FINAL else {}))
    if record and lines:
        _write(boxes, path)
    return lines


def verify(number, pin, path=None, sessions=SESSIONS, now=None):
    """Spend box `number` on one push: it must still read as approved and name `pin`. Raises ValueError otherwise."""
    boxes = _read(path)
    box = boxes.get(str(number))
    if not box:
        raise ValueError(f'no box {number}')
    if box['state'] != 'approved':
        raise ValueError(f"box {number} is {box['state']}, not approved")
    if box.get('pin') and pin != box['pin']:
        raise ValueError(f"box {number} approves pin {box['pin']}, not {pin}")
    state, detail = status(box, sessions)
    if state != 'approved':
        raise ValueError(f'box {number} no longer reads as approved: {state}, {detail}')
    box.update(state='used', used=(now or datetime.now(timezone.utc)).isoformat(timespec='seconds'), logs={})
    _write(boxes, path)
    return box


def tick_lines():
    try:
        return check()
    except (OSError, ValueError) as error:
        return [f'box: unknown: {error}']


def watch(number, notify, path=None, sessions=SESSIONS, *, poll=1.0, sleep=time.sleep, clock=None):
    """Wait for box `number`'s copy to be written, recording each write time for `status`, and send the first verdict
    line a write brings to `notify`, once. Ends then, once another check settles the box, or after WATCH_FOR."""
    clock = clock or (lambda: datetime.now(timezone.utc))
    until = clock() + WATCH_FOR
    box = _read(path).get(number)
    if not box:
        raise ValueError(f'no box {number}')
    doc = Path(box['doc'])
    seen = _written(doc)
    while clock() < until:
        sleep(poll)
        boxes = _read(path)
        if boxes.get(number, {}).get('state', 'used') in (*FINAL, 'approved'):
            return None
        try:
            written = _written(doc)
        except OSError:
            written = None
        if written == seen:
            continue
        seen = written
        if written:
            boxes[number].setdefault('writes', []).append(written.isoformat())
            _write(boxes, path)
        lines = check(path, sessions, only=number)
        if lines:
            notify(NOTE + lines[0])
            return lines[0]
    return None


def _spawn(number, session):
    """Start `watch` for box `number` in a hidden process that outlives the arming shell; returns its PID."""
    log = RECORD.with_name(f'approval-box-{number}.log')
    log.parent.mkdir(parents=True, exist_ok=True)
    hidden = ({'creationflags': subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt'
              else {'start_new_session': True})
    with open(log, 'w', encoding='utf-8') as output:
        return subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'watch', number, '--notify', session],  # pylint: disable=consider-using-with
                                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, close_fds=True,
                                **hidden).pid


def main(arguments):
    """Run `ai team box arm|check|verify|list`."""
    parser = argparse.ArgumentParser(prog='ai team box', description="James's approval box on review docs.")
    actions = parser.add_subparsers(dest='action', required=True)
    arming = actions.add_parser('arm', help="Copy a doc into this session's files and watch its box")
    arming.add_argument('doc')
    arming.add_argument('--to', metavar='DIR', help="Folder for the copy (default: this session's files\\pr-reviews)")
    arming.add_argument('--notify', metavar='SESSION',
                        help="Session the watcher messages with the verdict (default: this session)")
    watching = actions.add_parser('watch', help="Message a box's verdict within seconds of its save (arm starts it)")
    watching.add_argument('number')
    watching.add_argument('--notify', metavar='SESSION', required=True)
    actions.add_parser('check', help='Print every live box and what it reads as now (records nothing)')
    verifying = actions.add_parser('verify', help='Spend an approved box on its push, once')
    verifying.add_argument('number', type=int)
    verifying.add_argument('--pin', help='The pin the push uses, for a push box')
    actions.add_parser('list', help='Print every box and its recorded state')
    keys = actions.add_parser('key', help="Register, list, or revoke the phone passkeys that approve boxes")
    key_actions = keys.add_subparsers(dest='key_action', required=True)
    adding = key_actions.add_parser('add', help="Store a phone's key once the fingerprint typed at the PC matches")
    adding.add_argument('label', help='A name for the phone, such as iphone')
    adding.add_argument('--code', required=True, help='The key code the approval page shows')
    adding.add_argument('--fingerprint', required=True, help='The fingerprint as typed at the PC')
    adding.add_argument('--page', required=True, help="The approval page's URL; its host is the passkey's RP ID")
    key_actions.add_parser('list', help='Print every key, its fingerprint, host, and whether it is revoked')
    revoking = key_actions.add_parser('revoke', help='Stop a key from approving anything')
    revoking.add_argument('label')
    args = parser.parse_args(list(arguments))
    try:
        if args.action == 'arm':
            session = os.environ.get('COPILOT_AGENT_SESSION_ID')
            if not args.to and not session:
                raise ValueError("run arm in the session that opens the doc, or give --to")
            number, copy = arm(args.doc, args.to or SESSIONS / session / 'files' / 'pr-reviews')
            print(f'box {number} armed at {copy}')
            print(f'Open it with open_canvas: canvasId "editor", scope "workspace", path "pr-reviews/{copy.name}"')
            notify = args.notify or session
            if notify:
                print(f'Watching it (pid {_spawn(number, notify)}): session {notify} gets the verdict within '
                      'seconds of the save')
            else:
                print('Not watched: give --notify to have a session messaged when it is saved')
        elif args.action == 'watch':
            import app_bridge  # pylint: disable=import-outside-toplevel
            github = app_bridge.github_command()

            def notify(text):
                sent = app_bridge.send_message(github, args.notify, text)
                print(f"{datetime.now():%H:%M:%S} " + (f'sent: {text}' if sent.returncode == 0
                                                       else f'send failed: {(sent.stderr or sent.stdout).strip()}'))
            print(watch(args.number, notify) or f'box {args.number} settled elsewhere or not saved; nothing sent')
        elif args.action == 'verify':
            box = verify(args.number, args.pin)
            print(f"box {args.number} verified and spent: {box['action']}")
        elif args.action == 'key':
            import team_passkey  # pylint: disable=import-outside-toplevel
            if args.key_action == 'add':
                printed = team_passkey.add_key(args.label, args.code, args.fingerprint, args.page)
                print(f'key {args.label} stored ({printed}, {args.page}) in {team_passkey.keys_path()}')
            elif args.key_action == 'revoke':
                team_passkey.revoke_key(args.label)
                print(f'key {args.label} revoked; it approves nothing now')
            else:
                print('\n'.join(team_passkey.key_lines()))
        elif args.action == 'check':
            for line in check(record=False) or ['no live boxes']:
                print(line)
        else:
            for number, box in _read().items():
                print(f"box {number} {box['state']}: {box['action']} ({box['doc']})")
    except (OSError, ValueError) as error:
        print(f'ai team box {args.action}: {error}')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

"""`ai team box`: James's approval box, the first line of a review doc that he ticks in the editor canvas.

`dev pr push-review` starts its doc with `- [ ] James approves: <action>`. `arm` copies the doc into the calling
session's files, where the editor canvas opens it, and records the copy's SHA-256 and the size of every local session
log. A box counts as James's approval only when all of these hold:

- its line reads `[x]`;
- the copy with that line set back to `[ ]` still has the recorded SHA-256;
- no session log written since arming shows a tool call that could have touched the copy. Such a call is a canvas
  action on a canvas opened over the copy, or any other call naming its file, except reads and messages.

A log that is gone, shrank, or can't be read makes the result unknown, never an approval. `verify` binds one approval
to one push, once, and re-checks the doc and the logs first.
"""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

RECORD = Path.home() / '.dev_temp' / 'dev_cli' / 'approval-boxes.json'
SESSIONS = Path.home() / '.copilot' / 'session-state'
BOX = re.compile(r'- \[([ xX])\] James approves: (.+)')
PIN = re.compile(r'^Pin: `([0-9a-f]{40}\.\.(?:[0-9a-f]{40}:)?[0-9a-f]{40})`$', re.MULTILINE)
# Tools that only read or message; any other tool call naming the doc's file counts as a touch.
READS = frozenset({'view', 'open_canvas', 'grep', 'rg', 'glob', 'send_session_message', 'write_agent', 'ask_user'})
FINAL = ('changed', 'touched', 'used', 'superseded')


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


def _touch(name, offsets, sessions):
    """(touch, unknown, logs read): the first tool call since arming that could have changed the file `name`, or
    why the logs can't show there was none."""
    needle, logs = name.casefold(), _logs(sessions)
    gone = [key for key in offsets if key not in logs]
    if gone:
        return None, f'{len(gone)} session log(s) present at arming are gone', 0
    for key, log in logs.items():
        canvases = set()
        try:
            with open(log, 'rb') as stream:
                start = offsets.get(key, 0)
                if stream.seek(0, os.SEEK_END) < start:
                    return None, f'session log {log.parent.name} shrank', 0
                stream.seek(start)
                for raw in stream:
                    if b'"tool.execution_start"' not in raw:
                        continue
                    if not raw.endswith(b'\n'):
                        break
                    event = json.loads(raw)
                    if event.get('type') != 'tool.execution_start':
                        continue
                    tool = event['data'].get('toolName')
                    arguments = event['data'].get('arguments') or {}
                    named = needle in json.dumps(arguments).casefold()
                    if tool == 'open_canvas' and named:
                        canvases.add(arguments.get('instanceId'))
                    elif (tool == 'invoke_canvas_action' and arguments.get('instanceId') in canvases
                          or named and tool not in READS):
                        return f"{tool} in session {log.parent.name[:8]} at {event.get('timestamp', '?')}", None, 0
        except (OSError, ValueError, KeyError, AttributeError) as error:
            return None, f'session log {log.parent.name} unreadable: {error}', 0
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
    touch, unknown, read = _touch(doc.name, box['logs'], sessions)
    if unknown:
        return 'unknown', unknown
    if touch:
        return 'touched', f'touched by {touch}'
    ticked = datetime.fromtimestamp(doc.stat().st_mtime).strftime('%H:%M')
    return 'approved', f'ticked {ticked}; {read} session logs read, no tool touched it'


def check(path=None, sessions=SESSIONS, record=True):
    """Lines for boxes whose state changed (all live boxes when not recording), recording the changes."""
    boxes, lines = _read(path), []
    for number, box in boxes.items():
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


def main(arguments):
    """Run `ai team box arm|check|verify|list`."""
    parser = argparse.ArgumentParser(prog='ai team box', description="James's approval box on review docs.")
    actions = parser.add_subparsers(dest='action', required=True)
    arming = actions.add_parser('arm', help="Copy a doc into this session's files and watch its box")
    arming.add_argument('doc')
    arming.add_argument('--to', metavar='DIR', help="Folder for the copy (default: this session's files\\pr-reviews)")
    actions.add_parser('check', help='Print every live box and what it reads as now (records nothing)')
    verifying = actions.add_parser('verify', help='Spend an approved box on its push, once')
    verifying.add_argument('number', type=int)
    verifying.add_argument('--pin', help='The pin the push uses, for a push box')
    actions.add_parser('list', help='Print every box and its recorded state')
    args = parser.parse_args(list(arguments))
    try:
        if args.action == 'arm':
            session = os.environ.get('COPILOT_AGENT_SESSION_ID')
            if not args.to and not session:
                raise ValueError("run arm in the session that opens the doc, or give --to")
            number, copy = arm(args.doc, args.to or SESSIONS / session / 'files' / 'pr-reviews')
            print(f'box {number} armed at {copy}')
            print(f'Open it with open_canvas: canvasId "editor", scope "workspace", path "pr-reviews/{copy.name}"')
        elif args.action == 'verify':
            box = verify(args.number, args.pin)
            print(f"box {args.number} verified and spent: {box['action']}")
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

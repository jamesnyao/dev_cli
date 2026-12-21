"""`ai pop`: the user's approval box, the first line of a review doc that they tick in the editor canvas.

`dev pr push-review` starts its doc with `- [ ] <user> approves: <action>`. `arm` copies the doc into the calling
session's files, where the editor canvas opens it, records the copy's SHA-256 and the size of every local session
log, and starts a watcher that messages the arming session within seconds of a save. A box counts as the user's approval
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
import secrets
import subprocess
import sys
import tempfile
import time

from dev_cli.core import user as team_user

CHECKOUT = Path(__file__).resolve().parents[2]  # the checkout: dev_cli/ai/pop.py
RECORD = Path.home() / '.dev_temp' / 'dev_cli' / 'approval-boxes.json'
SESSIONS = Path.home() / '.copilot' / 'session-state'
BOX = r'- \[([ xX])\] {user} approves: (.+)'  # with `team_user.pattern`
PIN = re.compile(r'^Pin: `([0-9a-f]{40}\.\.(?:[0-9a-f]{40}:)?[0-9a-f]{40})`\r?$', re.MULTILINE)
# Tools that only read or message, never a touch.
READS = frozenset({'view', 'open_canvas', 'grep', 'rg', 'glob', 'send_session_message', 'write_agent', 'ask_user'})
# Tools whose `path` names the one file they write.
WRITERS = frozenset({'edit', 'create'})
SLACK = timedelta(seconds=2)  # between a log's timestamps and the file system's write time
FINAL = ('changed', 'touched', 'used', 'superseded')
WATCH_FOR = timedelta(hours=24)
PASSKEY_FOR = timedelta(minutes=60)  # how long a box's passkey challenge lasts
NOTE = 'pop: '  # the service's opening, so a presence check never reads the message as the user's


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
    match = team_user.pattern(BOX).fullmatch(first)
    if not match or match[1] != ' ':
        raise ValueError(f'{source} does not start with an unticked "- [ ] {team_user.name()} approves: <action>" line')
    copy = Path(folder) / Path(source).name
    boxes = _read(path)
    for box in boxes.values():
        if box['doc'] == str(copy) and box['state'] not in FINAL:
            box.update(state='superseded', logs={})
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_bytes(data)
    pin = PIN.search(data.decode('utf-8', 'replace'))
    number = str(max(map(int, boxes), default=0) + 1)
    now = now or datetime.now(timezone.utc)
    boxes[number] = {'doc': str(copy), 'action': match[2], 'pin': pin[1] if pin else None, 'sha256': _sha(data),
                     'armed': now.isoformat(timespec='seconds'), 'state': 'open',
                     'nonce': secrets.token_hex(16), 'expires': (now + PASSKEY_FOR).isoformat(timespec='seconds'),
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
    match = team_user.pattern(BOX).fullmatch(first)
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
        state, detail = (box['state'], box.get('detail')) if box.get('via') == 'passkey' else status(box, sessions)
        if record and (state, detail) == (box['state'], box.get('detail')):
            continue
        if state != 'open' or not record:
            verdict = {'approved': f'APPROVED by {team_user.name()}', 'unknown': 'unknown'}.get(
                state, f'{state}, not an approval')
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
    state, detail = ('approved', None) if box.get('via') == 'passkey' else status(box, sessions)
    if state != 'approved':
        raise ValueError(f'box {number} no longer reads as approved: {state}, {detail}')
    box.update(state='used', used=(now or datetime.now(timezone.utc)).isoformat(timespec='seconds'), logs={})
    _write(boxes, path)
    return box


def approval_text(number, box):
    """The canonical text a passkey signs to approve box `number`."""
    from dev_cli.ai import _pop_passkey as team_passkey  # pylint: disable=import-outside-toplevel
    return team_passkey.canonical(number, box['action'], box['pin'], box['nonce'], box['expires'])


def approve(number, code, path=None, keys_path=None, now=None, page=None):  # pylint: disable=too-many-arguments
    """Mark box `number` approved by a registered passkey's signature over its canonical text, once: the box must be
    open, armed with a passkey challenge, unexpired, and a push box (`team_passkey.approvable`), and the key must be
    for approval page `page` when one is configured. Records every attempt on the box; raises ValueError on a
    refusal."""
    from dev_cli.ai import _pop_passkey as team_passkey  # pylint: disable=import-outside-toplevel
    now = now or datetime.now(timezone.utc)
    boxes = _read(path)
    box = boxes.get(str(number))
    if not box:
        raise ValueError(f'no box {number}')
    attempt = {'at': now.isoformat(timespec='seconds'), 'code': _sha((code or '').encode('utf-8'))[:16]}
    try:
        if box['state'] != 'open':
            raise ValueError(f"box {number} is {box['state']}, not open")
        if not box.get('nonce'):
            raise ValueError(f'box {number} has no passkey challenge; arm it again')
        if now >= _when(box['expires']):
            raise ValueError(f"box {number} expired at {box['expires']}")
        why = team_passkey.approvable(box['action'], box.get('pin'))
        if why:
            raise ValueError(f'box {number} needs the PC: {why}')
        keys = {label: entry for label, entry in team_passkey.read_keys(keys_path).items()
                if page is None or entry.get('page') == page}
        label = team_passkey.check_assertion(code, approval_text(number, box), keys)
        spent = Path(path or RECORD).with_name(f"approval-box-{number}-{box['nonce']}.spent")
        try:
            with open(spent, 'x', encoding='utf-8') as marker:
                marker.write(attempt['at'])
        except FileExistsError as error:
            raise ValueError(f'box {number} was already approved with this challenge') from error
    except ValueError as error:
        box.setdefault('attempts', []).append({**attempt, 'result': str(error)})
        _write(boxes, path)
        raise
    detail = f"passkey {label} ({keys[label]['fingerprint']}, {keys[label]['host']})"
    box.setdefault('attempts', []).append({**attempt, 'result': f'approved by {detail}'})
    box.update(state='approved', via='passkey', key=label, fingerprint=keys[label]['fingerprint'], detail=detail,
               approved=attempt['at'], logs={})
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
    # A module in the package can't run by its path, so the watcher runs as one, from the checkout.
    with open(log, 'w', encoding='utf-8') as output:
        return subprocess.Popen([sys.executable, '-m', 'dev_cli.ai.pop', 'watch', number, '--notify', session],  # pylint: disable=consider-using-with
                                cwd=CHECKOUT, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                close_fds=True, **hidden).pid


def _print_link(number, page):
    """Print box `number`'s passkey approval link on `page`, when a key is registered for it and the box may be
    approved away from the PC."""
    from dev_cli.ai import _pop_passkey as team_passkey  # pylint: disable=import-outside-toplevel
    box = _read()[str(number)]
    try:
        keys = [entry for entry in team_passkey.read_keys().values() if not entry['revoked'] and entry['page'] == page]
        why = team_passkey.approvable(box['action'], box.get('pin'))
        url = team_passkey.link(approval_text(number, box), page) if keys and not why else None
    except (OSError, ValueError) as error:
        why = str(error)
    if why:
        print(f'No passkey link: {why}')
    elif url:
        print(f"Passkey approval link (until {box['expires']}): {url}")


def _commit():
    found = subprocess.run(['git', '-C', str(CHECKOUT), 'rev-parse', '--short', 'HEAD'],
                           capture_output=True, text=True, check=False)
    return found.stdout.strip() or 'unknown'


def main(arguments, page=None):
    """Run `ai pop arm|check|verify|list|key`; `page` is the configured approval page (`ai.approvalPage`), the
    only one whose keys approve."""
    parser = argparse.ArgumentParser(prog='ai pop', description="The user's approval box on review docs.")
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
    verifying = actions.add_parser('verify', help='Spend an approved box on its push, once; or, with --assertion, '
                                                  "approve it with a phone passkey's code")
    verifying.add_argument('number', type=int)
    verifying.add_argument('--pin', help='The pin the push uses, for a push box')
    verifying.add_argument('--assertion', metavar='CODE', help='The approval code the approval page showed')
    actions.add_parser('list', help='Print every box and its recorded state')
    keys = actions.add_parser('key', help="Register, list, or revoke the phone passkeys that approve boxes")
    key_actions = keys.add_subparsers(dest='key_action', required=True)
    adding = key_actions.add_parser('add', help="Store a phone's key once the fingerprint typed at the PC matches")
    adding.add_argument('label', help='A name for the phone, such as iphone')
    adding.add_argument('--code', required=True, help='The key code the approval page shows')
    adding.add_argument('--fingerprint', required=True, help='The fingerprint as typed at the PC')
    adding.add_argument('--page', help="The approval page's URL, whose host is the passkey's RP ID (default: "
                                       'ai.approvalPage, the only page allowed when set)')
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
            if page:
                _print_link(number, page)
            notify = args.notify or session
            if notify:
                print(f'Watching it (pid {_spawn(number, notify)}): session {notify} gets the verdict within '
                      'seconds of the save')
            else:
                print('Not watched: give --notify to have a session messaged when it is saved')
        elif args.action == 'watch':
            from dev_cli.ai import app as app_bridge  # pylint: disable=import-outside-toplevel
            github = app_bridge.github_command()

            def notify(text):
                sent = app_bridge.send_message(github, args.notify, text)
                print(f"{datetime.now():%H:%M:%S} " + (f'sent: {text}' if sent.returncode == 0
                                                       else f'send failed: {(sent.stderr or sent.stdout).strip()}'))
            print(watch(args.number, notify) or f'box {args.number} settled elsewhere or not saved; nothing sent')
        elif args.action == 'verify' and args.assertion:
            box = approve(args.number, args.assertion, page=page)
            print(f"box {args.number} APPROVED by {box['detail']}: {box['action']} (verifier {_commit()})")
        elif args.action == 'verify':
            box = verify(args.number, args.pin)
            print(f"box {args.number} verified and spent: {box['action']}")
        elif args.action == 'key':
            from dev_cli.ai import _pop_passkey as team_passkey  # pylint: disable=import-outside-toplevel
            if args.key_action == 'add':
                chosen = args.page or page
                if not chosen or page and chosen != page:
                    raise ValueError(f'keys register only for the configured approval page {page}' if page else
                                     'give --page, or set ai.approvalPage')
                printed = team_passkey.add_key(args.label, args.code, args.fingerprint, chosen)
                print(f'key {args.label} stored ({printed}, {chosen}) in {team_passkey.keys_path()}')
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
        print(f'ai pop {args.action}: {error}')
        return 1
    return 0


if __name__ == '__main__':
    # `arm` starts the watcher as this module, not through dev, so it reads the user's name itself.
    team_user.configure_from_files()
    sys.exit(main(sys.argv[1:]))

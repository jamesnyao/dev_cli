"""The user's hourly update, delivered every hour without depending on one session being up.

`Hourly.draft` leads with what each teammate is working on (`working`: one line per teammate, her marker first), then
what landed since the last update (the team's PRs merged since then, and the team ledger's `Done` entries; a merge is
reported as merged, never as rolled out), a pointer to any newer entries in today's team log, the P0-P2 items in the
work list and then the team ledger's P0 and P1 items, and last the user's to-do (`ai blocked todo`), where each item
the user already received in an update, unchanged since, folds into one line (`fold_todo`). `Hourly.send`
lints it with the brief lint (`ai.briefLint`), sends it to proxy's chat through the app, tries
once more after 30 seconds, and records the send with the to-do items it carried. When the full draft fails the lint
it sends a short summary instead,
so an update always goes out. The work monitor calls `Hourly.send` itself on any run where `due` finds no update
recorded in the last 45 minutes, unless the state file says the team is at EOD.

`ai status-update` (`status_update`) records the lines for the user's 5-minute updates (`update`, `updates`), which
the session heartbeat sends while they are active; at the PC an update shows as a toast (`show_at_pc`).
"""

import argparse
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import html
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from dev_cli.ai import _commands as commands
from dev_cli.ai import app
from dev_cli.ai import blocked
from dev_cli.ai import proxy_monitor
from dev_cli.ai import rollout
from dev_cli.ai import teammate
from dev_cli.core import user
from dev_cli.ai import _session_runtime as session_runtime
from dev_cli.dev import work as dev_work
from dev_cli.core import ado_client
from dev_cli.core import dev_config
from dev_cli.core import terminal
from dev_cli.core.config import expand_config_path

DUE = timedelta(minutes=45)
RETRY_AFTER = 30
FOCUS = 'status-focus.json'  # whether the lead turned focus on (`ai status-update focus on|off`)
FOCUS_SENT = 'focus-sent.json'  # the focus lines' keys as the user last received them in the relay's chat
FOCUS_TIMEOUT = 120
FOCUS_LAST = 'focus-last.json'  # the focus command's last good lines, for a read that fails
FOCUS_KEPT = timedelta(hours=1)  # how long those lines stand in for a failed read
# The ages in a focus line that move every minute, which never make it new.
FOCUS_AGES = re.compile(r'\b\d+ h \d+ min ago\b|\b\d+ min ago\b')
ITEM = re.compile(r'^\(([0-2])\) (.+?) - id: [\w-]+ - owner: (\S+)')
ANY_ITEM = re.compile(r'^\(\d+\) ')
ENTRY = re.compile(r'^- (\d{1,2}):(\d{2}) (.*)$')
LEDGER_ITEM = re.compile(r'^- .* - id: ([\w-]+)')
LEDGER_IN_PROGRESS = re.compile(r'^- \(P([01])\) (.+?) - id: \S+(?: - owner: (\S+))?')
LEDGER_DETAIL = re.compile(r'^\s+- (.*)$')
LEDGER_DONE = re.compile(r'^\s+- Done (\d{2}-\d{2}) ((?:[01]?\d|2[0-3]):[0-5][\dx]) \(([^)]+)\): (.*)$')
CLOSED = re.compile(r'^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})')
AT_EOD = re.compile(r'^State: EOD\b', re.MULTILINE)
# An item line's owner marker, after its dash, which counting and trimming skip.
MARKED = re.compile(r'^(\s*- )\S+ (?=Item |Done |Merged:|P\d)')
PR_LINK = re.compile(r'\[(PR\s+' + blocked.PR_ID.pattern + r')(?:\\.|[^\]\\\n])*\]\([^\s)]+\)', re.IGNORECASE)
BRIEF_PREFIX = re.compile(r'^\s*(?:(?:#{1,6}|[-*+]|\d+[.)])\s+)?(?:[^\w\s]\ufe0f?\s+[A-Z]\s+)?')
PR_ASK = (r'(?:(?:please|(?:can|could|would|will) you(?: please)?)\s+)?'
          r'(?:abandon|activate|approve|ask (?:the )?reviewers?|choose|complete|decide|merge|publish|push|review)\b')
PR_FIRST = r'(?:PR\s+)?(' + blocked.PR_ID.pattern + ')'
ASK_FIRST = re.compile(PR_ASK, re.IGNORECASE)
ASK_AFTER_PR = re.compile(r'(?:for\s+)?' + PR_FIRST + r'\s*(?:[:,\u2013\u2014-]|\s)\s*' + PR_ASK, re.IGNORECASE)
PR_ONLY = re.compile(PR_FIRST, re.IGNORECASE)
NEXT_PR = re.compile(r'(?:\s*,\s*(?:(?:and|or)\s+)?|\s+(?:and|or)\s+)' + PR_FIRST, re.IGNORECASE)
ASK_CONTEXT = re.compile(r'\b(?:after|because|before|once|since|unless|until|when|while)\b', re.IGNORECASE)
# Every hourly opens with this: a message sent through the app's command line carries no sender, so the chat that
# relays to the user tells the update from the user's own words by it.
OPENING = session_runtime.HOURLY_OPENING


def record_path():
    return session_runtime.state_dir() / 'hourly.json'


SENT_LOG = 'status-sent.json'  # each status sent in the last two hours: when, and its words' fingerprint
SENT_KEPT = timedelta(hours=2)


def log_sent(now, text, record=None):
    """Record a status sent to the relay beside its send record (`record`, the hourly's by default), so the call check
    can tell a late or altered post of it."""
    words = hashlib.sha256(' '.join(text.split()).encode('utf-8')).hexdigest()
    file = Path(record or record_path()).with_name(SENT_LOG)
    try:
        sent = json.loads(file.read_text(encoding='utf-8')).get('sent') or []
    except (OSError, ValueError, AttributeError):
        sent = []
    kept = []
    for entry in sent:
        try:
            if now - datetime.fromisoformat(entry['at']) <= SENT_KEPT:
                kept.append(entry)
        except (TypeError, KeyError, ValueError):
            continue
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps({'sent': [*kept, {'at': now.isoformat(timespec='seconds'), 'words': words}]}),
                        encoding='utf-8')
    except OSError:
        pass  # the status already went out; a log that can't be written only leaves the call check without it


def last_sent(path=None):
    """When an hourly update was last sent, or None."""
    try:
        return datetime.fromisoformat(json.loads(Path(path or record_path()).read_text(encoding='utf-8'))['sent'])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def due(now, path=None):
    sent = last_sent(path)
    return sent is None or now - sent >= DUE


def _record(path):
    try:
        found = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def run_bounded(command, timeout):
    """`command`'s completed process, its output as text; when it outlives `timeout`, its whole process tree is
    killed and TimeoutExpired raised. Killing only the process would leave a child that inherited its pipes, and
    waiting on those would outlast the timeout."""
    group = ({'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt'
             else {'start_new_session': True})
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
                          errors='replace', **group) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            if os.name == 'nt':
                subprocess.run(['taskkill', '/F', '/T', '/PID', str(process.pid)], capture_output=True, check=False)
            else:
                os.killpg(process.pid, signal.SIGKILL)  # pylint: disable=no-member  # POSIX only
            process.kill()
            process.communicate(timeout=timeout)
            raise
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def received_todo(path=None):
    """The keys (`_todo_key`) of the to-do items the last recorded update carried."""
    keys = _record(path or record_path()).get('todo')
    return set(keys) if isinstance(keys, list) else set()


def focus_received(keys):
    """Record the keys of the focus lines the user now has in the relay's chat (`Hourly.focus_lines`)."""
    session_runtime.save_state(FOCUS_SENT, {'keys': list(keys)})


TODO_HEADING = re.compile(r'^\d+\. ')
TODO_ITEM = re.compile(r'^\s*- (?:\S+ )?Item (\d+): (.*)$')
TODO_RANK = re.compile(r'\bItem \d+: ')
TODO_DETAIL = ('- Blocks:', '- Proof of presence needed')


def _todo_groups(lines):
    """([(heading, [item, ...]), ...], the other lines) from `blocked.todo`'s lines, where each item is its lines:
    its PR link lines, its `Item N:` line, then its `Blocks:` and presence lines."""
    groups, rest, pending = [], [], []
    for line in lines:
        if TODO_HEADING.match(line):
            groups.append((line, []))
        elif not groups or not line.startswith(' '):
            rest.append(line)
        elif TODO_ITEM.match(line):
            groups[-1][1].append([*pending, line])
            pending = []
        elif line.lstrip().startswith(TODO_DETAIL) and groups[-1][1] and not pending:
            groups[-1][1][-1].append(line)
        else:
            pending.append(line)
    return groups, rest


def _todo_line(item):
    return next(match for line in item if (match := TODO_ITEM.match(line)))


def _todo_key(item):
    """An item's key: its lines without its rank, which changes whenever an item above it leaves."""
    text = '\n'.join(TODO_RANK.sub('Item: ', line, count=1) if TODO_ITEM.match(line) else line for line in item)
    return hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]


def _todo_title(item):
    """An item's title: its text up to its first colon outside brackets, or its first sentence if that's shorter."""
    text, depth = _todo_line(item)[2], 0
    sentence = _first_sentence(text)
    for index, char in enumerate(text):
        depth += (char in '([') - (char in ')]')
        if char == ':' and depth == 0 and text[index + 1:index + 2] in ('', ' '):
            return min(text[:index], sentence, key=len)
    return sentence


def fold_todo(lines, received):
    """(lines, keys): the to-do (`blocked.todo`'s lines) with each item whose key is in `received`, so the user
    already has it unchanged, folded into one line, "N unchanged in your order; next: <title>", naming the
    top-ranked of them; new and changed items show in full under their place headings, renumbered. `keys` names
    every item, shown or folded, as the user now has them."""
    groups, rest = _todo_groups(lines)
    shown, folded, keys = [], [], []
    for heading, items in groups:
        kept = []
        for item in items:
            keys.append(key := _todo_key(item))
            (folded if key in received else kept).append(item)
        if kept:
            shown.append((heading, kept))
    found = []
    for number, (heading, items) in enumerate(shown, 1):
        found.append(TODO_HEADING.sub(f'{number}. ', heading, count=1))
        found += [line for item in items for line in item]
    if folded:
        top = min(folded, key=lambda item: int(_todo_line(item)[1]))
        found.append(f'- {len(folded)} unchanged in your order; next: {_todo_title(top)}')
    return found + rest, keys


def _link_prs(text, link):
    def one(match):
        url = blocked.URL.search(link(match[0]) or '')
        return f'[{match[0]}]({url[1]})' if url else match[0]
    return blocked.PR_ID.sub(one, text)


def _first_sentence(text):
    return re.split(r'(?<=\.)\s', text, maxsplit=1)[0]


def new_log_entries(log_text, since):
    """How many of today's log entries come after `since` (local time; None for all), by place in the log: after the
    last one stamped before `since`, so an earlier entry whose stamp ran ahead of the clock never counts as new."""
    entries = [int(match[1]) * 60 + int(match[2]) for line in log_text.splitlines() if (match := ENTRY.match(line))]
    if not since:
        return len(entries)
    floor = since.hour * 60 + since.minute
    return len(entries) - max((index + 1 for index, minute in enumerate(entries) if minute < floor), default=0)


def _unmarked(line):
    return MARKED.sub(r'\1', line)


def ledger_done(text, since):
    """(item ID, first sentence, owner) for each ledger `Done MM-DD HH:MM (owner): ...` entry stamped after `since`."""
    found, item = [], None
    for line in text.splitlines():
        if match := LEDGER_ITEM.match(line):
            item = match[1]
        elif match := LEDGER_DONE.match(line):
            stamp = datetime.strptime(f'{since.year}-{match[1]} {match[2].replace("x", "0")}', '%Y-%m-%d %H:%M')
            if stamp.replace(tzinfo=since.tzinfo) > since:
                found.append((item or '?', _first_sentence(match[4]), match[3]))
    return found


def merged_prs(dev, since):
    """The IDs of the team's PRs (the signed-in user's) completed after `since`, in each configured ADO project."""
    found = []
    repos = dev_config.load_config().get('repos', [])
    for org, project in sorted({parsed[:2] for parsed in (ado_client.parse_ado_remote(entry.get('remoteUrl', ''))
                                                          for entry in repos) if parsed}):
        org_url = ado_client.project_url(org)
        records = dev.ado_list_pages(f'{ado_client.project_url(org, project)}/_apis/git/pullrequests', {
            'searchCriteria.creatorId': dev.authenticated_ado_user(org_url),
            'searchCriteria.status': 'completed', 'searchCriteria.queryTimeRangeType': 'closed',
            'searchCriteria.minTime': since.isoformat(), 'api-version': ado_client.ADO_API_VERSION}, 'pullRequestId')
        for record in records:
            closed = CLOSED.match(str(record.get('closedDate') or ''))
            if closed and datetime.fromisoformat(closed[1] + '+00:00') > since:
                found.append(str(record['pullRequestId']))
    return found


def receipts(done, merged, new_entries, link, marks=None):
    """The update's landed lines: each ledger Done entry, after its owner's marker, then each merged PR no Done entry
    names (so neither is counted twice), then a pointer to newer log entries."""
    named = {pr_id for _, text, _ in done for pr_id in blocked.PR_ID.findall(text)}
    lines = [f'- {blocked.owner_marker(owner, marks)}Done ({item}): {_link_prs(text, link)}'
             for item, text, owner in done]
    lines += [f"- Merged: {link(pr_id) or pr_id}" for pr_id in merged if pr_id not in named]
    if new_entries:
        lines.append(f"- More in today's team log: {new_entries} new entr{'y' if new_entries == 1 else 'ies'}.")
    return lines


def work_items(text, link, marks=None):
    """The phone-sized goals view of a work list's In Progress section: one line per P0 and P1 item (its owner's
    marker, title, owner, and the first sentence of its latest status), then how many P2 items there are."""
    items, section, open_item = [], '', False
    for line in text.splitlines():
        if line.startswith('# '):
            section, open_item = line, False
        elif ANY_ITEM.match(line):
            match = ITEM.match(line) if 'Progress' in section else None
            open_item = bool(match)
            if match:
                items.append((match[1], match[2], match[3], []))
        elif open_item and line.startswith('  - '):
            items[-1][3].append(line[4:].strip())
        elif line.strip() and not line.startswith('  '):
            open_item = False
    found = []
    for priority, title, owner, bullets in items:
        if priority == '2':
            continue
        bullets = bullets or ['no status']
        status = bullets[-1] if bullets[-1] != 'active' or len(bullets) == 1 else f'active; {bullets[-2]}'
        found.append(f'- {blocked.owner_marker(owner, marks)}P{priority} {title} ({owner}): '
                     f'{_link_prs(_first_sentence(_twelve_hour(status)), link)}')
    p2 = sum(1 for item in items if item[0] == '2')
    return found + ([f"- P2: {p2} item{'s' if p2 != 1 else ''} in progress"] if p2 else [])


def ledger_items(text, link, marks=None):
    """The team ledger's In Progress P0 and P1 entries in the work list's shape: each owner's marker, the title without
    its trailing "(<user> ...)" source quote, the owner's first name, and the first sentence of its last detail line,
    which the lead keeps as its newest status."""
    items, in_progress, open_item = [], False, False
    for line in text.splitlines():
        if line.startswith('# '):
            in_progress, open_item = line[2:].startswith('In Progress'), False
        elif line.startswith('- '):
            open_item = False
            if in_progress and (match := LEDGER_IN_PROGRESS.match(line)):
                items.append((match[1], _without_quote(match[2]), match[3] or 'no owner', []))
                open_item = True
        elif open_item and (detail := LEDGER_DETAIL.match(line)):
            items[-1][3].append(detail[1].strip())
    found = []
    for priority, title, owner, details in items:
        status = _first_sentence(_clock_times(_twelve_hour(details[-1] if details else 'no status')))
        found.append(f'- {blocked.owner_marker(owner, marks)}P{priority} {title} ({owner}): '
                     f'{_link_prs(status, link)}')
    return found


def _without_quote(title):
    """`title` less a trailing parenthetical that opens with "(" and the user's name, the dated quote the ledger keeps
    as its source."""
    if not title.endswith(')'):
        return title
    depth = 0
    for index in range(len(title) - 1, -1, -1):
        depth += {')': 1, '(': -1}.get(title[index], 0)
        if not depth:
            return title[:index].rstrip() if title.startswith(f'({user.name()}', index) else title
    return title


STAMP = re.compile(r'\b(\d{4}-\d\d-\d\d \d\d:\d\d)\b')
# A bare 24-hour clock time, such as the ledger's "21:20", not one already written with AM or PM.
CLOCK_TIME = re.compile(r'(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)(?![\d:]|\s?[AP]M)')
WORK_ENTRY = re.compile(r'^\((\d)\) (.+?) - id: [\w-]+ - owner: (\S+)')
LEDGER_ENTRY = re.compile(r'^- \(P(\d)\) (.+?) - id: \S+(?: - owner: (\S+))?')
WAITS = re.compile(r'^waiting on:? (.+?)(?: \([^)]*\))? since\b', re.IGNORECASE)
FRESH = timedelta(hours=3)  # how long an `ai teammate now` line stands for what she's doing


def _when(text):
    """An `ai teammate now` stamp as a datetime, or None when it's missing or unreadable."""
    try:
        return datetime.fromisoformat(text) if isinstance(text, str) else None
    except ValueError:
        return None


def _owned(work_text, ledger_text, today):
    """Each owner's first name, casefolded, to her work: `active` and `waiting` as [(priority, title, waits on)] from
    the work list's Work In Progress and the ledger's In Progress, and `finished`, [(time, title)] for her ledger
    entries closed `today` (their newest `Done` line). An entry waits when its latest status says "waiting on ..."
    (the work list) or a `Waiting on:` line says so (the ledger)."""
    found, section, entry = {}, '', []
    for line in work_text.splitlines():
        if line.startswith('# '):
            section, entry = line, []
        elif (match := WORK_ENTRY.match(line)) and 'Progress' in section:
            entry = [int(match[1]), match[2], match[3], []]
            found.setdefault(match[3].casefold(), []).append(entry)
        elif entry and line.startswith('  - '):
            entry[3].append(line[4:].strip())
        elif line.strip() and not line.startswith('  '):
            entry = []
    for entries in found.values():
        for item in entries:
            item[3] = [WAITS.match(item[3][-1])[1]] if item[3] and WAITS.match(item[3][-1]) else []
    finished, section, entry = {}, '', []
    for line in ledger_text.splitlines():
        if line.startswith('# '):
            section, entry = line[2:], []
        elif line.startswith('- '):
            match = LEDGER_ENTRY.match(line)
            entry = [int(match[1]), _without_quote(match[2]), match[3] or '?', [], section] if match else []
            if entry and section.startswith('In Progress'):
                found.setdefault(entry[2].casefold(), []).append(entry)
        elif entry and (detail := LEDGER_DETAIL.match(line)):
            text = detail[1].strip()
            if entry[4].startswith('In Progress') and (waits := WAITS.match(text)):
                entry[3] = [waits[1]]
            done = LEDGER_DONE.match(line)
            if entry[4].startswith('Done') and done and done[1] == f'{today:%m-%d}':
                finished.setdefault(entry[2].casefold(), {})[entry[1]] = done[2].replace('x', '0')
    return {owner: {'active': [(item[0], item[1], None) for item in items if not item[3]],
                    'waiting': [(item[0], item[1], item[3][0]) for item in items if item[3]],
                    'finished': sorted((at, title) for title, at in finished.get(owner, {}).items())}
            for owner in {*found, *finished} for items in [found.get(owner, [])]}


def working(work_text, ledger_text, roster, now, link, lead=None, current=None):  # pylint: disable=too-many-arguments,too-many-locals
    """What each teammate is working on, one line per roster member who isn't a cloud relay, the lead first: her
    marker and initial, then her `ai teammate now` line (`current`: member to {text, at}) while it's under 3 hours
    old; else her highest-priority active item, with how many more are active; else an entry of hers closed today;
    else what her items wait on, the most urgent first; else what she stands by for (her roster `standby`)."""
    owned = _owned(work_text, ledger_text, now.astimezone())
    members = sorted(((member, spec) for member, spec in (roster or {}).items()
                      if isinstance(spec, dict) and spec.get('location') != 'cloud'), key=lambda pair: pair[0] != lead)
    lines = []
    for member, spec in members:
        name = str(spec.get('name') or member.capitalize())
        mine = owned.get(name.split()[0].casefold(), {})
        active = sorted(mine.get('active', []), key=lambda item: item[0])
        waiting = sorted(mine.get('waiting', []), key=lambda item: item[0])
        entry = (current if isinstance(current, dict) else {}).get(member)
        set_at = _when(entry.get('at')) if isinstance(entry, dict) and isinstance(entry.get('text'), str) else None
        if set_at and set_at.tzinfo and timedelta(0) <= now - set_at < FRESH:
            text = entry['text']
        elif active:
            more = len(active) - 1
            text = f"{active[0][1]}{f', and {more} more active' if more else ''}"
        elif mine.get('finished'):
            at, title = mine['finished'][-1]
            text = f"finished {title} at {clock(datetime.strptime(at, '%H:%M').replace(year=2000))}"
        elif waiting:
            _, title, who = waiting[0]
            more = len(waiting) - 1
            text = (f"waiting on {'you' if who.casefold() == user.name().casefold() else who} for {title}"
                    f"{f', and {more} more' if more else ''}")
        else:
            text = f"standing by for {spec['standby']}" if spec.get('standby') else 'on standby, with nothing assigned'
        lines.append(f"{(spec.get('color', '') + ' ').lstrip()}{name[0]}: {_link_prs(text, link)}")
    return lines


def _twelve_hour(text):
    """`text` with each `YYYY-MM-DD HH:MM` work-list stamp written as the user reads one: Dec 17, 3:03 PM. A
    stamp that isn't a real time, such as a hand-written 24:00, stays as written rather than stopping the update."""
    def written(match):
        try:
            moment = datetime.strptime(match[1], '%Y-%m-%d %H:%M')
        except ValueError:
            return match[0]
        return f'{moment:%b} {moment.day}, {clock(moment)}'
    return STAMP.sub(written, text)


def _clock_times(text):
    return CLOCK_TIME.sub(lambda match: clock(datetime(2000, 1, 1, int(match[1]), int(match[2]))), text)


def clock(moment):
    """A clock time as the user reads it: 12-hour local time with AM or PM, such as 5:53 PM."""
    return f'{moment.astimezone():%I:%M %p}'.lstrip('0')


def _asked_prs(text):
    """PRs named in direct asks or listed under an action heading, not references in status prose."""
    under_ask = False
    for line in text.splitlines():
        line = BRIEF_PREFIX.sub('', PR_LINK.sub(r'\1', line.replace('**', '')), count=1).strip()
        if not line:
            continue
        if under_ask and (listed := PR_ONLY.fullmatch(line)):
            yield listed[1]
            continue
        under_ask = False
        for clause in re.split(r'[.!?;]\s+', line):
            if linked := ASK_AFTER_PR.match(clause):
                yield linked[1]
            elif action := ASK_FIRST.match(clause):
                target = ASK_CONTEXT.split(clause[action.end():], maxsplit=1)[0]
                if pr_id := blocked.PR_ID.search(target):
                    yield pr_id[0]
                    end = pr_id.end()
                    # A comma before an explanation is not another target; only continue a list of IDs.
                    while next_id := NEXT_PR.match(target, end):
                        yield next_id[1]
                        end = next_id.end()
                else:
                    under_ask = clause.endswith(':')


def _order_findings(text, state):
    """Check all requested PRs against Review order; do not read state for a brief with no PR asks."""
    asked = dict.fromkeys(_asked_prs(text)) if state else {}
    if not asked:
        return []
    before, order, after = blocked.split_section(state.read_text(encoding='utf-8-sig'))
    recorded = (line for line in before + after if line.startswith((blocked.done_line(), blocked.WITHDRAWN)))
    tracked = set(blocked.PR_ID.findall('\n'.join([*order, *recorded])))
    return [f"PR {pr_id} is asked of {user.name()} but isn't in the Review order; add it with `ai blocked add` first"
            for pr_id in asked if pr_id not in tracked]


class Hourly:  # pylint: disable=too-many-instance-attributes
    """The hourly update from the configured team log folder, state file, work list, brief lint and proxy's chat."""

    focus, shown = {}, None

    def __init__(self, config, dev):
        ai = config.get('ai', {})
        expand = expand_config_path
        self.dev, self.logs = dev, Path(expand((ai.get('teamReport') or {}).get('logs', '')))
        state = (ai.get('teamTick') or {}).get('state')
        self.state = Path(expand(state)) if state else None
        self.lint = expand(ai['briefLint']) if ai.get('briefLint') else None
        self.session = ((ai.get('team') or {}).get('cloud') or {}).get('session')
        lists = dev_work.configured(config.get('workLists') or {}, expand)
        self.work = next((path for path, kind in lists.items() if kind == 'work'), None)
        self.ledger = next((path for path, kind in lists.items() if kind == 'ledger'), None)
        self.marks = blocked.markers(ai.get('team'))
        self.roster, self.lead = ai.get('team') or {}, (ai.get('teamTick') or {}).get('presence')
        self.focus = ai.get('statusFocus') if isinstance(ai.get('statusFocus'), dict) else {}

    def focused(self, now):
        """Why the statuses are focused on `ai.statusFocus`'s lines, or None: the lead turned focus on, or its
        `member` is on the user's live call (`ai call`)."""
        if not self.focus.get('command'):
            return None
        if session_runtime.load_state(FOCUS).get('on'):
            return 'the lead turned focus on'
        member = str(self.focus.get('member') or '')
        initial = str((self.roster.get(member) or {}).get('name') or member)[:1].upper()
        if initial and initial in proxy_monitor.on_call(proxy_monitor.read_roster(), now):
            return f'{initial} is on the call'
        return None

    def focus_lines(self, now, run=run_bounded):
        """(lines, keys): `ai.statusFocus.command`'s output lines, PR IDs linked, and each one's key, its text
        without the ages that move every minute. The command gets FOCUS_TIMEOUT seconds, its process tree included.
        When it fails, its last good lines from within the hour stand in, with one line saying so and how old they
        are; with none, one line says why. A line the brief lint flags is left out and counted."""
        command = [expand_config_path(str(part)) for part in self.focus.get('command') or []]
        try:
            result = run(command, timeout=FOCUS_TIMEOUT)
            why = '' if result.returncode == 0 else ((result.stderr or '').strip().splitlines() or
                                                     [f'it exited {result.returncode}'])[-1]
            found = [] if why else [line.strip() for line in result.stdout.splitlines() if line.strip()]
        except (OSError, subprocess.TimeoutExpired) as error:
            found, why = [], str(error)
        if found:
            session_runtime.save_state(FOCUS_LAST, {'at': now.isoformat(timespec='seconds'), 'lines': found})
        else:
            why = why or 'the command printed nothing'
            last = session_runtime.load_state(FOCUS_LAST)
            at, kept = _when(last.get('at')), last.get('lines')
            if at and at.tzinfo and timedelta(0) <= now - at < FOCUS_KEPT and isinstance(kept, list) and kept:
                found = [*map(str, kept), f'The focus read failed just now ({why}); the lines above are from '
                                          f'{rollout.age(now - at)}.']
            else:
                found = [f"The focus lines can't be read: {why}"]
        lines = [_link_prs(line, self.dev.pr_link) for line in found]
        kept = [line for line in lines if not self.check(f'- {line}\n', order=False)]
        if len(kept) < len(lines):
            kept.append(f'{len(lines) - len(kept)} more focus lines fail the brief lint; the focus command '
                        'prints them.')
        return kept, [FOCUS_AGES.sub('#', line) for line in kept]

    def focus_news(self, now):
        """(lines, keys): while `focused`, the focus lines whose keys the user hasn't received in the relay's chat,
        and every line's key; otherwise nothing."""
        if not self.focused(now):
            return [], None
        lines, keys = self.focus_lines(now)
        received = set(session_runtime.load_state(FOCUS_SENT).get('keys') or [])
        return [line for line, key in zip(lines, keys) if key not in received], keys

    def at_eod(self):
        try:
            return bool(self.state and AT_EOD.search(self.state.read_text(encoding='utf-8-sig')))
        except OSError:
            return False

    def _read(self, path):
        try:
            return Path(path).read_text(encoding='utf-8-sig')
        except (OSError, TypeError):
            return ''

    def parts(self, now):
        """(landed lines, to-do lines or None when unavailable, work lines, since) as of `now`."""
        local, since = now.astimezone(), (last_sent() or now - timedelta(hours=1)).astimezone()
        try:
            merged = merged_prs(self.dev, since)
        except (OSError, ValueError, KeyError, TypeError) as error:
            merged = []
            unknown = [f'- Merged PRs unknown: {error}']
        else:
            unknown = []
        new = new_log_entries(self._read(self.logs / f'{local:%Y-%m-%d}-log.md'),
                              since if since.date() == local.date() else None)
        landed = ledger_done(self._read(self.ledger), since)
        done = receipts(landed, merged, new, self.dev.pr_link, self.marks) + unknown
        try:
            _, section, _ = blocked.split_section(self.state.read_text(encoding='utf-8-sig') if self.state else '')
        except (OSError, ValueError):
            todo = None
        else:
            read_pr = blocked.pr_reader(self.dev)
            todo, _ = blocked.todo(section, self.dev.pr_link, 3, read_pr,
                                   blocked.publish_hold(self.work, self.dev),
                                   blocked.presence_reader(self.dev, read_pr), self.marks)
        work = work_items(self._read(self.work), self.dev.pr_link, self.marks)
        team = ledger_items(self._read(self.ledger), self.dev.pr_link, self.marks)
        if team:
            work = [*(work or ['- none']), 'Team:', *team]
        return done, todo, work, since

    def team_lines(self, now):
        """`working` from the work list, the ledger, the roster and each teammate's `ai teammate now` line."""
        return working(self._read(self.work), self._read(self.ledger), self.roster, now, self.dev.pr_link, self.lead,
                       session_runtime.load_state(teammate.NOW_FILE))

    def rollout_state(self, now):
        """(lines, keys): one line for each Prod rollout in progress (`rollout.lines`), with its owner's `ai teammate
        now` line and its age while it's under 3 hours old, and each rollout's change key by build. A verdict the
        user already received has no line (`rollout.repeat`) but keeps its key. A line the brief lint flags keeps
        only its owner and link."""
        notes = {}
        for member, entry in session_runtime.load_state(teammate.NOW_FILE).items():
            set_at = _when(entry.get('at')) if isinstance(entry, dict) and isinstance(entry.get('text'), str) else None
            if set_at and set_at.tzinfo and timedelta(0) <= now - set_at < FRESH:
                initial = str((self.roster.get(member) or {}).get('name') or member)[0].upper()
                old = int((now - set_at).total_seconds() // 60)
                notes[member] = (entry['text'], f"({initial}'s note, {old} min old)")
        found, keys, sent = [], {}, session_runtime.load_state(rollout.SENT)
        for build, head, detail, key in rollout.lines(self.roster, notes, now):
            keys[build] = key
            if rollout.repeat(build, key, sent):
                continue
            line = f'{head}: {detail}'
            found.append(line if not self.check(f'- {line}\n') else f'{head}: open the run for its live state')
        return found, keys

    def rollout_lines(self, now):
        return self.rollout_state(now)[0]

    def draft(self, now):
        """The 45-minute update. While `focused`, it is the rollout lines and then the focus lines alone. Otherwise its
        to-do folds each item the user received unchanged (`fold_todo`), and its rollout lines leave out a verdict
        they received; `self.shown` keeps (to-do keys or None, rollout keys, focus keys or None) for `send`."""
        if self.focused(now):
            lines, focus_keys = self.focus_lines(now)
            live, keys = self.rollout_state(now)
            self.shown = None, keys, focus_keys
            return '\n'.join([f'{OPENING} {clock(now)}.', '', *([*live, ''] if live else []), *lines]) + '\n'
        done, todo, work, since = self.parts(now)
        team, (live, keys) = self.team_lines(now), self.rollout_state(now)
        if todo is None:
            todo, carried = ['- Review order unavailable; to-do not checked.'], None
        else:
            todo, carried = fold_todo(todo, received_todo())
            todo = [_first_sentence(line) if _unmarked(line).lstrip().startswith('- Item') else line for line in todo]
        self.shown = carried, keys, None
        return '\n'.join([f'{OPENING} {clock(now)}.', '', *([*live, ''] if live else []),
                          *([*team, ''] if team else []),
                          f'Merged and done since {clock(since)}:', *(done or ['- nothing new']), '',
                          'P0 and P1 work:', *(work or ['- none']), '', 'Your to-do:', *todo]) + '\n'

    def summary(self, now):
        """The short update: each Prod rollout in progress, and what each teammate is working on when that passes
        the brief lint, then the counts, so a summary always goes out."""
        done, todo, work, since = self.parts(now)
        if todo is None:
            waiting = 'Review order unavailable'
        else:
            count = sum(1 for line in todo if _unmarked(line).lstrip().startswith('- Item'))
            waiting = f'{count} items on your to-do'
        landed = sum(1 for line in done if _unmarked(line).startswith(('- Done', '- Merged:')))
        goals = sum(1 for line in work if _unmarked(line).startswith(('- P0', '- P1')))
        counts = (f'{landed} merged or done since {clock(since)}, {waiting}, {goals} P0 and P1 '
                  'items in progress. The lead has the details.')
        team, live = self.team_lines(now), self.rollout_lines(now)
        full = '\n'.join([f'{OPENING} {clock(now)}.', '', *([*live, ''] if live else []), *team, '', counts]) + '\n'
        short = '\n'.join([f'{OPENING} {clock(now)}.', '', *live, '', counts]) + '\n' if live else (
            f'{OPENING} {clock(now)}: {counts}\n')
        return full if team and not self.check(full) else short

    def check(self, text, run=subprocess.run, *, order=True):
        """The brief lint's findings for `text`, empty when it passes; raises ValueError when it can't run."""
        node = shutil.which('node')
        if not self.lint or not Path(self.lint).is_file() or not node:
            raise ValueError("can't run the brief lint: set ai.briefLint to an existing script and install node")
        result = run([node, self.lint], input=text, capture_output=True, text=True, encoding='utf-8', check=False)
        if result.returncode not in (0, 1):
            raise ValueError((result.stderr or result.stdout).strip() or f'the brief lint exited {result.returncode}')
        if result.returncode:
            return result.stdout.strip()
        if not order:
            return ''
        try:
            return '\n'.join(_order_findings(text, self.state))
        except (OSError, ValueError) as error:
            warning = f"can't check the Review order: {error}"
            terminal.emit_warn(warning)
            return warning

    def send(self, now, text=None, *, send=app.send_message, sleep=time.sleep, path=None):
        """(sent, detail): send `text` (default: the draft, or the summary when the draft fails the lint) to proxy's
        chat, once more after RETRY_AFTER seconds if that fails, and record it: for the draft, the to-do items it
        carried, and for the draft or the summary, the rollout lines the user received (`rollout.received`)."""
        if not self.session:
            return False, 'no proxy chat: set ai.team.cloud.session'
        note, drafted = '', text is None
        if not drafted and not text.startswith(OPENING):
            return False, f'not sent: an hourly opens with "{OPENING}" and the time, so the relay knows it'
        self.shown = None
        text = self.draft(now) if drafted else text
        carried, keys, focus_keys = self.shown or (None, None, None)
        # A generated draft already takes its to-do from the order; its status prose is not a new ask.
        findings = self.check(text, order=not drafted)
        if findings and not drafted:
            return False, f'not sent: the brief lint flags it:\n{findings}'
        if findings:
            text, note = self.summary(now), ' (the summary: the full draft failed the brief lint)'
            carried = focus_keys = None
            if self.check(text):
                return False, 'not sent: even the summary fails the brief lint'
        github = app.github_command()
        for attempt in (1, 2):
            result = send(github, self.session, text)
            if result.returncode == 0:
                record = Path(path or record_path())
                todo = carried if carried is not None else _record(record).get('todo')
                record.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=record.parent, delete=False) as stream:
                    json.dump({'sent': now.isoformat(timespec='seconds'),
                               'by': os.environ.get('COPILOT_AGENT_SESSION_ID'),
                               **({'todo': todo} if todo is not None else {})}, stream)
                os.replace(stream.name, record)
                log_sent(now, text, record)
                if keys:
                    rollout.received(keys)
                if focus_keys is not None:
                    focus_received(focus_keys)
                return True, f"sent to proxy at {now.astimezone():%H:%M}{' on the retry' if attempt == 2 else ''}{note}"
            if attempt == 1:
                sleep(RETRY_AFTER)
        return False, 'not sent, twice: ' + ((result.stderr or result.stdout or '').strip()[:200] or 'no output')


def lint(lint_script, file, state=None):
    """Run the configured Node brief lint and, when state is configured, check PR asks against Review order.

    The brief comes from a UTF-8 file or stdin. Preserve the Node script's nonzero exit; return 1 for an untracked
    ask and 2 when the check cannot run.
    """
    script, node = Path(expand_config_path(lint_script)) if lint_script else None, shutil.which('node')
    problem = None
    if not script:
        problem = 'ai.briefLint is not set in dev_config.json'
    elif not script.is_file():
        problem = f'{script} does not exist'
    elif not node:
        problem = 'node is not on PATH'
    if problem:
        terminal.emit_error(f"can't run the brief lint: {problem}")
        return 2
    try:
        stdin = {'input': sys.stdin.buffer.read()} if state and not file else {}
        status = subprocess.run([node, str(script), *([file] if file else [])], check=False, **stdin).returncode
        if status:
            return status
        if state:
            text = Path(file).read_text(encoding='utf-8-sig') if file else stdin['input'].decode('utf-8-sig')
            findings = _order_findings(text, Path(expand_config_path(state)))
            if findings:
                print('\n'.join(findings))
                return 1
    except (OSError, ValueError) as error:
        terminal.emit_error(f"can't run the brief lint: {error}")
        return 2
    terminal.emit_ok('The brief follows the rules the lint checks')
    return 0


# At the PC, an update shows as a toast under Windows PowerShell's app ID, which Windows shows toasts for out of the
# box; a toast writes nothing into any session, so it starts no turn.
TOAST_APP = r'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'


TOAST = """$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{app}')
if ([int]$notifier.Setting -ne 0) {{ [Console]::Error.Write("toasts are $($notifier.Setting)"); exit 3 }}
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml([IO.File]::ReadAllText('{xml}', [Text.Encoding]::UTF8))
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
$toast.Tag = 'status'
$toast.Group = 'team'
$notifier.Show($toast)
"""


def show_at_pc(text, run=subprocess.run):
    """Show `text` at the PC as a silent toast that replaces the last update's; clicking it opens the full text.
    Returns the completed process: nonzero when it can't show (not Windows, or toasts are off for `TOAST_APP`)."""
    if os.name != 'nt':
        return subprocess.CompletedProcess([], 1, '', 'toasts need Windows')
    folder = session_runtime.state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    full, xml = folder / 'update-latest.txt', folder / 'update-latest.xml'
    full.write_text(text, encoding='utf-8')
    title, _, body = text.strip().partition('\n')
    lines = f'<text>{html.escape(title)}</text>' + (f'<text>{html.escape(body.strip())}</text>' if body.strip() else '')
    xml.write_text(f'<toast activationType="protocol" launch="{html.escape(full.as_uri())}"><visual>'
                   f'<binding template="ToastGeneric">{lines}</binding></visual><audio silent="true"/></toast>',
                   encoding='utf-8')
    script = TOAST.format(app=TOAST_APP, xml=str(xml).replace("'", "''"))
    return run(['powershell.exe', '-NoProfile', '-NonInteractive', '-EncodedCommand',
                base64.b64encode(script.encode('utf-16-le')).decode('ascii')], capture_output=True, text=True,
               errors='replace', timeout=60, check=False, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def at_pc_first(github, session, text):
    """`Hourly.send`'s transport while the user is at the PC: the toast, or the relay's chat when it can't show,
    including when PowerShell times out or a file can't be written."""
    try:
        shown = show_at_pc(text)
    except (OSError, subprocess.SubprocessError) as error:
        shown = subprocess.CompletedProcess([], 1, '', str(error))
    return shown if shown.returncode == 0 else app.send_message(github, session, text)


UPDATE_USAGE = ('usage: ai status-update add "<text>": one plain line for the user, sent within 5 minutes while '
                'they are active, such as ai status-update add "PR 123 merged"')


def updates_path():
    return session_runtime.state_dir() / 'updates.jsonl'


def updates():
    """(time, text) for each line `ai status-update add` recorded; an unreadable line is skipped."""
    found = []
    try:
        lines = updates_path().read_text(encoding='utf-8').splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            entry = json.loads(line)
            found.append((datetime.fromisoformat(entry['at']), str(entry['text'])))
        except (ValueError, KeyError, TypeError):
            continue
    return found


def update(hourly, text, now=None, lead=None):
    """`ai status-update add "<text>"`: one line for the user, in plain words, when something lands, is decided or
    blocks. It must pass the hourly's brief lint, and is recorded stamped from the clock; the heartbeat sends it while
    they are active. With `lead` (a callable giving the lead's live session ID), only that session may
    record."""
    now, text = now or datetime.now(timezone.utc), ' '.join(text.split())
    if text in ('-h', '--help'):
        print(UPDATE_USAGE)
        return 0
    if lead is not None and (not (caller := os.environ.get(commands.SESSION_ENV)) or caller != lead()):
        # Only the lead curates what reaches the user; a teammate sends her the news instead.
        raise ValueError('only the lead records status lines for the user; send her your news instead')
    if not text or text.startswith('-'):
        # An option-like line is a mistyped command, never news for the user.
        raise ValueError(f'ai status-update add records one line for the user; {UPDATE_USAGE}')
    findings = hourly().check(f'- {text}\n')
    if findings:
        print(f'not recorded: the brief lint flags it:\n{findings}')
        return 1
    path = updates_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps({'at': now.isoformat(timespec='seconds'), 'text': text}) + '\n')
    print(f'recorded at {clock(now)}; it goes to the user within 5 minutes while they are active')
    return 0


def focus(built, state, now, lead=None):
    """`ai status-update focus [on|off]`: whether the statuses lead with `ai.statusFocus`'s lines, and why; on or off
    records the lead's choice (the lead's session only), which its member being on the user's call also turns on."""
    if not built.focus.get('command'):
        print('no ai.statusFocus command is configured, so the statuses never focus')
        return 1 if state else 0
    if state:
        if lead is not None and (not (caller := os.environ.get(commands.SESSION_ENV)) or caller != lead()):
            raise ValueError('only the lead turns focus on or off')
        session_runtime.save_state(FOCUS, {'on': state == 'on', 'at': now.isoformat(timespec='seconds')})
    why = built.focused(now)
    print(f'focus is on: {why}' if why else 'focus is off')
    return 0


def _rollout(args, built, now):
    """`ai status-update rollout start|done|list`; a verdict must pass the brief lint, since it goes to the user."""
    if args.verb == 'start':
        return rollout.start(args.member, args.run, built.roster, now)
    if args.verb == 'done':
        verdict = ' '.join(' '.join(args.verdict).split())
        findings = built.check(f'- {verdict}\n')
        if findings:
            print(f'not recorded: the brief lint flags the verdict:\n{findings}')
            return 1
        return rollout.done(args.build, verdict, now)
    shown = built.rollout_lines(now)
    print('\n'.join(shown) if shown else 'no Prod rollout lines')
    return 0


def status_update(arguments, hourly, lead=None, run_lint=None, now=None):
    """`ai status-update add|list|send|lint`: the lines in the user's 5- and 45-minute updates. `hourly()` gives the
    `Hourly` that drafts and sends them, `lead()` the lead's live session (only it adds), and
    `run_lint(file)` runs the brief lint."""
    parser = argparse.ArgumentParser(prog='ai status-update', description="The lines in the user's 5- and 45-minute "
                                                                          'updates.')
    actions = parser.add_subparsers(dest='action', required=True)
    adding = actions.add_parser('add', help='Record one plain line for the user, sent within 5 minutes while they '
                                            "are active (the lead's session only)")
    adding.add_argument('text', nargs='+', help='The line, in plain words')
    actions.add_parser('list', help="Print today's lines, whether each went out, and the 45-minute draft")
    sending = actions.add_parser('send', help='Send the 45-minute status now, linted and recorded')
    sending.add_argument('--file', metavar='FILE', help="Send this text instead of the draft; it opens like the "
                                                        "draft, with the time")
    linting = actions.add_parser('lint', help="Check a brief for the user against the brief lint's rules")
    linting.add_argument('file', nargs='?', help='The brief as UTF-8 text; stdin without it')
    focusing = actions.add_parser('focus', help="Show whether the statuses lead with ai.statusFocus's lines and why; "
                                                "on or off turns that on or off (the lead's session only)")
    focusing.add_argument('state', nargs='?', choices=('on', 'off'))
    rolling = actions.add_parser('rollout',
                                 help='Start, end or list the live Prod rollout lines that open every update')
    verbs = rolling.add_subparsers(dest='verb', required=True)
    starting = verbs.add_parser('start', help="Show a member's rollout run in every update until its verdict")
    starting.add_argument('member', help="The owner's roster ID")
    starting.add_argument('run', help="The run's link, "
                                      'https://dev.azure.com/<org>/<project>/_build/results?buildId=<id>')
    ending = verbs.add_parser('done', help='Record the verdict, shown in place of the live line until the user '
                                           'receives it')
    ending.add_argument('build', type=int, help='The run (build) ID')
    ending.add_argument('verdict', nargs='+', help='The verdict, in plain words')
    verbs.add_parser('list', help='Print the rollout lines as the next update shows them')
    args = parser.parse_args(list(arguments))
    now = now or datetime.now(timezone.utc)
    if args.action == 'rollout':
        return _rollout(args, hourly(), now)
    if args.action == 'add':
        return update(hourly, ' '.join(args.text), now, lead)
    if args.action == 'lint':
        return run_lint(args.file)
    if args.action == 'focus':
        return focus(hourly(), args.state, now, lead)
    if args.action == 'send':
        text = Path(args.file).read_text(encoding='utf-8-sig') if args.file else None
        sent, detail = hourly().send(now, text)
        print(detail)
        return 0 if sent else 1
    last = last_sent(session_runtime.state_dir() / 'update-sent.json')
    today = [(at, text) for at, text in updates() if at.astimezone().date() == now.astimezone().date()]
    for at, text in today:
        print(f"{clock(at)}  {'sent' if last and at <= last else 'queued'}  {text}")
    if not today:
        print('no lines today')
    print('\n45-minute draft:\n' + hourly().draft(now), end='')
    return 0

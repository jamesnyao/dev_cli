"""The user's hourly update, delivered every hour without depending on one session being up.

`Hourly.draft` builds it from what landed since the last update (the team's PRs merged since then, and the team
ledger's `Done` entries; a merge is reported as merged, never as rolled out), a pointer to any newer entries in today's
team log, the user's to-do (`ai blocked todo`), the P0-P2 items in the work list, and then the team ledger's P0 and P1
items. `Hourly.send` lints it with the brief lint (`ai.briefLint`), sends it to proxy's chat through the app, tries
once more after 30 seconds, and records the send. When the full draft fails the lint it sends a short summary instead,
so an update always goes out. The work monitor calls `Hourly.send` itself on any run where `due` finds no update
recorded in the last 45 minutes, unless the state file says the team is at EOD.

`ai status-update` (`status_update`) records the lines for the user's 5-minute updates (`update`, `updates`), which
the session heartbeat sends while they are active; at the PC an update shows as a toast (`show_at_pc`).
"""

import argparse
import base64
from datetime import datetime, timedelta, timezone
import html
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

from dev_cli.ai import app as app_bridge
from dev_cli.ai import blocked as team_order
from dev_cli.core import user as team_user
from dev_cli.ai import _session_runtime as team_watchdog
from dev_cli.ai import work_monitor as team_tick  # pylint: disable=cyclic-import
from dev_cli.dev import work as work_check

DUE = timedelta(minutes=45)
RETRY_AFTER = 30
ITEM = re.compile(r'^\(([0-2])\) (.+?) - id: [\w-]+ - owner: (\S+)')
ANY_ITEM = re.compile(r'^\(\d+\) ')
ENTRY = re.compile(r'^- (\d{1,2}):(\d{2}) (.*)$')
LEDGER_ITEM = re.compile(r'^- .* - id: ([\w-]+)')
LEDGER_IN_PROGRESS = re.compile(r'^- \(P([01])\) (.+?) - id: \S+(?: - owner: (\S+))?')
LEDGER_DETAIL = re.compile(r'^\s+- (.*)$')
LEDGER_DONE = re.compile(r'^\s+- Done (\d{2}-\d{2}) (\d{1,2}:\d[\dx]) \(([^)]+)\): (.*)$')
CLOSED = re.compile(r'^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})')
AT_EOD = re.compile(r'^State: EOD\b', re.MULTILINE)
# An item line's owner marker, after its dash, which counting and trimming skip.
MARKED = re.compile(r'^(\s*- )\S+ (?=Item |Done |Merged:|P\d)')
# Every hourly opens with this: a message sent through the app's command line carries no sender, so the chat that
# relays to the user tells the update from the user's own words by it.
OPENING = team_watchdog.HOURLY_OPENING


def record_path():
    return team_watchdog.state_dir() / 'hourly.json'


def last_sent(path=None):
    """When an hourly update was last sent, or None."""
    try:
        return datetime.fromisoformat(json.loads(Path(path or record_path()).read_text(encoding='utf-8'))['sent'])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def due(now, path=None):
    sent = last_sent(path)
    return sent is None or now - sent >= DUE


def _link_prs(text, link):
    def one(match):
        url = team_order.URL.search(link(match[0]) or '')
        return f'[{match[0]}]({url[1]})' if url else match[0]
    return team_order.PR_ID.sub(one, text)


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
    for org, project in sorted({parsed[:2] for parsed in (dev._parse_ado_remote(entry.get('remoteUrl', ''))  # pylint: disable=protected-access
                                                          for entry in dev.load_config().get('repos', [])) if parsed}):
        org_url = f'https://dev.azure.com/{org}'
        records = dev._ado_list_pages(f'{org_url}/{project}/_apis/git/pullrequests', {  # pylint: disable=protected-access
            'searchCriteria.creatorId': dev._authenticated_ado_user(org_url),  # pylint: disable=protected-access
            'searchCriteria.status': 'completed', 'searchCriteria.queryTimeRangeType': 'closed',
            'searchCriteria.minTime': since.isoformat(), 'api-version': dev.ADO_API_VERSION}, 'pullRequestId')
        for record in records:
            closed = CLOSED.match(str(record.get('closedDate') or ''))
            if closed and datetime.fromisoformat(closed[1] + '+00:00') > since:
                found.append(str(record['pullRequestId']))
    return found


def receipts(done, merged, new_entries, link, marks=None):
    """The update's landed lines: each ledger Done entry, after its owner's marker, then each merged PR no Done entry
    names (so neither is counted twice), then a pointer to newer log entries."""
    named = {pr_id for _, text, _ in done for pr_id in team_order.PR_ID.findall(text)}
    lines = [f'- {team_order.owner_marker(owner, marks)}Done ({item}): {_link_prs(text, link)}'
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
        found.append(f'- {team_order.owner_marker(owner, marks)}P{priority} {title} ({owner}): '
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
        found.append(f'- {team_order.owner_marker(owner, marks)}P{priority} {title} ({owner}): '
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
            return title[:index].rstrip() if title.startswith(f'({team_user.name()}', index) else title
    return title


STAMP = re.compile(r'\b(\d{4}-\d\d-\d\d \d\d:\d\d)\b')
# A bare 24-hour clock time, such as the ledger's "21:20", not one already written with AM or PM.
CLOCK_TIME = re.compile(r'(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)(?![\d:]|\s?[AP]M)')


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


class Hourly:  # pylint: disable=too-many-instance-attributes
    """The hourly update from the configured team log folder, state file, work list, brief lint and proxy's chat."""

    def __init__(self, config, dev):
        ai = config.get('ai', {})
        expand = dev.expand_config_path
        self.dev, self.logs = dev, Path(expand((ai.get('teamReport') or {}).get('logs', '')))
        self.state = Path(expand((ai.get('teamTick') or {}).get('state', '')))
        self.lint = expand(ai['briefLint']) if ai.get('briefLint') else None
        self.session = ((ai.get('team') or {}).get('cloud') or {}).get('session')
        lists = work_check.configured(config.get('workLists') or {}, expand)
        self.work = next((path for path, kind in lists.items() if kind == 'work'), None)
        self.ledger = next((path for path, kind in lists.items() if kind == 'ledger'), None)
        self.marks = team_order.markers(ai.get('team'))

    def at_eod(self):
        try:
            return bool(AT_EOD.search(self.state.read_text(encoding='utf-8-sig')))
        except OSError:
            return False

    def _read(self, path):
        try:
            return Path(path).read_text(encoding='utf-8-sig')
        except (OSError, TypeError):
            return ''

    def parts(self, now):
        """(landed lines, to-do lines, work lines, since) as of `now`."""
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
        _, section, _ = team_order._split(self._read(self.state))  # pylint: disable=protected-access
        read_pr = team_order._pr_reader(self.dev)  # pylint: disable=protected-access
        todo, _ = team_order.todo(section, self.dev.pr_link, 3, read_pr,
                                  team_order.publish_hold(self.work, self.dev),
                                  team_order.presence_reader(self.dev, read_pr), self.marks)
        todo = [_first_sentence(line) if _unmarked(line).lstrip().startswith('- Item') else line for line in todo]
        work = work_items(self._read(self.work), self.dev.pr_link, self.marks)
        team = ledger_items(self._read(self.ledger), self.dev.pr_link, self.marks)
        if team:
            work = [*(work or ['- none']), 'Team:', *team]
        return done, todo, work, since

    def draft(self, now):
        done, todo, work, since = self.parts(now)
        return '\n'.join([f'{OPENING} {clock(now)}.', '', f'Merged and done since {clock(since)}:',
                          *(done or ['- nothing new']), '', 'Your to-do:', *todo, '', 'P0 and P1 work:',
                          *(work or ['- none'])]) + '\n'

    def summary(self, now):
        done, todo, work, since = self.parts(now)
        waiting = sum(1 for line in todo if _unmarked(line).lstrip().startswith('- Item'))
        landed = sum(1 for line in done if _unmarked(line).startswith(('- Done', '- Merged:')))
        goals = sum(1 for line in work if _unmarked(line).startswith(('- P0', '- P1')))
        return (f'{OPENING} {clock(now)}: {landed} merged or done since {clock(since)}, {waiting} items '
                f'on your to-do, {goals} P0 and P1 items in progress. The lead has the details.\n')

    def check(self, text, run=subprocess.run):
        """The brief lint's findings for `text`, empty when it passes; raises ValueError when it can't run."""
        node = shutil.which('node')
        if not self.lint or not Path(self.lint).is_file() or not node:
            raise ValueError("can't run the brief lint: set ai.briefLint to an existing script and install node")
        result = run([node, self.lint], input=text, capture_output=True, text=True, encoding='utf-8', check=False)
        if result.returncode not in (0, 1):
            raise ValueError((result.stderr or result.stdout).strip() or f'the brief lint exited {result.returncode}')
        return result.stdout.strip() if result.returncode else ''

    def send(self, now, text=None, *, send=app_bridge.send_message, sleep=time.sleep, path=None):
        """(sent, detail): send `text` (default: the draft, or the summary when the draft fails the lint) to proxy's
        chat, once more after RETRY_AFTER seconds if that fails, and record it."""
        if not self.session:
            return False, 'no proxy chat: set ai.team.cloud.session'
        note, drafted = '', text is None
        if not drafted and not text.startswith(OPENING):
            return False, f'not sent: an hourly opens with "{OPENING}" and the time, so the relay knows it'
        text = self.draft(now) if drafted else text
        findings = self.check(text)
        if findings and not drafted:
            return False, f'not sent: the brief lint flags it:\n{findings}'
        if findings:
            text, note = self.summary(now), ' (the summary: the full draft failed the brief lint)'
            if self.check(text):
                return False, 'not sent: even the summary fails the brief lint'
        github = app_bridge.github_command()
        for attempt in (1, 2):
            result = send(github, self.session, text)
            if result.returncode == 0:
                record = Path(path or record_path())
                record.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=record.parent, delete=False) as stream:
                    json.dump({'sent': now.isoformat(timespec='seconds'),
                               'by': os.environ.get('COPILOT_AGENT_SESSION_ID')}, stream)
                os.replace(stream.name, record)
                return True, f"sent to proxy at {now.astimezone():%H:%M}{' on the retry' if attempt == 2 else ''}{note}"
            if attempt == 1:
                sleep(RETRY_AFTER)
        return False, 'not sent, twice: ' + ((result.stderr or result.stdout or '').strip()[:200] or 'no output')


def lint(lint_script, file, dev):
    """`ai status-update lint [file]`: run the brief lint `ai.briefLint` names, a node script, on a brief for the user
    (the file, or stdin). The script prints each finding and exits 1 when there is any. A lint that can't run exits
    2 and says why, never a pass."""
    script, node = Path(dev.expand_config_path(lint_script)) if lint_script else None, shutil.which('node')
    problem = None
    if not script:
        problem = 'ai.briefLint is not set in dev_config.json'
    elif not script.is_file():
        problem = f'{script} does not exist'
    elif not node:
        problem = 'node is not on PATH'
    if problem:
        dev.emit_error(f"can't run the brief lint: {problem}")
        return 2
    status = subprocess.run([node, str(script), *([file] if file else [])], check=False).returncode
    if status == 0:
        dev.emit_ok('The brief follows the rules the lint checks')
    return status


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
    folder = team_watchdog.state_dir()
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


def _at_pc_first(github, session, text):
    """`Hourly.send`'s transport while the user is at the PC: the toast, or the relay's chat when it can't show,
    including when PowerShell times out or a file can't be written."""
    try:
        shown = show_at_pc(text)
    except (OSError, subprocess.SubprocessError) as error:
        shown = subprocess.CompletedProcess([], 1, '', str(error))
    return shown if shown.returncode == 0 else app_bridge.send_message(github, session, text)


UPDATE_USAGE = ('usage: ai status-update add "<text>": one plain line for the user, sent within 5 minutes while '
                'they are active, such as ai status-update add "PR 123 merged"')


def updates_path():
    return team_watchdog.state_dir() / 'updates.jsonl'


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
    if lead is not None and (not (caller := os.environ.get(team_tick.RUNNER_ENV)) or caller != lead()):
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


def status_update(arguments, hourly, lead=None, run_lint=None, now=None):
    """`ai status-update add|list|send|lint`: the lines in the user's 5- and 45-minute updates. `hourly()` gives the
    `team_hourly.Hourly` that drafts and sends them, `lead()` the lead's live session (only it adds), and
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
    args = parser.parse_args(list(arguments))
    now = now or datetime.now(timezone.utc)
    if args.action == 'add':
        return update(hourly, ' '.join(args.text), now, lead)
    if args.action == 'lint':
        return run_lint(args.file)
    if args.action == 'send':
        text = Path(args.file).read_text(encoding='utf-8-sig') if args.file else None
        sent, detail = hourly().send(now, text)
        print(detail)
        return 0 if sent else 1
    last = last_sent(team_watchdog.state_dir() / 'update-sent.json')
    today = [(at, text) for at, text in updates() if at.astimezone().date() == now.astimezone().date()]
    for at, text in today:
        print(f"{clock(at)}  {'sent' if last and at <= last else 'queued'}  {text}")
    if not today:
        print('no lines today')
    print('\n45-minute draft:\n' + hourly().draft(now), end='')
    return 0

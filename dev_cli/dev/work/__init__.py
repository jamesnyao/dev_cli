"""Check work lists and synchronize work.txt's active view from WIP headers."""

import argparse
from collections import Counter
from datetime import date, datetime, timedelta, timezone
import difflib
from itertools import groupby, takewhile
from pathlib import Path
import re
import tempfile
import urllib.parse
import urllib.request

from dev_cli.core import user
from dev_cli.core import ado_client
from dev_cli.core.config import expand_config_path
from dev_cli.dev import ado
from dev_cli.dev import pr as dev_pr
from dev_cli.core import dev_config
from dev_cli.core import terminal

FORMATS = ('work', 'ledger')
WORK_HEADINGS = ('Work In Progress', 'Work Done since')
LEDGER_HEADINGS = ('In Progress', 'Published, closeout pending', 'Backlog', 'Done')
OWNED_SECTIONS = ('In Progress', 'Published, closeout pending')
RANKED_SECTIONS = ('In Progress', 'Backlog')
LEDGER_PRIORITY = re.compile(r'^\(P[0-3]\) ')
KEBAB = re.compile(r'^[a-z0-9]+(?:-[a-z0-9]+)*$')
ENTRY_ID = re.compile(r' - id: (\S+)')
URL = re.compile(r'https?://')
LONG_NUMBER = re.compile(r'(?<![\w.-])\d{7,}(?![\w.-])')
PRIORITY = re.compile(r'^\((\d+)\) (.+)$')
OWNER_FIELD = re.compile(r' - owner: \S')
WORK_OWNER = re.compile(r' - owner: (\S+)')
COVERAGE_HEADING = re.compile(r'^#{2,3} (?:.*\S )?review coverage\b.*$', re.MULTILINE | re.IGNORECASE)
HANDED_OFF = re.compile(r'\bhanded to \w+ for (?:\w+ )?final look', re.IGNORECASE)
LEDGER_ENTRY = re.compile(r'^- (.+?) - id: (\S+)(?: - owner: (\S.*))?$')
TRACKING_HEADING = 'Work tracking'
TRACKING_FIELDS = ('Priority', 'Owner', 'State', 'Impact')
TRACKING_STATES = ('active', 'waiting', 'review', 'shipped', 'closed', 'backlog')
# An effort's origin: fix-squad when the researcher's proactive discovery started it, team-found when another
# teammate found it, requested otherwise.
TRACKING_KINDS = ('fix-squad', 'team-found', 'requested')


def waits_field():
    """The field of an active WIP naming the PRs that sit with the user while its other work goes on: `<user> waits`,
    with `user`'s name."""
    return f'{user.name()} waits'


def forms():
    """Each tracking field's accepted form, printed with its errors."""
    return {'Priority': 'P0|P1|P2|P3', 'Owner': '<first name>', 'State': '|'.join(TRACKING_STATES),
            'Impact': '<what changed, with an observed number> or unproven ...', 'Area': '<area>',
            'Waiting on': '<who> since <yyyy-mm-dd HH:MM>', 'Kind': '|'.join(TRACKING_KINDS),
            'Merged': '<wip-id>[, <wip-id>]', waits_field(): '<PR ID>[, <PR ID>] since <yyyy-mm-dd HH:MM>',
            'In flight': 'run <id>|any run of <definition> after <yyyy-mm-dd HH:MM>[; ...]'}


IN_FLIGHT_ITEM = re.compile(r'run (\d+)|any run of (\d+) after (\d{4}-\d{2}-\d{2} \d{2}:\d{2})')


def since_fields():
    """Fields whose value ends in ` since <time>`; `dev work header` adds the time when it's left out."""
    return ('Waiting on', waits_field())


# ADO resolves a Bug when its PR completes, and it stays Resolved through the rollout until the closeout
# completes it, so a Closed one while its effort still waits on the rollout was completed early.
ROLLOUT_STATE = 'resolved'
WAITING_ON = re.compile(r'^(\S.*?) since (\d{4}-\d{2}-\d{2} \d{2}:\d{2})$')
LEDGER_WAITING_ON = re.compile(r'^\s+- Waiting on: (.*)$')
OWN_WAITING_ON = re.compile(r'^- Waiting on: (.*)$', re.MULTILINE)
# A status line the generated view writes (`_status`), which only an in-flight entry has.
VIEW_STATUS = re.compile(r'^\s+- (?:active|in review|shipped; closeout pending|'
                         r'waiting on \S.* since \d{4}-\d{2}-\d{2} \d{2}:\d{2})\s*$')
DONE_HEADING = re.compile(r'^# Work Done since[^\r\n]*', re.MULTILINE)
# Every "Work items and PRs" section, including a prefixed one that a consolidated WIP keeps.
PR_SECTION = re.compile(r'^#{3,5} (?:[^\n]* )?[Ww]ork items and PRs[ \t]*\n(.*?)(?=^#{1,6} |\Z)',
                        re.MULTILINE | re.DOTALL)
ADO_PR_LINK = re.compile(r'https://(?:dev\.azure\.com/([^/\s]+)/'
                         r'|([a-z0-9-]+)\.visualstudio\.com/(?:DefaultCollection/)?)'
                         r'([^/\s]+)/_git/([^/\s]+)/pullrequests?/(\d+)\b', re.IGNORECASE)
REVIEW_LINK = re.compile(r'https?://[^\s<>()\]]+')


class Report:
    """Collects `<file>:<line>: <rule> <message>` findings."""

    def __init__(self):
        self.lines = []

    def add(self, path, line, rule, message):
        self.lines.append(f'{path}:{line}: {rule} {message}' if line else f'{path}: {rule} {message}')


def _check_ids(report, path, entries, resolves):
    """Rules shared by both lists: kebab-case IDs, each once, and each with its document when `resolves` is given."""
    seen = set()
    for number, entry_id in entries:
        if not KEBAB.match(entry_id):
            report.add(path, number, 'ID', f"id {entry_id!r} is not kebab-case")
        if entry_id in seen:
            report.add(path, number, 'ONE', f"id {entry_id} appears more than once")
        seen.add(entry_id)
        if resolves and not resolves(entry_id):
            report.add(path, number, 'DOC', f"id {entry_id} has no wip/wip-{entry_id}.md")


def _check_headings(report, path, headings, allowed, title_allowed):
    """Headings must be the allowed sections in order; a leading title is optional where the format has one."""
    if title_allowed and headings and not any(headings[0][1].startswith(name) for name in allowed):
        headings = headings[1:]
    expected = iter(allowed)
    for number, text in headings:
        if not any(text.startswith(name) for name in expected):
            report.add(path, number, 'HEADING', f"unexpected heading {text!r}; want {', '.join(allowed)} in order")
            return


def check_work(report, path):
    """`work.txt`: priority entries with an id and an owner, a Backlog bucket, and no links; returns its ids."""
    lines = path.read_text(encoding='utf-8-sig').splitlines()
    headings, entries, section, backlog = [], [], None, False
    for number, line in enumerate(lines, 1):
        if line.startswith('# '):
            headings.append((number, line[2:].strip()))
            section = 'done' if line[2:].startswith(WORK_HEADINGS[1]) else 'active'
            continue
        if URL.search(line) or LONG_NUMBER.search(line):
            report.add(path, number, 'LINK', 'links and PR, item, or build numbers belong in the WIP')
        if section == 'done' and line.strip() and not line[0].isspace():
            impact = line.partition('Impact:')[2].split(' - id: ', 1)[0].strip()
            if not _has_impact(impact):
                report.add(path, number, 'IMPACT', 'Work Done needs Impact: with an observed number or unproven')
        found = ENTRY_ID.search(line)
        priority = PRIORITY.match(line)
        if section == 'active' and priority:
            backlog = priority.group(2).strip() == 'Backlog'
            if not backlog and not found:
                report.add(path, number, 'ENTRY', 'entry needs "(N) <title> - id: <id> - owner: <name>"')
            elif not backlog and not OWNER_FIELD.search(line):
                report.add(path, number, 'OWNER', 'Work In Progress entries need "- owner: <name>"')
        elif section == 'active' and line.strip() and not line.startswith(' '):
            if line[:1].isspace():
                report.add(path, number, 'ENTRY', f'indent with spaces, not U+{ord(line[0]):04X}')
            else:
                report.add(path, number, 'ENTRY',
                           'expected "(N) <title> - id: <id> - owner: <name>" or an indented line')
        if found and section:
            entries.append((number, found.group(1)))
    _check_headings(report, path, headings, WORK_HEADINGS, title_allowed=False)
    folder = path.parent
    _check_ids(report, path, entries, lambda entry_id: (folder / 'wip' / f'wip-{entry_id}.md').is_file()
               or (folder / f'{entry_id}.md').is_file())
    return {entry_id for _, entry_id in entries}


def check_ledger(report, path):
    """The team ledger: owned one-line entries whose indented lines carry the status; no WIPs and no links."""
    lines = path.read_text(encoding='utf-8-sig').splitlines()
    headings, entries, section = [], [], None
    for number, line in enumerate(lines, 1):
        if line.startswith('# '):
            headings.append((number, line[2:].strip()))
            section = next((name for name in LEDGER_HEADINGS if line[2:].startswith(name)), None)
            continue
        if URL.search(line):
            report.add(path, number, 'LINK', 'the ledger keeps no links')
        waiting = LEDGER_WAITING_ON.match(line)
        if waiting:
            if section != 'In Progress':
                report.add(path, number, 'WAITING', 'Waiting on belongs only under In Progress entries')
            try:
                waiting_since(waiting.group(1).strip())
            except ValueError as error:
                report.add(path, number, 'WAITING', str(error))
        if section is None or not line.startswith('- '):
            continue
        entry = LEDGER_ENTRY.match(line)
        if not entry:
            report.add(path, number, 'ENTRY', 'entry needs "- <title> - id: <id> - owner: <name>"')
            continue
        if section in OWNED_SECTIONS and not entry.group(3):
            report.add(path, number, 'OWNER', f'{section} entries need "- owner: <name>"')
        if section in RANKED_SECTIONS and not LEDGER_PRIORITY.match(entry.group(1)):
            report.add(path, number, 'PRIORITY', f'{section} entries need "- (P0|P1|P2|P3) <title>"')
        entries.append((number, entry.group(2)))
    _check_headings(report, path, headings, LEDGER_HEADINGS, title_allowed=True)
    _check_ids(report, path, entries, None)


def ledger_waiting(path):
    """The IDs of a ledger's In Progress entries that carry a `- Waiting on:` detail line; none if it can't be read."""
    try:
        lines = Path(path).read_text(encoding='utf-8-sig').splitlines()
    except (OSError, UnicodeDecodeError):
        return set()
    waiting, in_progress, entry_id = set(), False, None
    for line in lines:
        if line.startswith('# '):
            in_progress, entry_id = line[2:].startswith('In Progress'), None
        elif entry := LEDGER_ENTRY.match(line):
            entry_id = entry.group(2)
        elif not line.startswith(' '):
            entry_id = None
        elif entry_id and in_progress and LEDGER_WAITING_ON.match(line):
            waiting.add(entry_id)
    return waiting


def coverage_sections(text):
    """(start, end) of each Review coverage section, up to the next heading at its level or higher, so nested
    subsections (such as an author's handoff) stay inside it."""
    sections = []
    for heading in COVERAGE_HEADING.finditer(text):
        level = len(heading.group(0)) - len(heading.group(0).lstrip('#'))
        following = re.search(rf'^#{{1,{level}}} ', text[heading.end():], re.MULTILINE)
        sections.append((heading.start(), heading.end() + following.start() if following else len(text)))
    return sections


def table_cells(line):
    """A markdown table row's cells, stripped. As on GitHub, a pipe escaped as `\\|`, inside code too, stays in its
    cell, as a pipe."""
    text = line.strip()
    text = text[1:] if text.startswith('|') else text
    text = text[:-1] if text.endswith('|') and not text.endswith('\\|') else text
    return [cell.strip().replace('\\|', '|') for cell in UNESCAPED_PIPE.split(text)]


def unreviewed_coverage(section):
    """Whether a Review coverage section's first table is missing, has no rows, has a row narrower or wider than its
    header, or has a verdict that does not start with Pass or N/A: the Verdict column's cell when the header has one
    (one row per review), else every check cell after the first column (one row per box)."""
    lines = section.splitlines()
    first = next((index for index, line in enumerate(lines) if line.startswith('|')), len(lines))
    table = takewhile(lambda line: line.startswith('|'), lines[first:])
    rows = [[cell.lstrip('*_` ').casefold() for cell in table_cells(line)] for line in table]
    body = [cells for cells in rows[1:] if not all(set(cell) <= set('-: ') for cell in cells)]
    if not body:
        return True
    verdict = rows[0].index('verdict') if 'verdict' in rows[0] else None
    return any(len(cells) != len(rows[0]) or any(not cell.startswith(('pass', 'n/a'))
                                                 for cell in ([cells[verdict]] if verdict is not None else cells[1:]))
               for cells in body)


QUOTED_SHA = re.compile(r'`([0-9a-f]{7,40})`')
BARE_SHA = re.compile(r'\b((?=[0-9]*[a-f])[0-9a-f]{7,40})\b')  # with a letter, so a number like a PR ID isn't one
CELL_PIN = re.compile(r'@ `?([0-9a-f]{7,40})')  # a per-box cell's "Pass (Name @ `sha`)"
CELL_REVIEWER = re.compile(r'\(([^@()]+?) @')
CELL_VERDICT = re.compile(r'[\W_]*([A-Za-z][A-Za-z/]*)')
NAMED_PR = re.compile(r'\bPR !?(\d+)\b')
OTHER_PR = 0  # `pr_coverage`'s mark for a row that names no PR and pins none of the PR's commits: another PR's
UNESCAPED_PIPE = re.compile(r'(?<!\\)\|')


def _malformed(row, names, place, titled):
    """A row whose cell count isn't its header's, as a row that never passes, named by its first cell; it is for the
    PRs that cell names, else those its heading names, else it is left to `pr_coverage`, where it stays this PR's."""
    named = frozenset(int(number) for number in NAMED_PR.findall(row[0])) or titled
    return row[0] or '?', None, f'Malformed: {len(row)} cells for {len(names)} columns at {place}', named, None


def _table_rows(table, heading, places):
    """`coverage_rows` for one parsed table under `heading`, its lines at `places`; a row naming no PR takes the PRs
    the heading names, and a row whose cell count isn't its header's is reported (`_malformed`), never dropped."""
    names = [cell.strip('*_ ').casefold() for cell in table[0]]
    body = [(row, place) for row, place in zip(table[1:], places[1:])
            if not all(set(cell) <= set('-: ') for cell in row)]
    titled = frozenset(int(number) for number in NAMED_PR.findall(heading))
    titled = titled if len(titled) == 1 else frozenset()  # a heading naming several PRs says no row is any one's
    malformed = [_malformed(row, names, place, titled) for row, place in body if len(row) != len(names)]
    body = [row for row, _ in body if len(row) == len(names)]

    def said(cell):
        return (CELL_VERDICT.match(cell) or [None, cell])[1]
    if 'verdict' not in names:
        cells = (cell for row in body for cell in row[1:])
        return list(dict.fromkeys(((who[1].strip() if (who := CELL_REVIEWER.search(cell)) else '?'),
                                   (pin[1] if (pin := CELL_PIN.search(cell)) else None), said(cell), titled,
                                   None) for cell in cells)) + malformed
    at = {key: names.index(key) for key in ('verdict', 'reviewer') if key in names}
    if (head_at := next((index for index, name in enumerate(names) if name.startswith('head')), None)) is not None:
        at['head'] = head_at  # "Head" or "Head SHA"
    rows = []
    for row in body:
        who = f"{row[0]} ({row[at['reviewer']]})" if at.get('reviewer', 0) else row[0]
        head = row[at['head']] if 'head' in at else ''
        pin = (QUOTED_SHA.search(head) or BARE_SHA.search(head)) if head else CELL_PIN.search(' '.join(row))
        # Only the Review and Head cells say whose row it is; findings may cite other PRs.
        named = frozenset(int(number) for number in NAMED_PR.findall(f'{row[0]} {head}')) or titled
        rows.append((who, pin[1] if pin else None, said(row[at['verdict']]), named, row[0]))
    return rows + malformed


def coverage_rows(section, where=None):
    """[(reviewer, head or None, verdict, the PR IDs the row is for, its review or None)] from a Review coverage
    section's tables: its first, and each later one, in a subsection too, with a Verdict column. A table with a Verdict
    column gives one per row (with its Reviewer and Head columns when present; a head is the first quoted commit, else
    the first bare one; the review is its first cell), else one per distinct reviewer, pin, and verdict among the
    per-box cells ("Pass (Name @ `sha`)"), with no review. A row is for the PRs its Review or Head cell names, else
    those its table's nearest heading names; one naming none is left to `pr_coverage`. Cells split as `table_cells`
    does; a row whose cell count isn't its header's reads as a Malformed verdict at its place: `where`, (the file's
    name, the section's first line number in it), else its line in the section."""
    lines, rows, heading, index = section.splitlines(), [], '', 0
    first = next((number for number, line in enumerate(lines) if line.startswith('|')), None)
    while index < len(lines):
        if lines[index].startswith('#'):
            heading = lines[index]
        if not lines[index].startswith('|'):
            index += 1
            continue
        block = list(takewhile(lambda line: line.startswith('|'), lines[index:]))
        table = [table_cells(line) for line in block]
        if index == first or 'verdict' in [cell.strip('*_ ').casefold() for cell in table[0]]:
            places = [f'{where[0]}:{where[1] + index + offset}' if where else f'section line {index + offset + 1}'
                      for offset in range(len(block))]
            rows += _table_rows(table, heading, places)
        index += len(block)
    return rows


def pr_coverage(pr_id, commits, lists=None):
    """(WIP entry, `coverage_rows`) of the Review coverage section for PR `pr_id` among the WIPs that aren't closed and
    link it, in the work lists `lists` ({path: format}; default the configured `workLists`): one whose heading names
    the PR first, then one whose table pins one of its commits (`commits`), innermost first; None when none does. A
    row that names no PR and passes (Pass or N/A) but pins none of the PR's commits is another PR's (`OTHER_PR`), as in
    a WIP that owns several PRs; one that doesn't pass stays this PR's, so it still blocks. A WIP that links the PR but
    whose tracking header can't be read comes first as an Unreadable row naming its file and the error, which never
    passes, so the PR isn't ready and the WIP is never silently left out."""
    if lists is None:
        lists = configured(dev_config.load_config().get('workLists') or {}, expand_config_path)
    best, found, unreadable = (0, 0), None, []
    for path, kind in lists.items():
        for entry, wip, _ in wip_paths(path) if kind == 'work' else ():
            text = wip.read_text(encoding='utf-8-sig')
            try:
                linked = {link[3] for link in linked_prs(text)}
            except ValueError:
                continue
            if pr_id not in linked:
                continue
            try:
                header = tracking_header(text)
            except ValueError as error:
                unreadable.append((entry, (wip.name, None, f"Unreadable: its tracking header can't be read ({error})",
                                           frozenset(), None)))
                continue
            if (header or {}).get('State') == 'closed':
                continue
            for start, end in coverage_sections(text):
                rows = coverage_rows(text[start:end], (wip.name, text.count('\n', 0, start) + 1))
                pinned = any(commit.startswith(row[1].lower()) for row in rows if row[1] for commit in commits)
                score = (2 * (str(pr_id) in text[start:end].splitlines()[0]) + pinned, start - end)
                if score[0] and score > best:
                    best, found = score, (entry, rows)
    if found is None and not unreadable:
        return None
    entry, rows = found or (unreadable[0][0], [])
    marked = [(*row[:3], frozenset({OTHER_PR}), row[4])
              if not row[3] and row[1] and row[2].casefold().startswith(('pass', 'n/a'))
              and not any(commit.startswith(row[1].lower()) for commit in commits) else row
              for row in rows]
    return entry, [row for _, row in unreadable] + marked


def _check_coverage(report, path, text):
    """At final-look handoff, the coverage table in the handoff's own section, the innermost when they nest (or the
    WIP's only one), must pass."""
    sections = coverage_sections(text)
    for handoff in HANDED_OFF.finditer(text):
        owning = [section for section in sections if section[0] <= handoff.start() < section[1]]
        if not owning and len(sections) == 1:
            owning = sections
        if not owning and len(sections) > 1:
            report.add(path, 0, 'COVERAGE', 'handed off for the final look outside any PR\'s review coverage '
                                            'section; put the handoff line in its coverage section')
        elif not owning or unreviewed_coverage(text[slice(*max(owning))]):
            report.add(path, 0, 'COVERAGE', 'handed off for the final look, but Review coverage is missing, '
                                            'short a cell, or not all Pass or N/A')
        else:
            continue
        return


def _wip_sections(text):
    return re.split(r'^## ', text, flags=re.MULTILINE)[1:]


def _has_impact(value):
    return bool(re.match(r'^unproven\b', value) or re.search(r'\d', value))


def iso_date(value, field):
    try:
        day = date.fromisoformat(value)
        if day.isoformat() != value or day > date.today():
            raise ValueError('date outside the permitted range')
    except ValueError as error:
        raise ValueError(f'{field} must be a non-future YYYY-MM-DD date') from error
    return day


def waiting_since(value, field='Waiting on'):
    """The local time in a `<who> since <yyyy-mm-dd HH:MM>` value, which must not be in the future."""
    match = WAITING_ON.fullmatch(value)
    try:
        since = datetime.strptime(match.group(2), '%Y-%m-%d %H:%M') if match else None
    except ValueError:
        since = None
    if since is None:
        raise ValueError(f'{field} must be "{forms().get(field, "<who> since <yyyy-mm-dd HH:MM>")}", not "{value}"')
    if since > datetime.now():
        raise ValueError(f'{field} time must not be in the future')
    return since


def _form(field):
    return f'`- {field}: {forms()[field]}`'


def _in_flight(value):
    """Validate an `In flight` value: `;`-separated `run <id>` or `any run of <definition> after <yyyy-mm-dd HH:MM>`
    items, each a real time; the keepalive polls them, and treats a value it can't parse as unseen."""
    for item in value.split(';'):
        match = IN_FLIGHT_ITEM.fullmatch(item.strip())
        try:
            if match and match[3]:
                datetime.strptime(match[3], '%Y-%m-%d %H:%M')
        except ValueError:
            match = None
        if not match:
            raise ValueError(f'Work tracking In flight must be "{forms()["In flight"]}", not "{value}"')


def _fields(section, name, required, optional=()):
    fields = {}
    known = (*required, *optional)
    for line in section.splitlines()[1:]:
        if not line.strip():
            continue
        key, separator, value = line.removeprefix('- ').partition(': ')
        if not line.startswith('- ') or not separator or key not in known or not value.strip():
            raise ValueError(f'{name} accepts only nonempty `- Field: value` lines, with Field one of '
                             f"{', '.join(known)}; not `{line.strip()}`")
        if key in fields:
            raise ValueError(f'{name} has duplicate {key}; keep one'
                             + (f' {_form(key)} line' if key in forms() else ''))
        fields[key] = value.strip()
    missing = [key for key in required if key not in fields]
    if missing:
        raise ValueError(f"{name} lacks {', '.join(missing)}")
    return fields


def awaits_rollout(header):
    """Whether a tracking header says the change waits on its rollout: State shipped, or waiting on `rollout (...)`."""
    return bool(header) and (header.get('State') == 'shipped' or (
        header.get('State') == 'waiting' and header.get('Waiting on', '').startswith('rollout')))


def rollout_waits(work_path):
    """{entry: header} for each WIP beside `work_path` (`wip_paths`) whose header waits on its rollout. A WIP it can't
    read is left out; `dev work check` reports it."""
    waits = {}
    for entry_id, wip, _ in wip_paths(work_path):
        try:
            header = tracking_header(wip.read_text(encoding='utf-8-sig'))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if awaits_rollout(header):
            waits[entry_id] = header
    return waits


def tracking_header(text):
    sections = _wip_sections(text)
    if not sections or sections[0].partition('\n')[0].strip() != TRACKING_HEADING:
        return None
    title = text.splitlines()[0].removeprefix('# ').strip()
    if not text.startswith('# ') or not title:
        raise ValueError('Work tracking needs a document title')
    fields = _fields(sections[0], TRACKING_HEADING, ('State', 'Impact'),
                     ('Priority', 'Owner', 'Area', 'Waiting on', 'Kind', 'Merged', waits_field(), 'In flight'))
    if fields['State'] not in TRACKING_STATES:
        raise ValueError(f"Work tracking State must be one of {', '.join(TRACKING_STATES)}; accepted: {_form('State')}")
    # A backlog idea may be unprioritized and unassigned. A closed record needs no Priority, and no Owner when its
    # Area says where it belongs; legacy closeouts recorded neither. Everything else names both.
    optional = {'backlog': {'Priority', 'Owner'},
                'closed': {'Priority'} | ({'Owner'} if 'Area' in fields else set())}.get(fields['State'], set())
    missing = [key for key in TRACKING_FIELDS if key not in fields and key not in optional]
    if missing:
        raise ValueError(f"Work tracking lacks {', '.join(missing)}; add {', '.join(map(_form, missing))}")
    if 'Kind' in fields and fields['Kind'] not in TRACKING_KINDS:
        raise ValueError(f"Work tracking Kind must be one of {', '.join(TRACKING_KINDS)}; accepted: {_form('Kind')}")
    if 'Merged' in fields and not all(KEBAB.fullmatch(part.strip()) for part in fields['Merged'].split(',')):
        raise ValueError(f"Work tracking Merged must list WIP IDs separated by commas; accepted: {_form('Merged')}")
    if 'Priority' in fields and fields['Priority'] not in ('P0', 'P1', 'P2', 'P3'):
        raise ValueError(f"Work tracking Priority must be P0, P1, P2, or P3; accepted: {_form('Priority')}")
    if (fields['State'] == 'waiting') != ('Waiting on' in fields):
        raise ValueError('Work tracking needs Waiting on exactly when State is waiting; accepted: `- State: waiting` '
                         f"with {_form('Waiting on')}, or another State without it")
    if 'Waiting on' in fields:
        waiting_since(fields['Waiting on'])
    if 'In flight' in fields:
        _in_flight(fields['In flight'])
    waits = waits_field()
    if waits in fields:
        if fields['State'] not in ('active', 'review'):
            raise ValueError(f'Work tracking {waits} belongs to an active or review WIP; a waiting one uses '
                             f"{_form('Waiting on')}")
        waiting_since(fields[waits], waits)
        if not all(pr_id.isdigit() for pr_id in user_waits(fields)):
            raise ValueError(f"Work tracking {waits} must be \"{forms()[waits]}\"")
    if not _has_impact(fields['Impact']):
        raise ValueError(f"Work tracking Impact needs an observed number or unproven; accepted: {_form('Impact')}")
    for value in (title, fields.get('Owner', '')):
        if URL.search(value) or LONG_NUMBER.search(value) or ' - id: ' in value or ' - owner: ' in value:
            raise ValueError('Work tracking title and owner must be plain text suitable for work.txt')
    return {'Title': title, **fields}


def nested_waiting(text):
    """A headerless (nested) WIP's own `- Waiting on: <who> since <time>` line, else None; one is allowed."""
    found = OWN_WAITING_ON.findall(text)
    if len(found) > 1:
        raise ValueError('a WIP without a tracking header takes at most one "- Waiting on:" line')
    if found:
        waiting_since(found[0].strip())
    return found[0].strip() if found else None


def wip_paths(work_path):
    """Each WIP beside `work_path` as (entry ID, path, folder): `wip/wip-<id>.md`, with folder None, or a milestone
    kept in its parent's folder, `wip/<parent>/wip-<id>.md`, with folder the parent's ID, which nests it under that
    parent as a `Nested under <parent>` line would. Review documents are left out."""
    root = Path(work_path).parent / 'wip'
    for path in sorted([*root.glob('wip-*.md'), *root.glob('*/wip-*.md')]):
        if '-review-' not in path.name:
            yield path.stem[len('wip-'):], path, None if path.parent == root else path.parent.name


def user_waits(header):
    """The PR IDs an active WIP's `- <user> waits:` line says sit with the user while the rest of its work goes on."""
    if not header or waits_field() not in header:
        return []
    return [pr_id.strip() for pr_id in header[waits_field()].rpartition(' since ')[0].split(',')]


def _merged(header):
    """The IDs of the efforts a tracking header records as merged into its own."""
    return [part.strip() for part in header.get('Merged', '').split(',')] if header and 'Merged' in header else []


def _milestones(text):
    """The achieved `- ` bullets of the WIP's optional `## Milestones` section, in authored order."""
    sections = [section for section in _wip_sections(text) if section.partition('\n')[0].strip() == 'Milestones']
    if len(sections) > 1:
        raise ValueError('WIP has more than one Milestones section')
    bullets = [line[2:].strip() for line in sections[0].splitlines()[1:] if line.startswith('- ')] if sections else []
    for bullet in bullets:
        if not bullet or URL.search(bullet) or LONG_NUMBER.search(bullet) or ' - id: ' in bullet:
            raise ValueError('Milestones bullets must be nonempty plain text suitable for work.txt')
    return bullets


def _status(header):
    """The generated status bullet, from the checked State and Waiting on fields only."""
    if header['State'] == 'waiting':
        return f"waiting on {header['Waiting on']}"
    return {'active': 'active', 'review': 'in review', 'shipped': 'shipped; closeout pending'}[header['State']]


def _closeout(text):
    header = tracking_header(text)
    if not header or header['State'] != 'closed':
        return None
    sections = [section for section in _wip_sections(text) if section.partition('\n')[0].strip() == 'Closeout']
    if len(sections) != 1:
        raise ValueError('Closed document needs exactly one Closeout section')
    fields = _fields(sections[0], 'Closeout', ('Closed', 'Outcome'))
    closed = iso_date(fields['Closed'], 'Closeout Closed')
    for value in (fields['Outcome'], header['Impact']):
        if URL.search(value) or LONG_NUMBER.search(value) or ' - id: ' in value or 'Impact:' in value:
            raise ValueError('Closeout Outcome and Impact must be plain text suitable for work.txt')
    return {**header, 'Closed': closed, 'Outcome': fields['Outcome']}


def _read_closeouts(report, work_path, wip_ids):
    closeouts = {}
    for path in sorted(work_path.parent.glob('*.md')):
        if not KEBAB.fullmatch(path.stem):
            continue
        try:
            record = _closeout(path.read_text(encoding='utf-8-sig'))
            if record:
                if path.stem in wip_ids:
                    raise ValueError('promoted closeout still has a WIP; not an authoritative Done record')
                closeouts[path.stem] = record
        except (OSError, ValueError) as error:
            report.add(path, 0, 'CLOSEOUT', str(error))
    return closeouts


def linked_prs(text):
    body = ''.join(section.group(1) for section in PR_SECTION.finditer(text))
    if not body:
        return []
    definitions = dict(re.findall(r'^\[([^]\n]+)\]:[ \t]*(\S+)', text, re.MULTILINE))

    def resolve(match):
        label = match[1]
        if label not in definitions:
            raise ValueError(f'unresolved link [{label}] in Work items and PRs')
        return definitions[label]

    body = re.sub(r'\[[^]\n]*\]\[([^]\n]+)\]', resolve, body)
    return list(dict.fromkeys((org or legacy, project, repo, int(pr_id))
                              for org, legacy, project, repo, pr_id in ADO_PR_LINK.findall(body)))


def _check_closeout_age(report, path, text, fetch_pr):
    try:
        links = linked_prs(text)
        merged_dates = []
        for org, project, repo, pr_id in links:
            pr = fetch_pr(*(urllib.parse.unquote(part) for part in (org, project, repo)), pr_id)
            if (not isinstance(pr, dict) or pr.get('pullRequestId') != pr_id
                    or pr.get('status') not in ('active', 'abandoned', 'completed')):
                raise ValueError(f'could not verify PR {pr_id}')
            if pr['status'] == 'active':
                return
            if pr['status'] == 'abandoned':
                continue
            closed = pr.get('closedDate')
            if not isinstance(closed, str):
                raise ValueError(f'PR {pr_id} has no verified close date')
            merged = datetime.fromisoformat(closed.replace('Z', '+00:00'))
            if merged.tzinfo is None:
                raise ValueError(f'PR {pr_id} has no timezone for its close date')
            merged_dates.append(merged)
    except (OSError, ValueError) as error:
        report.add(path, 0, 'CLOSEOUT', f'could not verify merged-PR age: {error}')
        return
    if merged_dates and max(merged_dates) < datetime.now(timezone.utc) - timedelta(days=7):
        report.add(path, 0, 'CLOSEOUT', 'all non-abandoned listed PRs merged over seven days ago; closeout is pending')


def check_wip(report, path, text=None):
    """Check the design opening after any tracking header and the coverage at final-look handoff.
    """
    if text is None:
        text = path.read_text(encoding='utf-8-sig')
    _check_coverage(report, path, text)
    sections = _wip_sections(text)
    if sections and sections[0].partition('\n')[0].strip() == TRACKING_HEADING:
        sections = sections[1:]
    if not sections or not sections[0].startswith('Design and goals'):
        report.add(path, 0, 'OPENING', 'the first section must be "## Design and goals"')
        return
    opening = sections[0].casefold()
    missing = [part for part in ('problem statement', 'brief description') if part not in opening]
    if not re.search(r'^### invariants\s*$', opening, flags=re.MULTILINE):
        missing.append('### Invariants')
    if missing:
        report.add(path, 0, 'OPENING', f"Design and goals lacks {', '.join(missing)}")


def _read_wip_headers(report, work_path, *, validate=False, fetch_pr=None, milestones=None):
    """Valid tracking headers by entry ID, and every WIP's (ID, path). Given a `milestones` dict, also fill it with
    each in-flight WIP's Milestones bullets; a WIP whose bullets are invalid is reported and left out."""
    headers, ids = {}, []
    for path in sorted((work_path.parent / 'wip').glob('wip-*.md')):
        if '-review-' in path.name:
            continue
        entry_id = path.stem[len('wip-'):]
        ids.append((entry_id, path))
        try:
            text = path.read_text(encoding='utf-8-sig')
        except (OSError, UnicodeDecodeError) as error:
            report.add(path, 0, 'HEADER', f'could not read WIP: {error}')
            continue
        if validate:
            check_wip(report, path, text)
        try:
            header = tracking_header(text)
            if not header and validate:
                nested_waiting(text)
        except ValueError as error:
            report.add(path, 0, 'HEADER', str(error))
            continue
        if header and milestones is not None and header['State'] not in ('backlog', 'closed'):
            try:
                milestones[entry_id] = _milestones(text)
            except ValueError as error:
                report.add(path, 0, 'HEADER', str(error))
                continue
        if header:
            if KEBAB.fullmatch(entry_id):
                headers[entry_id] = header
                if fetch_pr and header['State'] == 'shipped':
                    _check_closeout_age(report, path, text, fetch_pr)
            else:
                report.add(path, 0, 'HEADER', 'tracked WIP file name must have a kebab-case ID')
    return headers, ids


def _work_parts(text):
    lines = text.splitlines(keepends=True)
    headings = [i for i, line in enumerate(lines) if line.startswith('# ')]
    if (len(headings) != 2 or headings[0] != 0
            or not lines[0].startswith('# Work In Progress')
            or not lines[headings[1]].startswith('# Work Done since')):
        raise ValueError('work.txt needs exactly Work In Progress and Work Done since headings')
    end = headings[1]
    starts = [i for i in range(1, end) if lines[i] and not lines[i][0].isspace()]
    for i, start in enumerate(starts):
        is_priority = PRIORITY.match(lines[start].rstrip('\r\n'))
        if is_priority and is_priority.group(2).strip() == 'Backlog':
            end, starts = start, starts[:i]
            break
    prefix = ''.join(lines[:starts[0] if starts else end])
    blocks = [(i + 1, ''.join(lines[i:j])) for i, j in zip(starts, [*starts[1:], end])]
    return prefix, blocks, ''.join(lines[end:])


def _render_work_entry(entry_id, header, newline, body='', milestones=None):
    """An In Progress entry. Given `milestones` (the generated view), its body is those bullets and the status."""
    if milestones is not None:
        body = ''.join(f'  - {line}{newline}' for line in [*milestones, _status(header)]) + newline
    title, owner, state = (header[field] for field in ('Title', 'Owner', 'State'))
    return (f"({header['Priority'][1]}) {title} - id: {entry_id} - owner: {owner}{newline}"
            + (body or f'  - {state}{newline}{newline}'))


def _without_view_status(rest):
    """A Backlog row's indented lines without the in-flight status the generated view gave it."""
    return ''.join(line for line in rest.splitlines(keepends=True) if not VIEW_STATUS.match(line.rstrip('\r\n')))


def _render_backlog_row(entry_id, header, newline, rest=''):
    return f"  - {header['Title']} - id: {entry_id}{newline}{rest}"


def _backlog_parts(tail):
    """Split what follows the in-flight rows into the Backlog heading, its rows (a `  - ` line plus any deeper
    lines), and the rest, from the first line that isn't indented."""
    lines = tail.splitlines(keepends=True)
    heading = PRIORITY.match(lines[0].rstrip('\r\n')) if lines else None
    if not heading or heading.group(2).strip() != 'Backlog':
        return '', [], tail
    rows, end = [], 1
    while end < len(lines) and lines[end].startswith(' '):
        if lines[end].startswith('  - ') or not rows:
            rows.append(lines[end])
        else:
            rows[-1] += lines[end]
        end += 1
    return lines[0], rows, ''.join(lines[end:])


def _priority_order(rows):
    result = []
    for entries, group in groupby(rows, key=lambda row: row[0] is not None):
        result.extend(sorted(group, key=lambda row: row[0]) if entries else group)
    return result


def _preserve_work_body(body):
    state_line = body.strip()
    return bool(state_line) and state_line not in {f'- {state}' for state in TRACKING_STATES}


def _project_work(report, path, text, headers, *, syncing=False, milestones=None):
    """Project the headers into work.txt's In Progress and Backlog rows. Given `milestones` (the generated view),
    a matched entry's body is replaced rather than kept."""
    def bullets(entry_id):
        return None if milestones is None else milestones.get(entry_id, [])

    prefix, blocks, tail = _work_parts(text)
    backlog_heading, backlog_rows, rest = _backlog_parts(tail)
    newline = '\r\n' if prefix.endswith('\r\n') else '\n'
    counts = Counter(ENTRY_ID.findall(text))
    merged_into = {merged: entry_id for entry_id, header in headers.items() for merged in _merged(header)}
    rows, backlog, moved = [], [], []
    generated = False

    def merged_away(entry_id, block, number):
        """Whether a row with no WIP of its own belongs to an effort another WIP records as merged into it."""
        if (entry_id in headers or entry_id not in merged_into
                or counts[entry_id] != 1 or len(ENTRY_ID.findall(block)) != 1):
            return False
        if not syncing:
            report.add(path, number, 'VIEW', f'{entry_id} was merged into {merged_into[entry_id]}; run dev work sync')
        return True

    for number, block in blocks:
        first = block.splitlines()[0]
        priority = PRIORITY.match(first)
        entry = ENTRY_ID.search(first)
        entry_id = entry.group(1) if entry else None
        header = headers.get(entry_id)
        if merged_away(entry_id, block, number):
            generated = True
        elif (header and priority and header['State'] == 'backlog'
                and counts[entry_id] == 1 and len(ENTRY_ID.findall(block)) == 1):
            if not syncing:
                report.add(path, number, 'VIEW', f'{entry_id} is backlog in its WIP header; run dev work sync')
            body = block.partition('\n')[2]
            # Its milestones come along, indented under the Backlog row so later syncs keep them with it.
            kept = ''.join(f'  {line}' for line in body.splitlines(keepends=True) if line.strip())
            kept = _without_view_status(kept) if milestones is not None else kept
            moved.append(_render_backlog_row(entry_id, header, newline, kept if _preserve_work_body(body) else ''))
            generated = True
        elif (header and priority and header['State'] != 'closed'
                and counts[entry_id] == 1 and len(ENTRY_ID.findall(block)) == 1):
            body = block.partition('\n')[2]
            rendered = _render_work_entry(entry_id, header, newline, body if _preserve_work_body(body) else '',
                                          bullets(entry_id))
            if not syncing and rendered.strip() != block.strip():
                report.add(path, number, 'VIEW', f'{entry_id} differs from its WIP header; run dev work sync')
            rows.append((int(header['Priority'][1]), rendered))
            generated = True
        else:
            if syncing or header:
                report.add(path, number, 'RETAINED',
                           'legacy, duplicate, grouped, or closed entry kept unchanged')
            rows.append((int(priority.group(1)) if priority else None, block))
    for row in backlog_rows:
        entry = ENTRY_ID.search(row.splitlines()[0])
        entry_id = entry.group(1) if entry else None
        header = headers.get(entry_id)
        if merged_away(entry_id, row, 0):
            generated = True
            continue
        # A Backlog row's WIP is projected here while it says backlog; once it turns in-flight, the row moves up.
        if header and header['State'] == 'backlog':
            if counts[entry_id] == 1 and len(ENTRY_ID.findall(row)) == 1:
                notes = row.partition('\n')[2]
                rendered = _render_backlog_row(entry_id, header, newline,
                                               _without_view_status(notes) if milestones is not None else notes)
                if not syncing and rendered != row:
                    report.add(path, 0, 'VIEW', f'{entry_id} differs from its WIP header; run dev work sync')
                backlog.append(rendered)
                generated = True
                continue
            report.add(path, 0, 'RETAINED', 'legacy, duplicate, grouped, or closed entry kept unchanged')
        elif header and header['State'] != 'closed' and counts[entry_id] == 1 and len(ENTRY_ID.findall(row)) == 1:
            if not syncing:
                report.add(path, 0, 'VIEW', f"{entry_id} is {header['State']} in its WIP header but sits in Backlog; "
                                            'run dev work sync')
            # Its notes come along, one level shallower, as the entry's body.
            notes = ''.join(line[2:] if line.startswith('  ') else line
                            for line in row.splitlines(keepends=True)[1:] if line.strip())
            body = notes + newline if _preserve_work_body(notes) else ''
            rows.append((int(header['Priority'][1]), _render_work_entry(entry_id, header, newline, body,
                                                                        bullets(entry_id))))
            generated = True
            continue
        backlog.append(row)
    for entry_id, header in sorted(headers.items()):
        if not counts[entry_id] and header['State'] != 'closed':
            if not syncing:
                report.add(path, 0, 'VIEW', f'{entry_id} is missing from work.txt; run dev work sync')
            if header['State'] == 'backlog':
                moved.append(_render_backlog_row(entry_id, header, newline))
            else:
                rows.append((int(header['Priority'][1]), _render_work_entry(
                    entry_id, header, newline, milestones=bullets(entry_id))))
            generated = True
    if not generated:
        return text
    ordered = _priority_order(rows)
    if not syncing and ordered != rows:
        report.add(path, 0, 'VIEW', 'active rows are out of priority order; run dev work sync')
    backlog += moved
    if backlog and not backlog_heading:
        backlog_heading, rest = f'(4) Backlog{newline}', newline + rest
    return prefix + ''.join(block for _, block in ordered) + backlog_heading + ''.join(backlog) + rest


def _connect_date(heading):
    value = heading.rpartition(' ')[2]
    today = date.today()
    if re.fullmatch(r'\d{2}-\d{2}', value):
        month, day = map(int, value.split('-'))
        for year in range(today.year, today.year - 5, -1):
            try:
                candidate = date(year, month, day)
            except ValueError:
                continue
            if candidate <= today:
                return candidate
        raise ValueError('Work Done heading has no valid connect date')
    result = date.fromisoformat(value)
    if result.isoformat() != value or result > today:
        raise ValueError('Work Done heading needs a non-future connect date')
    return result


def _generated_body(body):
    """Whether an In Progress entry's body is the generated view's: milestone bullets ending in a status line."""
    lines = [line.strip().removeprefix('- ') for line in body.splitlines() if line.strip()]
    return not lines or lines[-1] in ('active', 'in review', 'shipped; closeout pending') or \
        lines[-1].startswith('waiting on ')


def _project_done(report, path, text, closeouts, generated=False):
    """Project each closeout record into a dated Done line, moving its In Progress entry or Backlog row there. An
    entry with hand-written notes is kept: in the generated view (`generated`) that is a body without the view's
    status line, otherwise any body beyond a state line, and a Backlog row with continuation lines."""
    if not closeouts:
        return text
    prefix, blocks, tail = _work_parts(text)
    heading = DONE_HEADING.search(tail)
    if not heading:
        raise ValueError('work.txt has no Work Done heading')
    backlog_heading, backlog, backlog_rest = _backlog_parts(tail[:heading.start()])
    connect = _connect_date(heading.group())
    snapshot = path.parent / 'work' / f'work_{connect:%Y_%m_%d}.txt'
    archived = set()
    if snapshot.exists():
        history = snapshot.read_text(encoding='utf-8-sig')
        begin = DONE_HEADING.search(history)
        if begin:
            archived = set(ENTRY_ID.findall(history[begin.end():]))
    newline = '\r\n' if prefix.endswith('\r\n') else '\n'
    counts = Counter(ENTRY_ID.findall(text))
    rows = tail[heading.end():].splitlines(keepends=True)
    for entry_id, record in sorted(closeouts.items(), key=lambda pair: (pair[1]['Closed'], pair[0])):
        done = [i for i, row in enumerate(rows) if ENTRY_ID.findall(row) == [entry_id]]
        # An existing Done line is always the record's view, legacy or earlier rows included; only a new line waits
        # for the current connect period.
        if not done and (record['Closed'] < connect or entry_id in archived):
            continue
        rendered = (f"{record['Closed']} {record['Outcome']} Impact: {record['Impact']}"
                    f" - id: {entry_id}{newline}")
        active = [i for i, (_, block) in enumerate(blocks)
                  if ENTRY_ID.findall(block.splitlines()[0]) == [entry_id]]
        parked = [i for i, row in enumerate(backlog) if ENTRY_ID.findall(row) == [entry_id]]
        if counts[entry_id] > 1 or counts[entry_id] != len(active) + len(done) + len(parked):
            report.add(path, 0, 'RETAINED', f'{entry_id} has duplicate or nested tracking; closeout not projected')
            continue
        if done:
            rows[done[0]] = rendered
            continue
        if active:
            block = blocks[active[0]][1]
            body = block.partition('\n')[2]
            notes = not _generated_body(body) if generated else _preserve_work_body(body)
            if not PRIORITY.match(block.splitlines()[0]) or len(ENTRY_ID.findall(block)) != 1 or notes:
                report.add(path, 0, 'RETAINED', f'{entry_id} has active notes; closeout not projected')
                continue
            del blocks[active[0]]
        if parked:
            if not generated and backlog[parked[0]].count('\n') > 1:
                report.add(path, 0, 'RETAINED', f'{entry_id} has Backlog notes; closeout not projected')
                continue
            del backlog[parked[0]]
        if not rows:
            rows.append(newline * 2)
        elif not rows[-1].endswith('\n'):
            rows[-1] += newline
        rows.append(rendered)
    return (prefix + ''.join(block for _, block in blocks) + backlog_heading + ''.join(backlog) + backlog_rest
            + tail[heading.start():heading.end()] + ''.join(rows))


def _revise(report, path, text, generated):
    milestones = {} if generated else None
    headers, wips = _read_wip_headers(report, path, milestones=milestones)
    closeouts = _read_closeouts(report, path, {entry_id for entry_id, _ in wips})
    return _project_work(report, path, _project_done(report, path, text, closeouts, generated), headers,
                         syncing=True, milestones=milestones)


def _preview(report, path):
    """Print the generated view's diff against work.txt without writing; fail if projecting it again changes it."""
    text = path.read_bytes().decode('utf-8-sig')
    revised = _revise(report, path, text, True)
    if _revise(Report(), path, revised, True) != revised:
        report.add(path, 0, 'VIEW', 'a second projection of the generated view changes it; not stable')
        return
    diff = difflib.unified_diff(text.splitlines(), revised.splitlines(), f'{path} (current)', f'{path} (generated)',
                                lineterm='')
    print('\n'.join(diff) or f'No changes: {path}')


def _sync_work(report, path, board_check=None, generated=False):
    original = path.read_bytes()
    text = original.decode('utf-8-sig')
    if board_check:
        report.lines.extend(board_check(path, text))
    revised = _revise(report, path, text, generated)
    if revised == text:
        return False
    _replace(path, original, revised, 'sync')
    return True


def _replace(path, original, revised, action):
    """Atomically write `revised` over `path`, unless it changed since it was read as `original`."""
    encoding = 'utf-8-sig' if original.startswith(b'\xef\xbb\xbf') else 'utf-8'
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(revised.encode(encoding))
        if path.read_bytes() != original:
            raise ValueError(f'{path} changed during {action}; not written')
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _wip_path(lists, wip):
    """The WIP file `wip` names: its path, or its ID under `wip\\` beside the configured work list."""
    path = Path(wip)
    if path.suffix == '.md' and path.is_file():
        return path
    works = [Path(work) for work, kind in lists.items() if kind == 'work']
    if len(works) != 1:
        raise ValueError('Name the WIP by its path, or configure exactly one work list to find it by its ID')
    path = works[0].parent / 'wip' / f"wip-{wip.removeprefix('wip-').removesuffix('.md')}.md"
    if not path.is_file():
        raise ValueError(f'No WIP at {path}')
    return path


def set_header(path, changes, now=None):
    """Set each `Field=value` of `changes` in the WIP's tracking header, in place (an empty value removes the field,
    and a field set once loses any duplicate lines), check the result, and write it. A `Waiting on` or `<user> waits`
    value without ` since <time>` gets the current time, and a State other than waiting drops Waiting on. Returns notes
    on what it filled in or dropped; raises ValueError, writing nothing, when the result isn't a valid header."""
    now = now or datetime.now()
    wanted, notes = {}, []
    for change in changes:
        field, separator, value = change.partition('=')
        field, value = field.strip(), ' '.join(value.split())
        if not separator or field not in forms():
            raise ValueError(f"--set takes Field=value, with Field one of {', '.join(forms())}; not {change!r}")
        if field in since_fields() and value and ' since ' not in value:
            value = f'{value} since {now:%Y-%m-%d %H:%M}'
            notes.append(f'{field}: added the time, {value}')
        wanted[field] = value
    original = path.read_bytes()
    text = original.decode('utf-8-sig')
    # Split on LF and keep each line's own CR: a WIP can mix line endings, and the header's lines take its heading's.
    lines = text.split('\n')
    start = next((i for i, line in enumerate(lines) if line.strip() == f'## {TRACKING_HEADING}'), None)
    if start is None:
        raise ValueError(f'{path.name} has no "## {TRACKING_HEADING}" section to set')
    cr = '\r' if lines[start].endswith('\r') else ''
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith('## ')), len(lines))
    current = {field: value for field, _, value in (line[2:].rstrip('\r').partition(': ')
                                                    for line in lines[start + 1:end] if line.startswith('- '))}
    leaving = wanted.get('State', current.get('State')) != 'waiting'
    if leaving and 'Waiting on' in current and 'Waiting on' not in wanted:
        wanted['Waiting on'] = ''
        notes.append(f"Waiting on: dropped ({current['Waiting on']}), since State is not waiting")
    body, placed = [], set()
    for line in lines[start + 1:end]:
        field = line[2:].rstrip('\r').partition(': ')[0] if line.startswith('- ') else None
        if field in wanted:
            if field not in placed and wanted[field]:
                body.append(f'- {field}: {wanted[field]}{cr}')
            placed.add(field)
            continue
        body.append(line)
    last = max((i for i, line in enumerate(body) if line.startswith('- ')), default=0)
    body[last + 1:last + 1] = [f'- {field}: {value}{cr}' for field, value in wanted.items()
                               if field not in placed and value]
    revised = '\n'.join([*lines[:start + 1], *body, *lines[end:]])
    try:
        tracking_header(revised)
    except ValueError as error:
        raise ValueError(f'{path.name} not written: {error}') from error
    _replace(path, original, revised, 'header')
    return notes


def drop(lists, row, reason):
    """Remove the one Backlog row named by its ID or exact title, when it has no WIP, and append the row and
    `reason` to work/dropped.txt beside the list. Returns the row's title and the log's path."""
    paths = [Path(path) for path, kind in lists.items() if kind == 'work']
    if len(paths) != 1:
        raise ValueError('Drop needs exactly one configured work list')
    reason = ' '.join(reason.split())
    if not reason:
        raise ValueError('Drop needs a reason')
    path = paths[0]
    original = path.read_bytes()
    prefix, blocks, tail = _work_parts(original.decode('utf-8-sig'))
    heading, rows, rest = _backlog_parts(tail)

    def names(candidate):
        line = candidate.splitlines()[0]
        entry = ENTRY_ID.search(line)
        return line.strip().removeprefix('- ').partition(' - id: ')[0], entry.group(1) if entry else None

    matches = [i for i, candidate in enumerate(rows) if row.strip() in names(candidate)]
    if len(matches) != 1:
        raise ValueError(f"{len(matches) or 'No'} Backlog rows match {row!r}; name one by its ID or exact title")
    title, entry_id = names(rows[matches[0]])
    if entry_id and (path.parent / 'wip' / f'wip-{entry_id}.md').exists():
        raise ValueError(f'{entry_id} has a WIP: change its header, and dev work sync updates its row')
    del rows[matches[0]]
    _replace(path, original, prefix + ''.join(block for _, block in blocks) + heading + ''.join(rows) + rest, 'drop')
    log = path.parent / 'work' / 'dropped.txt'
    log.parent.mkdir(exist_ok=True)
    with log.open('a', encoding='utf-8') as stream:
        stream.write(f"{datetime.now():%Y-%m-%d %H:%M} {title}{f' - id: {entry_id}' if entry_id else ''}: {reason}\n")
    return title, log


def active_owners(lists):
    """Map each owner's first name, casefolded, to the IDs she owns among active entries: a `work` list's Work In
    Progress entries and a ledger's In Progress and Published entries. Returns that map and the lists it could not
    read, since an owner missing from the map may own an entry in one of those."""
    owners, unread = {}, []
    for path, list_format in lists.items():
        try:
            lines = Path(path).read_text(encoding='utf-8-sig').splitlines()
        except (OSError, UnicodeDecodeError):
            unread.append(path)
            continue
        active = False
        for line in lines:
            if line.startswith('# '):
                sections = (WORK_HEADINGS[0],) if list_format == 'work' else OWNED_SECTIONS
                active = line[2:].startswith(sections)
                continue
            if list_format == 'ledger':
                entry = LEDGER_ENTRY.match(line)
                entry_id, owner = (entry.group(2), entry.group(3)) if entry else (None, None)
            else:
                entry, found = ENTRY_ID.search(line), WORK_OWNER.search(line)
                ranked = PRIORITY.match(line) and entry and found
                entry_id, owner = (entry.group(1), found.group(1)) if ranked else (None, None)
            if active and owner:
                owners.setdefault(owner.split()[0].casefold(), []).append(entry_id)
    return owners, unread


def configured(options, expand):
    """The `workLists` config, a map of list path to format, validated and with each path expanded by `expand`."""
    if not isinstance(options, dict) or not options or any(value not in FORMATS for value in options.values()):
        raise ValueError(f"workLists must map each work list path to one of: {', '.join(FORMATS)}.")
    return {expand(path): list_format for path, list_format in options.items()}


def check(lists, orphans=False, *, fetch_pr=None, join=None, generated=False):
    """Check each configured list, and the WIPs beside each `work` list; return the report's lines.

    `join(report, work_path)`, given for live checks, joins the first work list with ADO. `generated` checks rows
    against the generated view (`workView`).
    """
    report = Report()
    work_paths = []
    for path, list_format in lists.items():
        path = Path(path)
        if not path.is_file():
            report.add(path, 0, 'MISSING', 'work list not found')
            continue
        if list_format == 'ledger':
            check_ledger(report, path)
            continue
        work_paths.append(path)
        ids = check_work(report, path)
        milestones = {} if generated else None
        headers, wips = _read_wip_headers(report, path, validate=True, fetch_pr=fetch_pr, milestones=milestones)
        wip_ids = {entry_id for entry_id, _ in wips}
        for entry_id, wip in wips:
            if orphans and entry_id not in ids:
                report.add(wip, 0, 'ORPHAN', f'no entry in {path.name}')
            for merged in _merged(headers.get(entry_id)):
                if merged in wip_ids:
                    report.add(wip, 0, 'HEADER', f'Merged names {merged}, which still has a WIP; delete that WIP')
        text = path.read_bytes().decode('utf-8-sig')
        # The same closeout parsing and Done projection sync uses, so check never passes what sync rejects.
        _project_done(report, path, text, _read_closeouts(report, path, {entry_id for entry_id, _ in wips}),
                      generated)
        if headers:
            try:
                _project_work(report, path, text, headers, milestones=milestones)
            except ValueError as error:
                report.add(path, 0, 'VIEW', str(error))
    if join and work_paths:
        join(report, work_paths[0])
    return report.lines


def sync(lists, *, board_check=None, generated=False, dry_run=False):
    """Regenerate active work.txt rows from WIP headers; never write a ledger. `dry_run` previews the generated
    view, whatever `generated` is, and writes nothing."""
    report = Report()
    work_paths = [Path(path) for path, list_format in lists.items() if list_format == 'work']
    if not work_paths:
        raise ValueError('No work.txt is configured')
    for path in work_paths:
        if dry_run:
            try:
                _preview(report, path)
            except (OSError, ValueError) as error:
                report.add(path, 0, 'VIEW', f'no preview: {error}')
            continue
        try:
            changed = _sync_work(report, path, board_check, generated)
        except (OSError, ValueError) as error:
            report.add(path, 0, 'VIEW', f'not written: {error}')
            continue
        print(f"{'Synced' if changed else 'Unchanged'}: {path}")
    return report.lines


def _review_rows(work_path, since):
    sources = [work_path]
    for snapshot in sorted((work_path.parent / 'work').glob('work_*.txt'), reverse=True):
        label = snapshot.stem.removeprefix('work_').replace('_', '-')
        try:
            snapshot_date = iso_date(label, snapshot.name)
        except ValueError:
            continue
        if snapshot_date >= since:
            sources.append(snapshot)

    seen = set()
    for source in sources:
        text = source.read_text(encoding='utf-8-sig')
        heading = DONE_HEADING.search(text)
        if not heading:
            continue
        for line in text[heading.end():].splitlines():
            if not line.strip() or line[0].isspace():
                continue
            entry = ENTRY_ID.search(line)
            entry_id = entry.group(1) if entry else None
            key = (entry_id, None) if entry_id else (None, line.strip())
            if key not in seen:
                seen.add(key)
                yield entry_id, line.strip()


def _review_area(record, areas):
    if record.get('Area'):
        return record['Area']
    owners = [owner.strip().casefold() for owner in record['Owner'].split(',')]
    matches = {areas.get(owner) for owner in owners}
    if len(matches) == 1 and None not in matches:
        return matches.pop()
    return 'Area unverified'


def _review_item(root, entry_id, line, since, areas):
    document = root / f'{entry_id}.md' if entry_id and KEBAB.fullmatch(entry_id) else None
    text = document.read_text(encoding='utf-8-sig') if document and document.is_file() else ''
    record = _closeout(text) if text else None
    if record:
        if record['Closed'] < since:
            return None
        summary = f"{record['Closed']} {record['Outcome']} Impact: {record['Impact']}"
        area = _review_area(record, areas)
    else:
        summary = line.partition(' - id: ')[0]
        outcome, _, impact = summary.partition('Impact:')
        summary = f"{outcome.rstrip()} Impact: {impact.strip() if _has_impact(impact.strip()) else 'unproven'}"
        area = 'Closeout date or area unverified'
    links = list(dict.fromkeys(match.rstrip('.,;') for match in REVIEW_LINK.findall(text)))[:3]
    if document and text:
        summary += f' ([closeout notes](../{document.name}))'
    for count, link in enumerate(links, 1):
        summary += f' [Evidence {count}]({link})'
    return area, summary


def _areas(roster):
    """Each member's review area by roster ID and by first name; a record names its owner by first name, which wins
    over a roster ID it collides with (a member renamed in place keeps her ID)."""
    areas = {member.casefold(): spec['area'].strip() for member, spec in roster.items() if 'area' in spec}
    areas.update({spec['name'].casefold(): spec['area'].strip() for spec in roster.values()
                  if 'area' in spec and spec.get('name')})
    return areas


def review(lists, since, roster):
    """Write one review draft without overwriting an existing draft or changing tracking inputs."""
    paths = [Path(path) for path, kind in lists.items() if kind == 'work']
    if len(paths) != 1:
        raise ValueError('Review needs exactly one configured work list')
    areas = _areas(roster)
    groups = {}
    for entry_id, line in _review_rows(paths[0], since):
        item = _review_item(paths[0].parent, entry_id, line, since, areas)
        if item:
            area, summary = item
            groups.setdefault(area, []).append(summary)
    if not groups:
        raise ValueError('No Work Done records found in the selected review window')
    end = date.today()
    lines = [f'# Review draft: {since} to {end}', '',
             'Entries without dated closeout evidence are listed separately for verification.']
    for area, entries in sorted(groups.items()):
        lines.extend(('', f'## {area}', '', *(f'- {entry}' for entry in entries)))
    folder = paths[0].parent / 'reviews'
    folder.mkdir(exist_ok=True)
    path = folder / f'{since}-to-{end}.md'
    with path.open('x', encoding='utf-8', newline='\n') as stream:
        stream.write('\n'.join(lines) + '\n')
    return path


def main(options, arguments, expand, *, fetch_pr=None, roster=None, board_check=None, join=None, view=None):
    """Check work lists or sync work.txt from WIPs using the configured list paths. `view` is `workView`."""
    if view not in (None, 'generated'):
        raise ValueError('workView must be "generated" when set')
    parser = argparse.ArgumentParser(prog='dev work', description='Check work lists and sync the active work view.')
    actions = parser.add_subparsers(dest='action', required=True)
    checking = actions.add_parser('check', help='Report entries and WIPs that break the tracking rules')
    checking.add_argument('--orphans', action='store_true', help='Also report WIPs with no list entry')
    checking.add_argument('--live', action='store_true',
                          help='Also join WIPs and rows with ADO: closeout age, row item states and iterations, '
                               "the Deliverable cohort, and each active PR's listing and work-item link")
    syncing = actions.add_parser('sync', help='Regenerate active work.txt rows from WIP headers without dropping '
                                              'legacy rows')
    syncing.add_argument('--dry-run', action='store_true',
                         help='Print the generated view (Milestones and status) as a diff; write nothing')
    dropping = actions.add_parser('drop', help='Remove a Backlog row that has no WIP, logging why')
    dropping.add_argument('row', help="The row's ID, or its exact title when it has none")
    dropping.add_argument('--reason', required=True, help='Why it goes; logged with the row in work/dropped.txt')
    heading = actions.add_parser('header', help='Set fields in a WIP tracking header, write it only when valid, then '
                                                'run the check')
    heading.add_argument('wip', help="The WIP's ID (wip\\wip-<id>.md beside work.txt) or its path")
    heading.add_argument('--set', action='append', required=True, metavar='FIELD=VALUE',
                         help=f'A field to set; repeat for more. An empty value removes it. Waiting on and '
                              f'{waits_field()} get " since <now>" when they have no time')
    drafting = actions.add_parser('review', help='Write a review draft from current and snapshotted Done rows')
    drafting.add_argument('--since', required=True, metavar='YYYY-MM-DD',
                          help='Include closeouts on or after this date')
    args = parser.parse_args(arguments)
    lists = configured(options, expand)
    if args.action == 'check':
        if args.live and (fetch_pr is None or join is None):
            raise ValueError('Live checks need workBoard ("ORG/PROJECT") in dev_config.json to join with ADO')
        findings = check(lists, args.orphans, fetch_pr=fetch_pr if args.live else None,
                         join=join if args.live else None, generated=view == 'generated')
    elif args.action == 'sync':
        findings = sync(lists, board_check=board_check, generated=view == 'generated', dry_run=args.dry_run)
    elif args.action == 'drop':
        title, log = drop(lists, args.row, args.reason)
        print(f'Dropped: {title} (logged in {log})')
        return 0
    elif args.action == 'header':
        path = _wip_path(lists, args.wip)
        for note in set_header(path, args.set):
            print(note)
        print(f'Wrote: {path}')
        findings = check(lists, generated=view == 'generated')
    else:
        since = iso_date(args.since, '--since')
        print(f'Wrote review draft: {review(lists, since, roster() if roster else {})}')
        return 0
    for finding in findings:
        print(finding)
    print(f"{len(findings)} finding{'s' if len(findings) != 1 else ''}")
    return 1 if findings else 0


def register(subparsers):
    work_parser = subparsers.add_parser('work', help='Check work lists and sync the active work view')
    work_parser.add_argument('work_args', nargs=argparse.REMAINDER,
                             help='check [--orphans] [--live]|sync|review --since YYYY-MM-DD')


def run(args, ai, teammate, work_board, work_join):
    """`dev work`. The dispatcher passes the modules that sit above this package or import it (the AI profile and
    the team roster, and the board and join checks), so the package never imports them itself."""
    try:
        config = dev_config.load_config()
        def roster():
            options = (config.get('ai') or {}).get('team', {})
            profile = ai.profiles_root() / ai.DEFAULT_PROFILE
            agents = [Path.home() / '.copilot' / 'agents', profile / '.github' / 'agents']
            names = {member: alias for alias, member in teammate.aliases(options, agents).items() if alias != member}
            return {member: {**spec, **({'name': names[member]} if member in names else {})}
                    for member, spec in teammate.roster(options).items()}

        board = config.get('workBoard')
        board_check = join = None
        if board is not None:
            identity = config.get('identity') or {}

            def check_board(path, text):
                if not isinstance(identity, dict):
                    raise ValueError('workBoard needs identity.creatorEmail')
                return work_board.check(path, text, board, identity.get('creatorEmail'))

            excluded = work_join.excluded_prs(config.get('workExcludePRs', []))

            def join_board(report, path):
                org, _, project = board.partition('/')
                work_join.check(report, path, org, project, WorkReads(org, project, config.get('workBoardArea')),
                                excluded=excluded)

            board_check, join = check_board, join_board
        return main(config.get('workLists', {}), args.work_args, expand_config_path,
                    fetch_pr=dev_pr.fetch_pr, roster=roster, board_check=board_check, join=join,
                    view=config.get('workView'))
    except (OSError, ValueError) as error:
        terminal.emit_error(f"Work check failed: {error}")
        return 1



class WorkReads:
    """ADO reads for `dev work check --live`'s join; each raises OSError or ValueError instead of partial data."""

    def __init__(self, org, project, area):
        self.org, self.project, self.area = org, project, area
        self.base = f'{ado_client.project_url(org, project)}/_apis'

    def items(self, ids):
        rows, _ = ado.read_work_items(self.org, self.project, list(ids)) if ids else ([], [])
        return {row['id']: row for row in rows}

    def iterations(self):
        """(iteration path, start, finish) for every dated leaf, from the project's iteration tree."""
        tree = ado_client.ado_request('GET', f'{self.base}/wit/classificationnodes/Iterations'
                                             f'?$depth=10&api-version={ado_client.ADO_API_VERSION}')
        if not isinstance(tree, dict) or not tree.get('name'):
            raise ValueError('Invalid iteration tree')
        leaves, pending = [], [(tree, tree['name'])]
        while pending:
            node, path = pending.pop()
            children = node.get('children') or []
            pending.extend((child, f"{path}\\{child['name']}") for child in children)
            dates = node.get('attributes') or {}
            if not children and dates.get('startDate') and dates.get('finishDate'):
                leaves.append((path, date.fromisoformat(dates['startDate'][:10]),
                               date.fromisoformat(dates['finishDate'][:10])))
        return leaves

    def cohort(self):
        """Proposed, Committed and Started Deliverables assigned to the user under the configured area."""
        if not self.area:
            raise ValueError('workBoardArea is not configured')
        area = self.area.replace("'", "''")
        url = f'{self.base}/wit/wiql?api-version={ado_client.ADO_API_VERSION}'
        result = ado_client.ado_request('POST', url, {'query': (
            "SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
            "AND [System.WorkItemType] = 'Deliverable' AND [System.AssignedTo] = @Me "
            f"AND [System.State] IN ('Proposed', 'Committed', 'Started') AND [System.AreaPath] UNDER '{area}'")})
        if not isinstance(result, dict) or not isinstance(result.get('workItems'), list):
            raise ValueError('Invalid WIQL response')
        return [item['id'] for item in result['workItems']]

    def authored_prs(self):
        """The user's active PRs (drafts included) with their linked work item IDs."""
        prs = []
        for _, entry in dev_pr.discover_authored_prs(self.org, self.project):
            pr = dev_pr.fetch_pr(self.org, self.project, entry['repository'], entry['id'], include_work_items=True)
            if not isinstance(pr, dict) or pr.get('pullRequestId') != entry['id']:
                raise OSError(f"could not read PR {entry['id']}")
            prs.append({'id': entry['id'], 'repository': entry['repository'], 'draft': entry['draft'],
                        'workItems': [int(ref['id']) for ref in pr.get('workItemRefs') or []],
                        'base': pr.get('basePullRequestId')})
        return prs

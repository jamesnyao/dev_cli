"""Check work lists (work.txt with its WIPs, and a team ledger) against the tracking rules, without editing them."""

import argparse
from pathlib import Path
import re

FORMATS = ('work', 'ledger')
WORK_HEADINGS = ('Work In Progress', 'Work Done since')
LEDGER_HEADINGS = ('In Progress', 'Published, closeout pending', 'Backlog', 'Done')
OWNED_SECTIONS = ('In Progress', 'Published, closeout pending')
RANKED_SECTIONS = ('In Progress', 'Backlog')
LEDGER_PRIORITY = re.compile(r'^\(P[123]\) ')
KEBAB = re.compile(r'^[a-z0-9]+(?:-[a-z0-9]+)*$')
ENTRY_ID = re.compile(r' - id: (\S+)')
URL = re.compile(r'https?://')
LONG_NUMBER = re.compile(r'(?<![\w.-])\d{7,}(?![\w.-])')
PRIORITY = re.compile(r'^\((\d+)\) (.+)$')
OWNER_FIELD = re.compile(r' - owner: \S')
WORK_OWNER = re.compile(r' - owner: (\S+)')
COVERAGE_HEADING = re.compile(r'^#{2,3} Review coverage\s*$', re.MULTILINE)
HANDED_OFF = re.compile(r'\bhanded to \w+ for (?:\w+ )?final look', re.IGNORECASE)
LEDGER_ENTRY = re.compile(r'^- (.+?) - id: (\S+)(?: - owner: (\S.*))?$')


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
        if section is None or not line.startswith('- '):
            continue
        entry = LEDGER_ENTRY.match(line)
        if not entry:
            report.add(path, number, 'ENTRY', 'entry needs "- <title> - id: <id> - owner: <name>"')
            continue
        if section in OWNED_SECTIONS and not entry.group(3):
            report.add(path, number, 'OWNER', f'{section} entries need "- owner: <name>"')
        if section in RANKED_SECTIONS and not LEDGER_PRIORITY.match(entry.group(1)):
            report.add(path, number, 'PRIORITY', f'{section} entries need "- (P1|P2|P3) <title>"')
        entries.append((number, entry.group(2)))
    _check_headings(report, path, headings, LEDGER_HEADINGS, title_allowed=True)
    _check_ids(report, path, entries, None)


def _unreviewed_coverage(text):
    """Whether the WIP's Review coverage table is missing, has no rows, has a row narrower or wider than its header,
    or has a check cell (any column after the box) that does not start with Pass or N/A."""
    heading = COVERAGE_HEADING.search(text)
    rows = []
    for line in text[heading.end():].splitlines() if heading else []:
        if line.startswith('#'):
            break
        if line.startswith('|'):
            rows.append([cell.strip().lstrip('*_` ').casefold() for cell in line.strip().strip('|').split('|')])
    body = [cells for cells in rows[1:] if not all(set(cell) <= set('-: ') for cell in cells)]
    if not body:
        return True
    return any(len(cells) != len(rows[0]) or any(not cell.startswith(('pass', 'n/a')) for cell in cells[1:])
               for cells in body)


def check_wip(report, path):
    """A WIP opens with `## Design and goals`: a problem statement, a brief description, and Invariants. Once it says
    it was handed to someone for the final look, every check cell in its Review coverage table starts with Pass or N/A.
    """
    text = path.read_text(encoding='utf-8-sig', errors='replace')
    if HANDED_OFF.search(text) and _unreviewed_coverage(text):
        report.add(path, 0, 'COVERAGE',
                   'handed off for the final look, but Review coverage is missing, short a cell, '
                   'or not all Pass or N/A')
    sections = re.split(r'^## ', text, flags=re.MULTILINE)[1:]
    if not sections or not sections[0].startswith('Design and goals'):
        report.add(path, 0, 'OPENING', 'the first section must be "## Design and goals"')
        return
    opening = sections[0].casefold()
    missing = [part for part in ('problem statement', 'brief description') if part not in opening]
    if not re.search(r'^### invariants\s*$', opening, flags=re.MULTILINE):
        missing.append('### Invariants')
    if missing:
        report.add(path, 0, 'OPENING', f"Design and goals lacks {', '.join(missing)}")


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


def check(lists, orphans=False):
    """Check each configured list, and the WIPs beside each `work` list; return the report's lines."""
    report = Report()
    for path, list_format in lists.items():
        path = Path(path)
        if not path.is_file():
            report.add(path, 0, 'MISSING', 'work list not found')
            continue
        if list_format == 'ledger':
            check_ledger(report, path)
            continue
        ids = check_work(report, path)
        for wip in sorted((path.parent / 'wip').glob('wip-*.md')):
            if '-review-' in wip.name:
                continue
            check_wip(report, wip)
            if orphans and wip.stem[len('wip-'):] not in ids:
                report.add(wip, 0, 'ORPHAN', f'no entry in {path.name}')
    return report.lines


def main(options, arguments, expand):
    """Run `dev work check`; `options` is the `workLists` map of list path to format."""
    parser = argparse.ArgumentParser(prog='dev work', description='Check work lists and WIPs, read-only.')
    actions = parser.add_subparsers(dest='action', required=True)
    checking = actions.add_parser('check', help='Report entries and WIPs that break the tracking rules')
    checking.add_argument('--orphans', action='store_true', help='Also report WIPs with no list entry')
    args = parser.parse_args(arguments)
    findings = check(configured(options, expand), args.orphans)
    for finding in findings:
        print(finding)
    print(f"{len(findings)} finding{'s' if len(findings) != 1 else ''}")
    return 1 if findings else 0

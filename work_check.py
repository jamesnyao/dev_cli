"""Check work lists and synchronize work.txt's active view from WIP headers."""

import argparse
from collections import Counter
from itertools import groupby
from pathlib import Path
import re
import tempfile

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
TRACKING_HEADING = 'Work tracking'
TRACKING_FIELDS = ('Priority', 'Owner', 'State', 'Impact')
TRACKING_STATES = ('active', 'waiting', 'review', 'shipped', 'closed')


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


def _wip_sections(text):
    return re.split(r'^## ', text, flags=re.MULTILINE)[1:]


def _tracking_header(text):
    sections = _wip_sections(text)
    if not sections or sections[0].partition('\n')[0].strip() != TRACKING_HEADING:
        return None
    title = text.splitlines()[0].removeprefix('# ').strip()
    if not text.startswith('# ') or not title:
        raise ValueError('Work tracking needs a document title')
    fields = {}
    for line in sections[0].splitlines()[1:]:
        if not line.strip():
            continue
        key, separator, value = line.removeprefix('- ').partition(': ')
        if not line.startswith('- ') or not separator or key not in TRACKING_FIELDS or not value.strip():
            raise ValueError('Work tracking accepts only nonempty `- Field: value` lines')
        if key in fields:
            raise ValueError(f'Work tracking has duplicate {key}')
        fields[key] = value.strip()
    missing = [key for key in TRACKING_FIELDS if key not in fields]
    if missing:
        raise ValueError(f"Work tracking lacks {', '.join(missing)}")
    if fields['Priority'] not in ('P1', 'P2', 'P3'):
        raise ValueError('Work tracking Priority must be P1, P2, or P3')
    if fields['State'] not in TRACKING_STATES:
        raise ValueError(f"Work tracking State must be one of {', '.join(TRACKING_STATES)}")
    if fields['Impact'] != 'unproven' and not re.search(r'\d', fields['Impact']):
        raise ValueError('Work tracking Impact needs an observed number or unproven')
    for value in (title, fields['Owner']):
        if URL.search(value) or LONG_NUMBER.search(value) or ' - id: ' in value or ' - owner: ' in value:
            raise ValueError('Work tracking title and owner must be plain text suitable for work.txt')
    return {'Title': title, **fields}


def check_wip(report, path, text=None):
    """Check the design opening after any tracking header and the coverage at final-look handoff.
    """
    if text is None:
        text = path.read_text(encoding='utf-8-sig')
    if HANDED_OFF.search(text) and _unreviewed_coverage(text):
        report.add(path, 0, 'COVERAGE',
                   'handed off for the final look, but Review coverage is missing, short a cell, '
                   'or not all Pass or N/A')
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


def _read_wip_headers(report, work_path, *, validate=False):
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
            header = _tracking_header(text)
        except ValueError as error:
            report.add(path, 0, 'HEADER', str(error))
            continue
        if header:
            if KEBAB.fullmatch(entry_id):
                headers[entry_id] = header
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


def _render_work_entry(entry_id, header, newline, body=''):
    title, owner, state = (header[field] for field in ('Title', 'Owner', 'State'))
    return (f"({header['Priority'][1]}) {title} - id: {entry_id} - owner: {owner}{newline}"
            + (body or f'  - {state}{newline}{newline}'))


def _priority_order(rows):
    result = []
    for entries, group in groupby(rows, key=lambda row: row[0] is not None):
        result.extend(sorted(group, key=lambda row: row[0]) if entries else group)
    return result


def _project_work(report, path, text, headers, *, syncing=False):
    prefix, blocks, tail = _work_parts(text)
    newline = '\r\n' if prefix.endswith('\r\n') else '\n'
    counts = Counter(ENTRY_ID.findall(text))
    rows = []
    generated = False
    for number, block in blocks:
        first = block.splitlines()[0]
        priority = PRIORITY.match(first)
        entry = ENTRY_ID.search(first)
        entry_id = entry.group(1) if entry else None
        header = headers.get(entry_id)
        if (header and priority and header['State'] != 'closed'
                and counts[entry_id] == 1 and len(ENTRY_ID.findall(block)) == 1):
            body = block.partition('\n')[2]
            state_line = body.strip()
            preserve = bool(state_line) and state_line not in {f'- {state}' for state in TRACKING_STATES}
            rendered = _render_work_entry(entry_id, header, newline, body if preserve else '')
            if not syncing and rendered.strip() != block.strip():
                report.add(path, number, 'VIEW', f'{entry_id} differs from its WIP header; run dev work sync')
            rows.append((int(header['Priority'][1]), rendered))
            generated = True
        else:
            if syncing or header:
                report.add(path, number, 'RETAINED',
                           'legacy, duplicate, grouped, or closed entry kept unchanged')
            rows.append((int(priority.group(1)) if priority else None, block))
    for entry_id, header in sorted(headers.items()):
        if not counts[entry_id] and header['State'] != 'closed':
            if not syncing:
                report.add(path, 0, 'VIEW', f'{entry_id} is missing from work.txt; run dev work sync')
            rows.append((int(header['Priority'][1]), _render_work_entry(entry_id, header, newline)))
            generated = True
    if not generated:
        return text
    ordered = _priority_order(rows)
    if not syncing and ordered != rows:
        report.add(path, 0, 'VIEW', 'active rows are out of priority order; run dev work sync')
    return prefix + ''.join(block for _, block in ordered) + tail


def _sync_work(report, path):
    original = path.read_bytes()
    text = original.decode('utf-8-sig')
    headers, _ = _read_wip_headers(report, path)
    revised = _project_work(report, path, text, headers, syncing=True)
    if revised == text:
        return False
    encoding = 'utf-8-sig' if original.startswith(b'\xef\xbb\xbf') else 'utf-8'
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(revised.encode(encoding))
        if path.read_bytes() != original:
            raise ValueError(f'{path} changed during sync; not written')
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return True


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
        headers, wips = _read_wip_headers(report, path, validate=True)
        for entry_id, wip in wips:
            if orphans and entry_id not in ids:
                report.add(wip, 0, 'ORPHAN', f'no entry in {path.name}')
        if headers:
            try:
                _project_work(report, path, path.read_bytes().decode('utf-8-sig'), headers)
            except ValueError as error:
                report.add(path, 0, 'VIEW', str(error))
    return report.lines


def sync(lists):
    """Regenerate active work.txt rows from WIP headers; never write a ledger."""
    report = Report()
    work_paths = [Path(path) for path, list_format in lists.items() if list_format == 'work']
    if not work_paths:
        raise ValueError('No work.txt is configured')
    for path in work_paths:
        try:
            changed = _sync_work(report, path)
        except (OSError, ValueError) as error:
            report.add(path, 0, 'VIEW', f'not written: {error}')
            continue
        print(f"{'Synced' if changed else 'Unchanged'}: {path}")
    return report.lines


def main(options, arguments, expand):
    """Check work lists or sync work.txt from WIPs using the configured list paths."""
    parser = argparse.ArgumentParser(prog='dev work', description='Check work lists and sync the active work view.')
    actions = parser.add_subparsers(dest='action', required=True)
    checking = actions.add_parser('check', help='Report entries and WIPs that break the tracking rules')
    checking.add_argument('--orphans', action='store_true', help='Also report WIPs with no list entry')
    actions.add_parser('sync', help='Regenerate active work.txt rows from WIP headers without dropping legacy rows')
    args = parser.parse_args(arguments)
    lists = configured(options, expand)
    findings = check(lists, args.orphans) if args.action == 'check' else sync(lists)
    for finding in findings:
        print(finding)
    print(f"{len(findings)} finding{'s' if len(findings) != 1 else ''}")
    return 1 if findings else 0

"""`ai team report`: a faithful EOD report draft from the dated team logs and the state file, for the lead to edit.

It reads every `<yyyy-mm-dd>-log.md` after the newest `<yyyy-mm-dd>.md` report (or from `--since`) and sorts each
`- HH:MM ...` entry, verbatim, by how it starts: Shipped; Decision, Decided, or Team change; James's own lines; Health;
a teammate's first name; or unsorted. Nothing is reworded or inferred, and no entry is dropped.
"""

import argparse
from datetime import date
from pathlib import Path
import re

import team
import work_check

LOG = re.compile(r'^(\d{4}-\d{2}-\d{2})-log\.md$')
REPORT = re.compile(r'^(\d{4}-\d{2}-\d{2})\.md$')
ENTRY = re.compile(r'^- (\d{1,2}:\d{2}) (.*)$')
UTILIZATION = re.compile(r'\b(?:team|utilization) (\d+)%')
DECISIONS = ('Decision', 'Decided', 'Team change')


def logs_since(folder, since=None):
    """The dated logs to report, oldest first: from `since` when given, else after the newest report."""
    folder = Path(folder)
    if since is None:
        reports = sorted(match[1] for path in folder.iterdir() if (match := REPORT.match(path.name)))
        since_day, inclusive = (reports[-1], False) if reports else ('0000-00-00', True)
    else:
        since_day, inclusive = since.isoformat(), True
    return [path for path in sorted(folder.iterdir()) if (match := LOG.match(path.name))
            and (match[1] > since_day or inclusive and match[1] == since_day)]


def entries(paths):
    """(day, time, text) per `- HH:MM` entry; indented lines that follow belong to it."""
    found = []
    for path in paths:
        day = LOG.match(path.name)[1]
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            match = ENTRY.match(line)
            if match:
                found.append([day, match[1], match[2]])
            elif found and found[-1][0] == day and line.startswith('  ') and line.strip():
                found[-1][2] += '\n  ' + line.strip()
    return found


def _section(text, heading):
    """A `## heading` section's body from a Markdown file's text, verbatim, or None."""
    match = re.search(rf'^## {re.escape(heading)}[ \t]*\n(.*?)(?=^## |\Z)', text, re.MULTILINE | re.DOTALL)
    return match[1].strip() if match else None


def _owner(text, names):
    first = re.match(r"[A-Za-z]+", text)
    return next((name for name in names if first and first[0].casefold() == name.casefold()), None)


def draft(paths, state_text, names):
    """The draft's Markdown."""
    sections = {key: [] for key in ('shipped', 'decisions', 'james', 'health', 'unsorted')}
    teammates = {name: [] for name in names}
    multi = len({LOG.match(path.name)[1] for path in paths}) > 1
    for day, time, text in entries(paths):
        line = f"- {day[5:] + ' ' if multi else ''}{time} {text}"
        if text.startswith('Shipped'):
            sections['shipped'].append(line)
        elif text.startswith(DECISIONS):
            sections['decisions'].append(line)
        elif text.startswith('Health'):
            sections['health'].append(line)
        elif text.startswith('James'):
            sections['james'].append(line)
        elif (owner := _owner(text, names)):
            teammates[owner].append(line)
        else:
            sections['unsorted'].append(line)
    days = [LOG.match(path.name)[1] for path in paths]
    out = [f'# Team jamyao EOD report: {days[0]}' + (f' to {days[-1]}' if days[-1] != days[0] else ''), '',
           f"Draft from {', '.join(path.name for path in paths)}. Entries are verbatim and sorted by how they start; "
           'edit before sending.', '', '## Shipped', '', *(sections['shipped'] or ['None logged.']), '',
           '## Each teammate', '']
    for name in names:
        out += [f'### {name}', '', *(teammates[name] or ['No entries.']), '']
    out += ['## Decisions and team changes (James)', '', *(sections['decisions'] or ['None logged.']), '',
            "### James's words", '', *(sections['james'] or ['None logged.']), '',
            '## Waiting on James', '', _section(state_text, 'Review order') or 'No Review order section in state.md.',
            '', "### James's asks: done", '', _section(state_text, "James's asks: done") or 'None.', '',
            '## Orchestration health', '']
    trend = [f"{line.split(' Health', 1)[0][2:]} {match[1]}%" for line in sections['health']
             if (match := UTILIZATION.search(line))]
    out += ([f"Utilization: {', '.join(trend)}.", ''] if trend else []) + (sections['health'] or ['None logged.'])
    out += ['', '## Unsorted', '', *(sections['unsorted'] or ['None.'])]
    return '\n'.join(out) + '\n'


def main(roster, options, agents, expand, arguments=()):
    """Run `ai team report` from the `ai.team` roster and `ai.teamReport` (`{"logs": folder, "state": file}`)."""
    parser = argparse.ArgumentParser(prog='ai team report',
                                     description='Write an EOD report draft from the dated team logs.')
    parser.add_argument('--since', metavar='YYYY-MM-DD',
                        help='First log day to include (default: the day after the newest report)')
    parser.add_argument('--out', metavar='FILE', help='Output file (default: <logs>/<today>.md)')
    args = parser.parse_args(list(arguments))
    if not (isinstance(options, dict) and set(options) == {'logs', 'state'}
            and all(isinstance(value, str) for value in options.values())):
        raise ValueError('ai.teamReport must be {"logs": "<reports folder>", "state": "<state file>"}.')
    folder, state = Path(expand(options['logs'])), Path(expand(options['state']))
    since = work_check._iso_date(args.since, '--since') if args.since else None  # pylint: disable=protected-access
    paths = logs_since(folder, since)
    if not paths:
        print(f'No logs to report in {folder}' + (f' since {args.since}' if args.since else ' after the newest report'))
        return 1
    out = Path(args.out) if args.out else folder / f'{date.today().isoformat()}.md'
    if out.exists():
        print(f'Not written: {out} exists; edit it, or give --out for a new draft')
        return 1
    members = team.members(roster, agents, list(team.roster(roster)))
    names = [spec['name'] for spec in members.values()]
    out.write_text(draft(paths, state.read_text(encoding='utf-8-sig'), names), encoding='utf-8', newline='\n')
    print(f'Wrote {out} from {len(paths)} log(s)')
    return 0

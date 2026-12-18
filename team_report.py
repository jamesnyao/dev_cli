"""`ai team report`: a faithful EOD report draft from the dated team logs and the state file, for the lead to edit.

It reads every `<yyyy-mm-dd>-log.md` after the newest `<yyyy-mm-dd>.md` report (or from `--since`) and sorts each
`- HH:MM ...` entry, verbatim, by how it starts: Shipped; Decision, Decided, or Team change; James's own lines; Health;
a teammate's first name; or unsorted. Nothing is reworded or inferred, and no entry is dropped. It adds, from the same
first day: each `Done` line in the configured work lists, each commit on `origin/main` of the configured repositories,
and the team's metrics as they stand now.
"""

import argparse
from datetime import date, datetime, timezone
from pathlib import Path
import re
import subprocess

import team
import work_check

LOG = re.compile(r'^(\d{4}-\d{2}-\d{2})-log\.md$')
REPORT = re.compile(r'^(\d{4}-\d{2}-\d{2})\.md$')
ENTRY = re.compile(r'^- (\d{1,2}:\d{2}) (.*)$')
UTILIZATION = re.compile(r'\b(?:team|utilization) (\d+)%')
DECISIONS = ('Decision', 'Decided', 'Team change')
ITEM = re.compile(r'^- .* - id: ([\w-]+)')
LEDGER_DONE = re.compile(r'^\s+- Done (\d{2}-\d{2}) (\S+) \(([^)]+)\): (.*)$')
WORK_DONE = re.compile(r'^(\d{4}-\d{2}-\d{2}) ')
GITHUB = re.compile(r'github\.com[^:/]*[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$')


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


def done_since(lists, start):
    """Lines, verbatim, for work done on or after `start` (yyyy-mm-dd) in the work lists ({path: kind}): a ledger's
    `Done MM-DD HH:MM (owner): ...` lines, each after its item's ID, and a work list's dated lines under its Done
    heading."""
    found = []
    for path, kind in lists.items():
        try:
            text = Path(path).read_text(encoding='utf-8-sig')
        except OSError as error:
            found.append(f'- {path} cannot be read: {error}')
            continue
        item, done = None, False
        for line in text.splitlines():
            if kind == 'ledger':
                if match := ITEM.match(line):
                    item = match[1]
                elif (match := LEDGER_DONE.match(line)) and f'{start[:4]}-{match[1]}' >= start:
                    found.append(f'- {item or "?"}: Done {match[1]} {match[2]} ({match[3]}): {match[4]}')
            elif line.startswith('# '):
                done = 'Done' in line
            elif done and (match := WORK_DONE.match(line)) and match[1] >= start:
                found.append(f'- {line}')
    return found


def commits(repos, start, run=subprocess.run):
    """One line per commit on each repository's `origin/main` since `start` (yyyy-mm-dd), oldest first, linked on
    GitHub when its origin is there."""
    found = []
    for repo in repos:
        log = run(['git', '-C', repo, 'log', 'origin/main', f'--since={start} 00:00', '--reverse', '--format=%H %s'],
                  capture_output=True, text=True, check=False)
        if log.returncode:
            found.append(f'- {repo}: git log failed: {(log.stderr or "").strip()[:200]}')
            continue
        origin = run(['git', '-C', repo, 'remote', 'get-url', 'origin'], capture_output=True, text=True, check=False)
        github = GITHUB.search(origin.stdout.strip()) if origin.returncode == 0 else None
        name = github[1].split('/')[1] if github else Path(repo).name
        for row in log.stdout.splitlines():
            sha, _, subject = row.partition(' ')
            found.append(f'- {name} [{sha[:7]}](https://github.com/{github[1]}/commit/{sha}) {subject}' if github
                         else f'- {name} {sha[:7]} {subject}')
    return found


def _section(text, heading):
    """A `## heading` section's body from a Markdown file's text, verbatim, or None."""
    match = re.search(rf'^## {re.escape(heading)}[ \t]*\n(.*?)(?=^## |\Z)', text, re.MULTILINE | re.DOTALL)
    return match[1].strip() if match else None


def _owner(text, names):
    first = re.match(r"[A-Za-z]+", text)
    return next((name for name in names if first and first[0].casefold() == name.casefold()), None)


def draft(paths, state_text, names, done=None, shipped=None, metrics=None):  # pylint: disable=too-many-arguments
    """The draft's Markdown; `done`, `shipped` and `metrics` are lines for the work lists' Done lines, the commits, and
    the metrics now, each left out when None."""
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
           'edit before sending.', '', '## Shipped', '', *(sections['shipped'] or ['None logged.']), '']
    if done is not None:
        out += ['### Done in the work lists', '', *(done or ['None.']), '']
    if shipped is not None:
        out += ['### Commits', '', *(shipped or ['None.']), '']
    out += ['## Each teammate', '']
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
    if metrics is not None:
        out += ['', '### Metrics now', '', *(f'- {line}' for line in metrics or ['None configured.'])]
    out += ['', '## Unsorted', '', *(sections['unsorted'] or ['None.'])]
    return '\n'.join(out) + '\n'


def main(roster, options, agents, expand, arguments=(), work_lists=None, metrics=None, hourly=None):  # pylint: disable=too-many-arguments,too-many-locals
    """Run `ai team report` from the `ai.team` roster and `ai.teamReport` (`{"logs": folder, "state": file}`, with an
    optional `"repos": [paths]`), the `workLists`, and `metrics(now)`, the team's metric lines."""
    parser = argparse.ArgumentParser(prog='ai team report',
                                     description='Write an EOD report draft from the dated team logs.')
    parser.add_argument('--since', metavar='YYYY-MM-DD',
                        help='First log day to include (default: the day after the newest report)')
    parser.add_argument('--out', metavar='FILE', help='Output file (default: <logs>/<today>.md)')
    parser.add_argument('--hourly', action='store_true', help="Print James's hourly update instead (team_hourly)")
    parser.add_argument('--send', action='store_true', help='With --hourly: lint it, send it to proxy, and record it')
    parser.add_argument('--file', metavar='FILE', help='With --hourly --send: send this text instead of the draft')
    args = parser.parse_args(list(arguments))
    if args.hourly:
        if not hourly:
            raise ValueError('the hourly update needs the dev configuration')
        updater, now = hourly(), datetime.now(timezone.utc)
        text = Path(args.file).read_text(encoding='utf-8-sig') if args.file else None
        if not args.send:
            print(text or updater.draft(now), end='')
            return 0
        sent, detail = updater.send(now, text)
        print(detail)
        return 0 if sent else 1
    repos = options.get('repos', []) if isinstance(options, dict) else None
    if not (isinstance(options, dict) and {'logs', 'state'} <= set(options) <= {'logs', 'state', 'repos'}
            and isinstance(options['logs'], str) and isinstance(options['state'], str)
            and isinstance(repos, list) and all(isinstance(repo, str) and repo for repo in repos)):
        raise ValueError('ai.teamReport must be {"logs": "<reports folder>", "state": "<state file>"}, with an '
                         'optional "repos": ["<repository>", ...].')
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
    start = LOG.match(paths[0].name)[1]
    lists = work_check.configured(work_lists, expand) if work_lists else {}
    try:
        now_metrics = metrics(datetime.now(timezone.utc)) if metrics else None
    except (OSError, ValueError) as error:
        now_metrics = [f'unknown: {error}']
    text = draft(paths, state.read_text(encoding='utf-8-sig'), names, done_since(lists, start) if lists else None,
                 commits([expand(repo) for repo in repos], start) if repos else None, now_metrics)
    out.write_text(text, encoding='utf-8', newline='\n')
    print(f'Wrote {out} from {len(paths)} log(s)')
    return 0

"""The team's improvement metrics, for `ai stats team` and the work monitor's hourly line.

From dated logs (`ai.teamLogs`): corrections per day, handbacks per member per day, and repeat manual asks per change
per day.
From the work list and its WIPs: goal coverage of active P0 to P2 efforts and items shipped per day by their Impact
evidence. Given a live reader, the open fix-squad PRs. A source that can't be read is reported as unknown, never as
zero; a source that isn't configured is left out.
"""

import argparse
from collections import Counter
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import re

from dev_cli.ai import _session_runtime as session_runtime
from dev_cli.ai import stats_downtime
from dev_cli.ai import teammate
from dev_cli.core import user
from dev_cli.dev import work as dev_work
from dev_cli.dev.work import join

LOGS = ('corrections', 'handbacks', 'manualAsks')
DAY = re.compile(r'^## (\d{4}-\d{2}-\d{2})\b')
# A log line dated by itself, `- yyyy-mm-dd HH:MM ...` or `- mm-dd HH:MM ...`.
DATED = re.compile(r'^- (?:(\d{4})-)?(\d{2})-(\d{2}) (?=\d{1,2}:)')
# A WIP's goal, in the words of whoever set it: `Goal (<who>): <text>`, or `Goal (<who>): unconfirmed - <draft>`.
GOAL = re.compile(r'^Goal \([^)\n]+\):[ \t]*(\S.*)$', re.MULTILINE)
HANDBACK = re.compile(r'^- (\S+) \d{1,2}:\d{2}\b')
# A dated log line (`DATED`), as `_days` keeps it, that names its member and says it was a handback.
HANDBACK_NOTED = re.compile(r'^- \d{1,2}:\d{2} ([^:\s(]+)[^:]*:.*\(handback')
ASK = re.compile(r'^- \d{1,2}:\d{2} (\S+?):')
DONE_LINE = re.compile(r'^(\d{4}-\d{2}-\d{2}) .*?\bImpact: (.*?)(?: - id: \S+)?$', re.MULTILINE)
PREFIXED = ('unproven', 'none', 'modeled')
# A steering-log line's opening, as `_days` keeps it: the text after its time, up to its first colon or closing
# parenthesis. An opening that says "caught" or starts with "self" ("self-caught (rubric 4", "(self, via Z",
# "Teammate-caught (R", "(caught by P") marks a miss the team caught itself, unless it names the user ("James-caught");
# a note of what the user looks at ("What <name> looks at") is neither; anything else is the user's correction.
OPENING = re.compile(r'^- (?:\d{1,2}:\d[\dx]\s+)?([^:)\n]{0,80})')
LOOKS_AT = re.compile(r'^what [^:\n]+? looks at\b')


def _kind(line):
    """'user' (the user's correction), 'team' (a miss the team caught itself) or 'note', from how the line opens."""
    opening = (match[1] if (match := OPENING.match(line)) else '').casefold()
    if LOOKS_AT.match(opening):
        return 'note'
    caught = 'caught' in opening or opening.lstrip('(').startswith('self')
    return 'team' if caught and user.name().casefold() not in opening else 'user'
HANDBACK_LIMIT = 3


def _days(path):
    """{yyyy-mm-dd: [top-level `- ` lines]} under each `## yyyy-mm-dd` heading of a dated log. A line dated by itself
    (`DATED`) goes under its own day instead, as `- HH:MM ...` like the lines under a heading, and so does each undated
    line after it, since a log runs in order; `mm-dd` takes the year that puts it nearest the last date above it."""
    days, current, last = {}, None, None
    for line in Path(path).read_text(encoding='utf-8-sig').splitlines():
        heading = DAY.match(line)
        if heading:
            current = days.setdefault(heading[1], [])
            last = _date(*map(int, heading[1].split('-'))) or last
        elif line.startswith('- '):
            dated = DATED.match(line)
            day = dated and _line_date(dated, last)
            if day:
                last = day
                current = days.setdefault(day.isoformat(), [])
                current.append(f'- {line[dated.end():]}')
            elif current is not None:
                current.append(line)
    return days


def lines_on(path, day):
    """A dated log's top-level lines for one day (`_days`): a day's misses in the steering log."""
    return _days(path).get(day.isoformat(), [])


def _line_date(dated, last):
    """The day a `DATED` match names, or None when it names no real day or, without a year, has no date above it."""
    year, month, day = dated.groups()
    if year:
        return _date(int(year), int(month), int(day))
    candidates = [_date(last.year + near, int(month), int(day)) for near in (-1, 0, 1)] if last else []
    return min((found for found in candidates if found), key=lambda found: abs(found - last), default=None)


def _date(year, month, day):
    try:
        return date(year, month, day)
    except ValueError:
        return None


def corrections(path, today):
    """The user's corrections today and the day before, then the misses the team caught itself, counted apart
    (`_kind`); a note of what the user looks at is neither. Not halved once today's corrections pass half of
    yesterday's, since a day's count only grows."""
    kinds = [[_kind(line) for line in _days(path).get(day.isoformat(), ())] for day in _two_days(today)]
    counts, caught = [day.count('user') for day in kinds], [day.count('team') for day in kinds]
    flag = '  not halved' if counts[1] and counts[0] * 2 > counts[1] else ''
    return f'corrections {_label(today, counts)}{flag}; self-caught {_label(today, caught)}'


def handbacks(path, today):
    """Each member's handbacks today, most first, naming those at the limit."""
    found = Counter(match[1] for line in _days(path).get(today.isoformat(), ())
                    if (match := HANDBACK.match(line) or HANDBACK_NOTED.match(line)))
    if not found:
        return 'handbacks today none'
    over = [name for name, count in found.most_common() if count >= HANDBACK_LIMIT]
    return ('handbacks today ' + ', '.join(f'{name} {count}' for name, count in found.most_common())
            + (f"  at {HANDBACK_LIMIT}+: {', '.join(over)}" if over else ''))


def manual_asks(path, today):
    """Changes asked again today or yesterday, each day as how many such changes and which, with each change's asks so
    far. At most one ask per change is the rule, ever, so a change asked that day counts when it was asked before, on an
    earlier day or earlier that day; a repeat with no ask today or yesterday doesn't show."""
    asks = [(day, match[1]) for day, lines in _days(path).items() for line in lines if (match := ASK.match(line))]
    labels = []
    for day in _two_days(today):
        so_far = Counter(change for asked, change in asks if asked <= day.isoformat())
        that_day = {change for asked, change in asks if asked == day.isoformat()}
        repeats = [f'{change} x{count}' for change, count in so_far.most_common() if change in that_day and count > 1]
        labels.append(f'{day:%m-%d} {len(repeats)}' + (f" ({', '.join(repeats)})" if repeats else ''))
    return f"repeat manual asks {', '.join(labels)}"


def goals(work_path):
    """Active P0 to P2 WIPs with a confirmed goal, an unconfirmed draft, or none (named)."""
    confirmed, unconfirmed, missing, unread = 0, 0, [], 0
    for entry, header, text in stats_downtime.active_wips(work_path):
        if header is None:
            unread += 1
            continue
        if header.get('Priority') not in ('P0', 'P1', 'P2'):
            continue
        goal = GOAL.search(text)
        if not goal:
            missing.append(entry)
        elif goal[1].casefold().startswith('unconfirmed'):
            unconfirmed += 1
        else:
            confirmed += 1
    total = confirmed + unconfirmed + len(missing)
    return (f'goals P0-P2 {total}: {confirmed} confirmed, {unconfirmed} unconfirmed, {len(missing)} missing'
            + (f" ({', '.join(missing)})" if missing else '') + (f', {unread} WIPs unknown' if unread else ''))


def waiting_on_user(work_path, now):
    """Active WIPs waiting on the user, and the one waiting longest."""
    waits = []
    for entry, header, _ in stats_downtime.active_wips(work_path):
        if header and header.get('State') == 'waiting' and header.get('Waiting on', '').startswith(user.name()):
            waits.append((dev_work.waiting_since(header['Waiting on']), entry))
    if not waits:
        return f'waiting on {user.name()} none'
    since, entry = min(waits)
    hours = int((now.astimezone().replace(tzinfo=None) - since).total_seconds() // 3600)
    age = f'{hours // 24}d{hours % 24:02}h' if hours >= 24 else f'{hours}h'
    return f'waiting on {user.name()} {len(waits)}, oldest {entry} {age}'


def shipped(work_path, today):
    """Done lines dated today and the day before, with each day's Impact evidence kinds."""
    found = {}
    for day, impact in DONE_LINE.findall(Path(work_path).read_bytes().decode('utf-8-sig')):
        found.setdefault(day, Counter())[_evidence(impact)] += 1
    parts = []
    for day in _two_days(today):
        kinds = found.get(day.isoformat(), Counter())
        parts.append(f'{day:%m-%d} {sum(kinds.values())}'
                     + (f" ({', '.join(f'{kind} {count}' for kind, count in kinds.most_common())})" if kinds else ''))
    return 'shipped ' + ', '.join(parts)


def _evidence(impact):
    """An Impact's evidence kind: its unproven, none, or modeled prefix, else observed when it has a number, as the
    work check requires."""
    word = impact.split(None, 1)[0].rstrip(':(').casefold() if impact.strip() else ''
    return word if word in PREFIXED else 'observed' if re.search(r'\d', impact) else 'other'


def fix_squad(reader, work_path):
    confirmed, unknown = reader(work_path)
    verdict = join.fix_squad_verdict(confirmed, unknown)
    return (f'fix-squad open {len(confirmed)}, unknown origin {len(unknown)}, cap {join.FIX_SQUAD_CAP}'
            + (f'  {verdict}' if verdict else ''))


def _two_days(today):
    return today, today - timedelta(days=1)


def _label(today, counts):
    return ', '.join(f'{day:%m-%d} {count}' for day, count in zip(_two_days(today), counts))


def collect(work_lists, logs, expand, fix_squad_reader=None, now=None):
    """One line per configured metric. `logs` is `ai.teamLogs`, mapping corrections, handbacks, and manualAsks to
    their dated logs; `fix_squad_reader(work_path)` returns the open (fix-squad, unknown-origin) PR IDs."""
    if logs is not None and (not isinstance(logs, dict) or set(logs) - set(LOGS)
                             or not all(isinstance(value, str) for value in logs.values())):
        raise ValueError(f"ai.teamLogs must map any of {', '.join(LOGS)} to a dated log's path.")
    now = now or datetime.now(timezone.utc)
    today = now.astimezone().date()
    logs = {name: expand(path) for name, path in (logs or {}).items()}
    work = [path for path, kind in dev_work.configured(work_lists, expand).items() if kind == 'work'] \
        if work_lists else []
    metrics = [('corrections', lambda: corrections(logs['corrections'], today)),
               ('handbacks', lambda: handbacks(logs['handbacks'], today)),
               ('manualAsks', lambda: manual_asks(logs['manualAsks'], today))]
    lines = [_safe(name, read) for name, read in metrics if name in logs]
    if work:
        lines += [_safe('goals', lambda: goals(work[0])), _safe('waiting', lambda: waiting_on_user(work[0], now)),
                  _safe('shipped', lambda: shipped(work[0], today))]
        if fix_squad_reader:
            lines.append(_safe('fix-squad', lambda: fix_squad(fix_squad_reader, work[0])))
    return lines


def _safe(name, read):
    try:
        return read()
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError) as error:
        return f'{name} unknown: {error}'


def turns(path):
    """A session's agent display name and its turns as (start, end), from its Copilot events.jsonl.

    A turn spans `assistant.turn_start` to `assistant.turn_end`, tool calls included. A turn the file never closes
    (the session is mid-turn, or it stopped) ends at the file's last write.
    """
    agent, spans, opened = None, [], None
    kinds = ('subagent.selected', 'assistant.turn_start', 'assistant.turn_end')
    for event in session_runtime.session_events(path, *kinds):
        kind = event['type']
        if kind == 'subagent.selected':
            agent = teammate.agent_name(event) or agent
        elif kind == 'assistant.turn_start' and opened is None:
            opened = teammate.event_time(event['timestamp'])
        elif kind == 'assistant.turn_end' and opened is not None:
            spans.append((opened, teammate.event_time(event['timestamp'])))
            opened = None
    if opened is not None:
        spans.append((opened, datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)))
    return agent, spans


def _owner_of(agent, team):
    """The member whose agent display name this is, or whose name follows its " - " (a since-retitled agent)."""
    return next((member for member, spec in team.items()
                 if agent and (agent == spec['agent'] or agent.rpartition(' - ')[2] == spec['name'])), None)


def merged_spans(spans, start, end):
    merged = []
    for first, last in sorted((max(first, start), min(last, end)) for first, last in spans):
        if last <= first:
            continue
        if merged and first <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], last))
        else:
            merged.append((first, last))
    return merged


def _minutes(span):
    total = round(span.total_seconds() / 60)
    return f'{total // 60}h{total % 60:02}m' if total >= 60 else f'{total}m'


def parse_since(value, now):
    """A duration such as 90m, 2h, or 1d before now, or a past ISO time (local unless it names a zone)."""
    match = re.fullmatch(r'(\d+)([mhd])', value)
    if match:
        unit = {'m': 'minutes', 'h': 'hours', 'd': 'days'}[match.group(2)]
        return now - timedelta(**{unit: int(match.group(1))})
    try:
        moment = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise ValueError(f'--since takes a duration such as 90m, 2h, or 1d, or an ISO time, not {value!r}.') from None
    moment = moment if moment.tzinfo else moment.astimezone()
    if moment > now:
        raise ValueError(f'--since must be in the past, not {value!r}.')
    return moment


def _first_event(path):
    """When a session's events.jsonl begins (its first event), or None when it can't be read."""
    try:
        with path.open(encoding='utf-8', errors='replace') as stream:
            return teammate.event_time(json.loads(stream.readline())['timestamp'])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def stats(team, root, since=None, now=None, owners=None, unread=(), health=None):  # pylint: disable=too-many-arguments
    """Print each member's busy and idle time in the window, from turn events; the default window is today,
    from the team's first turn. A member whose first session began later counts from then, so time before she
    existed isn't idle. Idle includes waiting on async shells or background agents between turns.
    With `owners` (first name to owned active entry IDs), also show whether each member has a job and name the
    unscheduled members idle now with none; a member without a known job shows `job ?` when work lists in `unread`
    could not be read. Idle now comes from turn history, not live status, so the closing line says to confirm it.
    """
    now = now or datetime.now(timezone.utc)
    floor = since or now.astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    spans = {member: [] for member in team}
    born = {}
    for path in Path(root).glob('*/events.jsonl'):
        if datetime.fromtimestamp(path.stat().st_mtime, timezone.utc) < floor:
            continue
        agent, found = turns(path)
        owner = _owner_of(agent, team)
        if owner:
            spans[owner] += [(first, last) for first, last in found if last > floor]
            began = _first_event(path)
            if began:
                born[owner] = min(born.get(owner, began), began)
    starts = [first for found in spans.values() for first, _ in found]
    start = since or max(min(starts, default=now), floor)
    window = now - start
    if health is None:
        print(f"Team stats {start.astimezone():%m-%d %H:%M}-{now.astimezone():%H:%M} ({_minutes(window)}),"
              ' from Copilot session turn events')
    total_busy, capacity, idle_without_job, shares, idle_for = timedelta(), timedelta(), [], [], []
    for member, found in spans.items():
        begin = min(max(start, born.get(member, start)), now)
        own = now - begin
        busy_spans = merged_spans(found, begin, now)
        busy = sum((last - first for first, last in busy_spans), timedelta())
        edges = [begin, *[edge for span in busy_spans for edge in span], now]
        gaps = [edges[index + 1] - edges[index] for index in range(0, len(edges), 2)]
        total_busy += busy
        capacity += own
        # A running turn ends at the file's last write, seconds ago, so under a minute counts as busy now.
        idle_now = _minutes(gaps[-1]) if gaps[-1] >= timedelta(minutes=1) else '-'
        job = None if owners is None else 'yes' if owners.get(team[member]['name'].casefold()) else (
            '?' if unread else 'no')
        if job == 'no' and idle_now != '-' and not any(team[member].get(flag) for flag in teammate.MEMBER_FLAGS):
            idle_without_job.append(member)
            idle_for.append(f'{member} {idle_now}')
        if team[member].get('location') != 'cloud':
            shares.append((busy / own * 100 if own else 0, member))
        if health is not None:
            continue
        print(f"{teammate.member_column(team, member)} busy {_minutes(busy):>6}  idle {_minutes(own - busy):>6}  "
              f"{busy / own * 100 if own else 0:3.0f}%  longest idle {_minutes(max(gaps)):>6}  "
              f"idle >10m {sum(gap > teammate.IDLE_GAP for gap in gaps)}  idle now {idle_now}"
              + ('' if job is None else f'  job {job}')
              + (f'  from {begin.astimezone():%H:%M}' if begin > start else ''))
    utilization = total_busy / capacity * 100 if capacity else 0
    if health is not None:
        ranked = ', '.join(f'{name} {share:.0f}%' for share, name in sorted(shares, reverse=True))
        parts = [f'utilization {utilization:.0f}% ({ranked})',
                 f"idle with no job {', '.join(idle_for) or 'none'}" + (' (job ? for some)' if unread else ''),
                 *health]
        print(f"Health ({now.astimezone():%H:%M} stats): " + '; '.join(parts) + '.')
        return 0
    print(f"{teammate.member_column(team, 'team')} busy {_minutes(total_busy):>6}  "
          f"idle {_minutes(capacity - total_busy):>6}  {utilization:3.0f}%")
    if unread:
        print(f"job ? : could not read {', '.join(str(path) for path in unread)}")
    if idle_without_job:
        print(f"idle in turn history with no job in flight (confirm live with ai teammate check): "
              f"{', '.join(idle_without_job)}")
    return 0


def cost(team, root, since=None, now=None):
    """Print each member's model use in the window, from her sessions' `session.usage_record` events, most AI
    credits first: calls, premium units (each record's `cost`), AI credits, average prompt tokens per call, and the
    models used. The default window is today. A record without a cost counts as unpriced, never as free."""
    now = now or datetime.now(timezone.utc)
    floor = since or now.astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    totals = {member: {'calls': 0, 'units': 0.0, 'credits': 0.0, 'prompt': 0, 'unpriced': 0, 'models': set()}
              for member in team}
    for path in Path(root).glob('*/events.jsonl'):
        if datetime.fromtimestamp(path.stat().st_mtime, timezone.utc) < floor:
            continue
        agent, records = None, []
        for event in session_runtime.session_events(path, 'subagent.selected', 'session.usage_record'):
            if event['type'] == 'subagent.selected':
                agent = teammate.agent_name(event) or agent
            elif teammate.event_time(event['timestamp']) >= floor:
                records.append((event.get('data') or {}).get('usage') or {})
        owner = _owner_of(agent, team)
        if not owner:
            continue
        row = totals[owner]
        for usage in records:
            row['calls'] += 1
            row['prompt'] += usage.get('inputTokens') or 0
            row['models'].add(usage.get('model') or '?')
            if isinstance(usage.get('cost'), (int, float)):
                row['units'] += usage['cost']
                row['credits'] += ((usage.get('copilotUsage') or {}).get('totalNanoAiu') or 0) / 1e9
            else:
                row['unpriced'] += 1
    print(f"Team cost {floor.astimezone():%m-%d %H:%M}-{now.astimezone():%H:%M}, from Copilot session usage "
          'records, most AI credits first')
    for member, row in sorted(totals.items(), key=lambda item: item[1]['credits'], reverse=True):
        if not row['calls']:
            print(f"{teammate.member_column(team, member)} no usage records on this host"
                  + (' (on call)' if team[member].get('onCall') else ''))
            continue
        print(f"{teammate.member_column(team, member)} calls {row['calls']:>5}  units {row['units']:>8.0f}  "
              f"credits {row['credits']:>9.1f}  "
              f"avg prompt {row['prompt'] // row['calls']:>7,}  {', '.join(sorted(row['models']))}"
              + (f"  unpriced {row['unpriced']}" if row['unpriced'] else ''))
    calls = sum(row['calls'] for row in totals.values())
    print(f"{teammate.member_column(team, 'team')} calls {calls:>5}  "
          f"units {sum(row['units'] for row in totals.values()):>8.0f}  "
          f"credits {sum(row['credits'] for row in totals.values()):>9.1f}")
    return 0


DESCRIPTION = 'Team health: activity, spend, and waiting time.'


def main(options, arguments, agents, work_lists=None, expand=None, metrics=None, downtime=None):  # pylint: disable=too-many-arguments
    """Run `ai stats`. `agents` are the agent directories in Copilot's precedence order; `work_lists` is the
    `workLists` config, for owner fields, and `expand` resolves its paths. `metrics(now)` gives the improvement
    metrics' lines, and `downtime()` runs `ai stats downtime`."""
    parser = argparse.ArgumentParser(prog='ai stats', description=DESCRIPTION)
    actions = parser.add_subparsers(dest='action', required=True)
    measuring = actions.add_parser('team', help="Each teammate's busy and idle time, from her sessions' turns")
    measuring.add_argument('--since', help='Window start: a duration such as 2h or 1d, or an ISO time '
                                            "(default: today, from the team's first turn)")
    measuring.add_argument('--health', action='store_true', help='Print one paste-ready health line: '
                                                                 'utilization, idle with no job, and the metrics')
    costing = actions.add_parser('cost', help="Each teammate's model calls, premium units, and AI credits, from "
                                              "her sessions' usage records")
    costing.add_argument('--since', help='Window start: a duration such as 2h or 1d, or an ISO time '
                                         '(default: today)')
    actions.add_parser('downtime', help="Each active task's time without progress and what it waits on, worst "
                                        'first')
    args = parser.parse_args(arguments)
    team = teammate.members(options, agents, list(teammate.roster(options)))
    if args.action == 'downtime':
        return downtime()
    if args.action == 'team':
        now = datetime.now(timezone.utc)
        root = teammate.session_root()
        owners, unread = dev_work.active_owners(dev_work.configured(work_lists, expand)) if work_lists else (
            None, [])
        lines = metrics(now) if metrics else []
        status = stats(team, root, parse_since(args.since, now) if args.since else None, now, owners, unread,
                       lines if args.health else None)
        for line in [] if args.health else lines:
            print(f'metrics  {line}')
        return status
    now = datetime.now(timezone.utc)
    return cost(team, teammate.session_root(), parse_since(args.since, now) if args.since else None, now)

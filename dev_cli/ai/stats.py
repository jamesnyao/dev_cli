"""The team's improvement metrics, for `ai stats team` and the work monitor's hourly line.

From dated logs (`ai.teamLogs`): corrections per day, handbacks per member per day, and manual asks per change.
From the work list and its WIPs: goal coverage of active P0 to P2 efforts and items shipped per day by their Impact
evidence. Given a live reader, the open fix-squad PRs. A source that can't be read is reported as unknown, never as
zero; a source that isn't configured is left out.
"""

from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re

from dev_cli.ai import stats_downtime as team_downtime
from dev_cli.core import user as team_user
from dev_cli.dev import work as work_check
from dev_cli.dev.work import join as work_join

LOGS = ('corrections', 'handbacks', 'manualAsks')
DAY = re.compile(r'^## (\d{4}-\d{2}-\d{2})\b')
# A WIP's goal, in the words of whoever set it: `Goal (<who>): <text>`, or `Goal (<who>): unconfirmed - <draft>`.
GOAL = re.compile(r'^Goal \([^)\n]+\):[ \t]*(\S.*)$', re.MULTILINE)
HANDBACK = re.compile(r'^- (\S+) \d{1,2}:\d{2}\b')
ASK = re.compile(r'^- \d{1,2}:\d{2} (\S+?):')
DONE_LINE = re.compile(r'^(\d{4}-\d{2}-\d{2}) .*?\bImpact: (.*?)(?: - id: \S+)?$', re.MULTILINE)
PREFIXED = ('unproven', 'none', 'modeled')
SELF_CAUGHT = '(self-caught)'
HANDBACK_LIMIT = 3


def _days(path):
    """{yyyy-mm-dd: [top-level `- ` lines]} under each `## yyyy-mm-dd` heading of a dated log."""
    days, current = {}, None
    for line in Path(path).read_text(encoding='utf-8-sig').splitlines():
        heading = DAY.match(line)
        if heading:
            current = days.setdefault(heading[1], [])
        elif current is not None and line.startswith('- '):
            current.append(line)
    return days


def corrections(path, today):
    """Corrections today and the day before; a correction logged as self-caught isn't one. Not halved once today's
    count passes half of yesterday's, since a day's count only grows."""
    days = _days(path)
    counts = [sum(SELF_CAUGHT not in line for line in days.get(day.isoformat(), ())) for day in _two_days(today)]
    flag = '  not halved' if counts[1] and counts[0] * 2 > counts[1] else ''
    return f'corrections {_label(today, counts)}{flag}'


def handbacks(path, today):
    """Each member's handbacks today, most first, naming those at the limit."""
    found = Counter(match[1] for line in _days(path).get(today.isoformat(), ()) if (match := HANDBACK.match(line)))
    if not found:
        return 'handbacks today none'
    over = [name for name, count in found.most_common() if count >= HANDBACK_LIMIT]
    return ('handbacks today ' + ', '.join(f'{name} {count}' for name, count in found.most_common())
            + (f"  at {HANDBACK_LIMIT}+: {', '.join(over)}" if over else ''))


def manual_asks(path):
    """Changes with more than one manual ask in the whole log; at most one is the rule."""
    found = Counter(match[1] for lines in _days(path).values() for line in lines if (match := ASK.match(line)))
    repeats = [f'{change} x{count}' for change, count in found.most_common() if count > 1]
    return f"repeat manual asks {', '.join(repeats) or 'none'} ({sum(found.values())} asks)"


def goals(work_path):
    """Active P0 to P2 WIPs with a confirmed goal, an unconfirmed draft, or none (named)."""
    confirmed, unconfirmed, missing, unread = 0, 0, [], 0
    for entry, header, text in team_downtime.active_wips(work_path):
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
    for entry, header, _ in team_downtime.active_wips(work_path):
        if header and header.get('State') == 'waiting' and header.get('Waiting on', '').startswith(team_user.name()):
            waits.append((work_check._waiting_since(header['Waiting on']), entry))  # pylint: disable=protected-access
    if not waits:
        return f'waiting on {team_user.name()} none'
    since, entry = min(waits)
    hours = int((now.astimezone().replace(tzinfo=None) - since).total_seconds() // 3600)
    age = f'{hours // 24}d{hours % 24:02}h' if hours >= 24 else f'{hours}h'
    return f'waiting on {team_user.name()} {len(waits)}, oldest {entry} {age}'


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
    verdict = work_join.fix_squad_verdict(confirmed, unknown)
    return (f'fix-squad open {len(confirmed)}, unknown origin {len(unknown)}, cap {work_join.FIX_SQUAD_CAP}'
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
    work = [path for path, kind in work_check.configured(work_lists, expand).items() if kind == 'work'] \
        if work_lists else []
    metrics = [('corrections', lambda: corrections(logs['corrections'], today)),
               ('handbacks', lambda: handbacks(logs['handbacks'], today)),
               ('manualAsks', lambda: manual_asks(logs['manualAsks']))]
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

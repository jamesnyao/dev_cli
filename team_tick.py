"""`ai team tick`: the deterministic part of the team's 5-minute check. It only reads, and prints one line per item
that needs action, so nothing is printed when all is well. A line already printed within the last hour is held back,
so an unchanged item wakes no one again until it is an hour old; `--all` prints every line."""

import argparse
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import re
import subprocess

import app_bridge
import team
import team_watchdog
import work_check

ASKS = "## James's asks"
REPEAT = timedelta(hours=1)
OPEN_ASK = re.compile(r'- \[open\] (\w+): (.+)')


def _check_lines(found):
    """`ai team check`'s problems and each member's live activity, from `team.survey`."""
    problems = [f"check: {found['note']}"] if found['note'] else []
    for member, entry in found['members'].items():
        if not entry['row']:
            problems.append(f'check: {member} has no app session')
        problems += [f'check: {member}: {item}' for item in entry['drift']]
    problems += [f"check: stale {row['id']} ({row['stale']})" for row in found['extras'] if row.get('stale')]
    return problems, {member: entry['activity'] for member, entry in found['members'].items()}


def open_asks(path):
    """(owner name, text) for each `- [open] Owner: text` line under the state file's James's asks heading."""
    try:
        text = Path(path).read_text(encoding='utf-8')
    except OSError as error:
        return [('?', f'could not read {path}: {error.strerror}')]
    section = text.partition(f'\n{ASKS}\n')[2].split('\n## ')[0]
    return [match.groups() for line in section.splitlines() if (match := OPEN_ASK.fullmatch(line.strip()))]


def presence(member, row, channels, root, now, idle):
    """A line when the member's mode no longer follows James, by `team_watchdog.wanted_mode`."""
    times = [stamp for session in [row['id'], *channels]
             if (stamp := team_watchdog.last_user_message(root / session / 'events.jsonl'))]
    last = max(times, default=None)
    mode = row.get('mode')
    want = team_watchdog.wanted_mode(mode, last, team_watchdog.away_since(root / row['id'] / 'events.jsonl'), now,
                                     idle)
    if mode not in ('interactive', 'autopilot') or want == mode:
        return None
    if want == 'autopilot':
        quiet = f'{int((now - last).total_seconds() // 60)}m' if last else 'all day'
        return f'presence: James idle {quiet}: set {member} to autopilot'
    return f'presence: James back (wrote {last.astimezone():%H:%M}): set {member} interactive and greet him'


def tick(members, options, agents, lists, github, now):  # pylint: disable=too-many-arguments
    """Return the action lines: team check problems, work check findings, idle members with no job, open James asks
    whose owner is idle, presence, and the team's stats line on the first tick of each hour."""
    try:
        found = team.survey(members, app_bridge.list_sessions(github), github, agents)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        return [f'check: failed: {error}']
    lines, activity = _check_lines(found)
    lines += [f'work: {finding}' for finding in work_check.check(lists)]
    owners, _ = work_check.active_owners(lists)
    names = {spec['name'].casefold(): member for member, spec in members.items()}
    lines += [f'idle with no job: {member}' for member, spec in members.items()
              if activity.get(member) == 'idle' and not owners.get(spec['name'].casefold())
              and not any(spec.get(flag) for flag in team.MEMBER_FLAGS)]
    for owner, text in open_asks(options['state']):
        member = names.get(owner.casefold())
        if member is None or activity.get(member) == 'idle':
            lines.append(f"ask: open, {owner} {'idle' if member else 'is not on the roster'}: {text}")
    rows = {member: entry['row'] for member, entry in found['members'].items()}
    row = rows.get(options['presence'])
    if row:
        channels = [rows[name]['id'] for name in options.get('via', []) if rows.get(name)]
        lines.append(presence(options['presence'], row, channels, team.session_root(), now,
                              timedelta(minutes=options.get('idleMinutes', 30))))
    if now.astimezone().minute < 5:
        out = io.StringIO()
        with redirect_stdout(out):
            team.stats(members, team.session_root(), now=now)
        lines += [f"stats: {line}" for line in out.getvalue().splitlines() if line.startswith('team ')]
    return [line for line in lines if line]


def fresh(lines, now, path):
    """The lines not printed within `REPEAT`, recording when each current line was last printed in `path`. A line
    that disappears is forgotten, so it prints at once if it comes back; an unreadable record prints everything."""
    try:
        seen = json.loads(path.read_text(encoding='utf-8'))
        seen = {line: datetime.fromisoformat(stamp) for line, stamp in seen.items()}
    except (OSError, ValueError, TypeError, AttributeError):
        seen = {}
    shown = [line for line in lines if line not in seen or now - seen[line] >= REPEAT]
    record = {line: (now if line in shown else seen[line]).isoformat() for line in lines}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2), encoding='utf-8')
    return shown


def main(roster, options, agents, work_lists, expand, arguments=()):  # pylint: disable=too-many-arguments
    """Run `ai team tick` from the `ai.team` roster and `ai.teamTick` options; exit 1 when it printed anything."""
    parser = argparse.ArgumentParser(prog='ai team tick', description='One line per team item that needs action.')
    parser.add_argument('--all', action='store_true', help='Print every line, including ones printed in the last '
                                                            'hour, without recording them')
    args = parser.parse_args(list(arguments))
    members = team.members(roster, agents, list(team.roster(roster)))
    if not (isinstance(options, dict) and set(options) <= {'state', 'presence', 'via', 'idleMinutes'}
            and isinstance(options.get('state'), str) and options.get('presence') in members
            and isinstance(options.get('via', []), list) and set(options.get('via', [])) <= set(members)
            and isinstance(options.get('idleMinutes', 30), int)):
        raise ValueError('ai.teamTick must be {"state": path, "presence": member, "via": [members], '
                         '"idleMinutes": minutes}.')
    now = datetime.now(timezone.utc)
    lines = tick(members, {**options, 'state': expand(options['state'])}, agents,
                 work_check.configured(work_lists or {}, expand), app_bridge.github_command(), now)
    if not args.all:
        lines = fresh(lines, now, team_watchdog.state_dir() / 'tick.json')
    for line in lines:
        print(line)
    return 1 if lines else 0

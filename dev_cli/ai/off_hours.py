"""Off hours: the most important work keeps going, and the user can reach the team at a minute's notice. `hours`
says whether the team is on the user's clock. The
session heartbeat's scheduled run then runs the work monitor as plain code (`session_heartbeat.Heartbeat.run`): on
hours it messages the lead only when the monitor prints something; off hours it holds the monitor's lines for the
morning message and messages the lead only for a wake line, from the runs in flight (`in_flight`, `poll`). Every message
goes through `team_watchdog.send`, so it opens with its service's name: code, never the user, never an approval."""

import argparse
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
import re
import types
import urllib.parse

from dev_cli.ai import status_update as team_hourly
from dev_cli.ai import stats_downtime as team_downtime
from dev_cli.core import user as team_user
from dev_cli.dev import work as work_check

START, END = time(8), time(17)
IDLE = timedelta(minutes=60)  # 18:04: "end of day is ... like an hour after I go idle"
SCOPES = {'p1-in-flight': 'P0 and P1 work and runs in flight', 'queue': 'their queues, quietly'}
WAIT = re.compile(r'^(rollout|policy) \((.*)\) since ')
IN_FLIGHT = work_check.IN_FLIGHT_ITEM  # one item of a WIP header's `In flight:` field
FAILED = ('failed', 'canceled', 'partiallySucceeded')
API = '7.1'


def hours(now, user, eod=False):
    """(on, reason). Working days are on from 8:00 AM to the later of 5:00 PM or 60 minutes after the user's last
    activity; weekends and EOD (the ledger's State) are off; the user active within 60 minutes is on at any time."""
    local = now.astimezone()
    if user and now - user < IDLE:
        return True, f'{team_user.name()} active at {team_hourly.clock(user)}'
    if eod:
        return False, 'EOD'
    if local.weekday() >= 5:
        return False, 'weekend'
    if local.time() < START:
        return False, 'before 8:00 AM'
    if local.time() < END:
        return True, 'working hours'
    return False, 'after 5:00 PM' + (f', {team_user.name()} last active {team_hourly.clock(user)}' if user else '')


def in_flight(lists):
    """(runs, missing): each run a WIP's `In flight:` header field names, as "run <id>" or "any run of <definition>
    after <yyyy-mm-dd HH:MM>" (several joined by "; "), in the default ADO project. `missing` has a line for each WIP
    that waits on `rollout (...)` or `policy (...)` with no such field, or with an item it can't parse, and for each
    WIP that can't be read."""
    runs, missing = [], []
    for path, kind in lists.items():
        if kind != 'work':
            continue
        wips = list(team_downtime.active_wips(path))
        fields = {entry: (header or {}).get('In flight', '') for entry, header, _ in wips}
        for entry, header, text in wips:
            if header is None:
                missing.append(f'{entry}: can\'t read its WIP ({text})')
                continue
            wait, field = WAIT.match(header.get('Waiting on', '')), header.get('In flight', '')
            owner = header.get('Owner') or '?'
            base = {'entry': entry, 'owner': owner, 'project': None,
                    'prod': 'prod' in f"{header.get('Waiting on', '')} {field}".casefold()}
            for item in filter(None, (part.strip() for part in field.split(';'))):
                match = IN_FLIGHT.fullmatch(item)
                if not match:
                    missing.append(f"{entry} ({owner}): can't read In flight item {item!r}")
                elif match[1]:
                    runs.append({**base, 'run': int(match[1])})
                else:
                    try:
                        after = datetime.strptime(match[3], '%Y-%m-%d %H:%M').astimezone()
                    except ValueError:
                        missing.append(f"{entry} ({owner}): can't read In flight item {item!r}")
                        continue
                    runs.append({**base, 'definition': int(match[2]), 'after': after})
            parent = team_downtime.NESTED_UNDER.search(text or '')
            seen = {entry}
            while wait and not field and parent and parent[1] not in seen:
                # A nested WIP has no header; its headed ancestor carries the field (S-IF-2).
                seen.add(parent[1])
                field = fields.get(parent[1], '')
                parent = None if field else team_downtime.NESTED_UNDER.search(_wip_text(path, parent[1]))
            if wait and not field:
                missing.append(f'{entry} ({owner}) waits on {wait[1]} with no In flight field: add its run, or the '
                               "heartbeat can't watch it overnight")
    return runs, missing


def _wip_text(work_path, entry):
    try:
        return (Path(work_path).parent / 'wip' / f'wip-{entry}.md').read_text(encoding='utf-8-sig')
    except OSError:
        return ''


def _project_url(item, dev):
    org, name = item['project'] or _default_project(dev)
    return f"https://dev.azure.com/{urllib.parse.quote(org, safe='')}/{urllib.parse.quote(name, safe='')}"


def _default_project(dev):
    from dev_cli.dev import pipeline as pipelines  # pylint: disable=import-outside-toplevel
    return pipelines.project(types.SimpleNamespace(project=None), dev)


def poll(item, dev):
    """The wake line for an in-flight run that failed or can't be read; None while it runs, queues, succeeds, or
    hasn't started."""
    where = f"{item['entry']} ({item['owner']})"
    name = f"run {item['run']}" if 'run' in item else f"runs of {item['definition']}"
    try:
        url = _project_url(item, dev)
        if 'run' in item:
            builds = [dev._ado_request('GET', f"{url}/_apis/build/builds/{item['run']}?api-version={API}")]  # pylint: disable=protected-access
        else:
            since = item['after'].astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            listed = dev._ado_request('GET', f"{url}/_apis/build/builds?definitions={item['definition']}"  # pylint: disable=protected-access
                                             f'&minTime={since}&api-version={API}')
            builds = listed.get('value') if isinstance(listed, dict) else None
        if not isinstance(builds, list) or not all(isinstance(build, dict) and 'id' in build for build in builds):
            raise ValueError('unexpected response')
    except (OSError, ValueError, KeyError, TypeError) as error:
        return f"{where}: can't see {name}: {error}"
    for build in builds:
        if build.get('status') == 'completed' and build.get('result') in FAILED:
            return (f"{where}: run {build['id']} {build['result']}{' (Prod)' if item['prod'] else ''}: "
                    f"{url}/_build/results?buildId={build['id']}")
    return None


def main(heartbeat, arguments):
    """`ai off-hours status|dry-run`: whether the team is on or off hours, why, what teammates work on off hours, and
    the in-flight list; `dry-run` prints what a heartbeat run at the start of off hours would send, sending nothing."""
    parser = argparse.ArgumentParser(prog='ai off-hours', description="Whether it's off hours, and why.")
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('status', help='On or off hours and why, the off-hours scope, and the in-flight list')
    actions.add_parser('dry-run', help='Print what the heartbeat would send at the start of off hours; send nothing')
    args = parser.parse_args(list(arguments))
    if args.action == 'dry-run':
        return heartbeat.run(dry=True)
    state = heartbeat.saved()
    if state:
        print(f"{'on' if state.get('on') else 'off'} hours ({state.get('reason')}), as of the heartbeat's run at "
              f"{team_hourly.clock(datetime.fromisoformat(state['lastRun']))}")
    else:
        print('hours unknown: the heartbeat has not run with off hours yet')
    print(f"off hours, teammates work on {SCOPES.get(heartbeat.scope, heartbeat.scope)} "
          f'(ai.teamTick offHoursScope {heartbeat.scope})')
    runs, missing = in_flight(heartbeat.lists)
    for item in runs:
        what = f"run {item['run']}" if 'run' in item else (f"any run of {item['definition']} after "
                                                          f"{team_hourly.clock(item['after'])}")
        print(f"in flight: {item['entry']} ({item['owner']}): {what}{' (Prod)' if item['prod'] else ''}")
    for line in missing:
        print(f'not watched: {line}')
    return 0

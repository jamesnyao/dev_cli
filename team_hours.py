"""Off hours (James, December 18 18:02: "keep the most important bits of this working ... I would like the
opportunity to engage with y'all at a minutes notice"). `hours` says whether the team is on James's clock. The
keepalive's scheduled `check --repair` then runs the tick as plain code (`Keepalive.run`): on hours it messages the
tick's runner only when the tick prints something; off hours it holds the tick's lines for the morning message and
messages the lead only for a wake line. Every message goes through `team_watchdog.send`, so it opens with
"Watchdog:": code, never James, never an approval."""

import argparse
from datetime import datetime, time, timedelta, timezone
import json
import re
import types
import urllib.parse

import app_bridge
import team
import team_downtime
import team_hourly
import team_tick
import team_watchdog
import work_check

START, END = time(8), time(17)  # James, December 18 18:26: "change it to eight a.m. instead of nine am"
IDLE = timedelta(minutes=60)  # 18:04: "end of day is ... like an hour after I go idle"
GAP = timedelta(minutes=15)
# With the keepalive, its task runs every minute for the proxy-mode nudge, and the full check (repairs and the tick)
# once this much has passed since the last; the slack keeps a run that starts a little early from skipping a cycle.
FULL = timedelta(minutes=4, seconds=30)
STUCK = timedelta(minutes=10)
SCOPES = {'p1-in-flight': 'P0 and P1 work and runs in flight', 'queue': 'their queues, quietly'}
WAIT = re.compile(r'^(rollout|policy) \((.*)\) since ')
# One item of a WIP header's `In flight:` field; several are joined by "; ".
IN_FLIGHT = re.compile(r'run (\d+)|any run of (\d+) after (\d{4}-\d{2}-\d{2} \d{2}:\d{2})')
FAILED = ('failed', 'canceled', 'partiallySucceeded')
CURRENT = ('hourly', 'presence:', 'proxy:')  # tick lines about the moment, not news for the morning
API = '7.1'


def hours(now, james, eod=False):
    """(on, reason). Working days are on from 8:00 AM to the later of 5:00 PM or 60 minutes after James's last
    activity; weekends and EOD (the ledger's State) are off; James active within 60 minutes is on at any time."""
    local = now.astimezone()
    if james and now - james < IDLE:
        return True, f'James active at {team_hourly.clock(james)}'
    if eod:
        return False, 'EOD'
    if local.weekday() >= 5:
        return False, 'weekend'
    if local.time() < START:
        return False, 'before 8:00 AM'
    if local.time() < END:
        return True, 'working hours'
    return False, 'after 5:00 PM' + (f', James last active {team_hourly.clock(james)}' if james else '')


def james_activity(rows, channels, root, acted=None):
    """When James last wrote in any member's session (his relay's messages count, by `team_watchdog.relay_headers`)
    or took a James-only action on a team PR (`acted`); None when never. Code's messages never count
    (`team_watchdog.CODE_OPENINGS`)."""
    headers = team_watchdog.relay_headers(channels)
    stamps = [team_watchdog.last_user_message(root / row['id'] / 'events.jsonl', headers) for row in rows]
    return max(filter(None, [*stamps, acted]), default=None)


def in_flight(lists):
    """(runs, missing): each run a WIP's `In flight:` header field names, as "run <id>" or "any run of <definition>
    after <yyyy-mm-dd HH:MM>" (several joined by "; "), in the default ADO project. `missing` has a line for each WIP
    that waits on `rollout (...)` or `policy (...)` with no such field, or with an item it can't parse, and for each
    WIP that can't be read."""
    runs, missing = [], []
    for path, kind in lists.items():
        if kind != 'work':
            continue
        for entry, header, text in team_downtime.active_wips(path):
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
                    runs.append({**base, 'definition': int(match[2]),
                                 'after': datetime.strptime(match[3], '%Y-%m-%d %H:%M').astimezone()})
            if wait and not field:
                missing.append(f'{entry} ({owner}) waits on {wait[1]} with no In flight field: add its run, or the '
                               "keepalive can't watch it overnight")
    return runs, missing


def _project_url(item, dev):
    org, name = item['project'] or _default_project(dev)
    return f"https://dev.azure.com/{urllib.parse.quote(org, safe='')}/{urllib.parse.quote(name, safe='')}"


def _default_project(dev):
    import pipelines  # pylint: disable=import-outside-toplevel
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


def _taken(path, since):
    """Whether the session has taken a "Watchdog:" message (its user.message event) at or after `since`."""
    for event in team_watchdog.session_events(path, 'user.message'):
        content = str((event.get('data') or {}).get('content', ''))
        if content.startswith(team_watchdog.PREFIX) and team.event_time(event['timestamp']) >= since:
            return True
    return False


def _failed_repairs(since):
    """Repairs logged after `since` that failed."""
    return [fields for when, fields in team_watchdog.repairs() if when > since and 'failed' in fields[4]]


class Keepalive:  # pylint: disable=too-many-instance-attributes
    """The keepalive's tick run, from `ai.teamTick`: `presence` is the lead it wakes, `via` the relay that reaches
    James, the roster's `scheduled` member the tick's runner, and `offHoursScope` what teammates work on off hours."""

    def __init__(self, config, dev, agents, metrics=None, hourly=None, send=team_watchdog.send):  # pylint: disable=too-many-arguments
        ai = config.get('ai', {})
        self.options, self.roster = ai.get('teamTick') or {}, ai.get('team') or {}
        self.members = team.members(self.roster, agents, list(team.roster(self.roster)))
        self.lists = work_check.configured(config.get('workLists') or {}, dev.expand_config_path)
        self.work_lists, self.dev, self.agents = config.get('workLists'), dev, agents
        self.metrics, self.hourly, self.send = metrics, hourly, send
        self.lead = self.options.get('presence')
        self.runner = next((member for member, spec in self.members.items() if spec.get('scheduled')), None)
        self.proxies = [spec['session'] for name in self.options.get('via', [])
                        if (spec := self.members.get(name, {})).get('location') == 'cloud' and spec.get('session')]
        self.scope = self.options.get('offHoursScope', 'p1-in-flight')

    @staticmethod
    def saved():
        try:
            state = json.loads((team_watchdog.state_dir() / 'hours.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}
        return state if isinstance(state, dict) else {}

    @staticmethod
    def _save(state):
        folder = team_watchdog.state_dir()
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'hours.json').write_text(json.dumps(state, indent=2), encoding='utf-8')

    def full_due(self, now=None):
        """Whether this minute's run is also the full check: none finished within `FULL`."""
        last = team_watchdog.last_checked()
        return last is None or (now or datetime.now(timezone.utc)) - last >= FULL

    def nudge(self, now=None):
        """Every minute, while the state file's `Proxy:` line is on: message the lead once per gap when
        `team_tick.proxy_line` says James is owed an update or the call has ended (James, December 18 18:43-18:44:
        "why was it late?"). The gap closes when the line clears. Returns 1 when the send failed."""
        now = now or datetime.now(timezone.utc)
        github, via = app_bridge.github_command(), self.options.get('via', [])
        rows = team.newest_sessions(github, [self.lead, *via], self.members)
        row, record = rows.get(self.lead), team_watchdog.state_dir() / 'nudge.json'
        if not row:
            return 0
        channels = {rows[name]['id']: self.members[name]['name'] for name in via if rows.get(name)}
        line = team_tick.proxy_line(self.dev.expand_config_path(self.options['state']),
                                    self.members[self.lead]['name'], row, channels, team.session_root(), now)
        if not line:
            record.unlink(missing_ok=True)
            return 0
        if record.exists():
            return 0
        if self.send(github, row['id'], 'proxy mode: ' + line.removeprefix('proxy: ')).returncode:
            return 1
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(now.isoformat(), encoding='utf-8')
        return 0

    def scoped(self, jobs):
        """(jobs, asleep) for the repair: off hours with the p1-in-flight scope, each member's jobs are only her P0
        and P1 work and runs in flight, and a member with none is not woken."""
        if self.saved().get('on', True) or self.scope != 'p1-in-flight':
            return jobs, ()
        keep = {entry for entry, header, _ in self._wips() if (header or {}).get('Priority') in ('P0', 'P1')}
        keep |= {item['entry'] for item in in_flight(self.lists)[0]}
        jobs = {member: [entry for entry in entries if entry in keep] for member, entries in (jobs or {}).items()}
        return jobs, {member for member, entries in jobs.items() if not entries}

    def _wips(self):
        return [wip for path, kind in self.lists.items() if kind == 'work' for wip in team_downtime.active_wips(path)]

    def run(self, now=None, dry=False):  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
        """One keepalive run: the tick, then this run's messages. `dry` prints each message instead of sending it,
        treats now as the start of off hours, and changes no state. Returns 1 when a send failed."""
        now = now or datetime.now(timezone.utc)
        github, state = app_bridge.github_command(), {} if dry else self.saved()
        found = team.live_survey(self.members, github, self.agents)
        rows = {member: entry['row'] for member, entry in found['members'].items() if entry['row']}
        channels = {rows[name]['id']: self.members[name]['name']
                    for name in self.options.get('via', []) if rows.get(name)}
        eod = team_watchdog.ledger_state(self.work_lists, self.dev.expand_config_path) == 'EOD'
        james = james_activity(rows.values(), channels, team.session_root())
        on, reason = (False, 'dry run: the start of off hours') if dry else hours(now, james, eod)
        lines, acted = team_tick.run(self.roster, self.options, self.agents, self.work_lists,
                                     self.dev.expand_config_path, new=not dry, caller=team_tick.KEEPALIVE,
                                     dev=self.dev, metrics=self.metrics, hourly=self.hourly if on else None,
                                     found=found)
        if acted and not dry:
            on, reason = hours(now, max(filter(None, [james, acted])), eod)
        was = state.get('on')
        failed = 0
        if was is False and state.get('lastRun'):
            last = datetime.fromisoformat(state['lastRun'])
            if now - last > GAP:
                state.setdefault('held', []).append(f'keepalive gap: no run from {team_hourly.clock(last)} to '
                                                    f'{team_hourly.clock(now)}')

        def deliver(member, text, session=None):
            nonlocal failed
            session = session or (rows.get(member) or {}).get('id')
            if dry:
                print(f"would send {member or 'proxy'}: {team_watchdog.PREFIX} {text}")
                return True
            sent = bool(session) and self.send(github, session, text).returncode == 0
            failed |= not sent
            return sent

        def wake(text):
            if deliver(self.lead, text):
                state['leadWake'] = {'at': now.isoformat(), 'text': text}

        if on:
            if was is False:
                held = state.get('held', [])
                if held:
                    deliver(self.runner, 'held off hours:\n' + '\n'.join(f'- {line}' for line in held))
                if reason.startswith('James'):
                    wake(f'{reason}: on hours again.')
            state = {'on': True, 'reason': reason}
            if lines:
                deliver(self.runner, f'tick at {team_hourly.clock(now)}:\n' + '\n'.join(lines))
        else:
            runs, missing = in_flight(self.lists)
            woken = state.get('woken', {})
            new = []
            if was is not False:
                new += missing
            polled = [line for item in runs if (line := poll(item, self.dev))]
            new += polled
            if runs:
                new += [line for line in team_watchdog.power_lines() if 'restart' in line]
            repairs = _failed_repairs(datetime.fromisoformat(state['lastRun']) if state.get('lastRun') else now)
            # A credential that fails matters overnight only while it blinds the in-flight polls.
            new += [f"can't repair {member}: {action} {session} {result}"
                    for _, member, action, session, result in repairs if member != 'credentials' or runs]
            fresh = [line for line in new if line not in woken]
            if fresh:
                wake('off hours:\n' + '\n'.join(f'- {line}' for line in fresh))
                woken.update({line: now.isoformat() for line in fresh})
            urgent = [line for line in fresh if '(Prod)' in line and 'can\'t see' not in line]
            urgent += [line for line in fresh for member in [self.lead]
                       if line.startswith(f"can't repair {member}:")]
            stuck = state.get('leadWake')
            if stuck and not stuck.get('escalated') and now - datetime.fromisoformat(stuck['at']) >= STUCK:
                path = team.session_root() / (rows.get(self.lead) or {}).get('id', '-') / 'events.jsonl'
                if not _taken(path, datetime.fromisoformat(stuck['at'])):
                    urgent.append(f"the lead hasn't taken this in 10 minutes: {stuck['text']}")
                stuck['escalated'] = True
            for session in self.proxies if urgent else ():
                deliver(None, 'for James, off hours:\n' + '\n'.join(f'- {line}' for line in urgent), session)
            held = state.get('held', [])
            held += [line for line in lines if not line.startswith(CURRENT) and line not in held]
            state.update(on=False, reason=reason, woken=woken, held=held)
            if dry:
                print(f"would hold for the morning: {len(held)} line(s)" + ''.join(f'\n  {line}' for line in held))
        state['lastRun'] = now.isoformat()
        if not dry:
            self._save(state)
        return 1 if failed else 0


def main(keepalive, arguments):
    """`ai team hours`: whether the team is on or off hours, why, what teammates work on off hours, and the in-flight
    list; `--dry-run` prints what a keepalive run at the start of off hours would send, sending nothing."""
    parser = argparse.ArgumentParser(prog='ai team hours', description='On or off hours, and the in-flight list.')
    parser.add_argument('--dry-run', action='store_true',
                        help='Print what the keepalive would send at the start of off hours; send nothing')
    args = parser.parse_args(list(arguments))
    if args.dry_run:
        return keepalive.run(dry=True)
    state = keepalive.saved()
    if state:
        print(f"{'on' if state.get('on') else 'off'} hours ({state.get('reason')}), as of the keepalive's run at "
              f"{team_hourly.clock(datetime.fromisoformat(state['lastRun']))}")
    else:
        print('hours unknown: the keepalive has not run with off hours yet')
    print(f"off hours, teammates work on {SCOPES.get(keepalive.scope, keepalive.scope)} "
          f'(ai.teamTick offHoursScope {keepalive.scope})')
    runs, missing = in_flight(keepalive.lists)
    for item in runs:
        what = f"run {item['run']}" if 'run' in item else (f"any run of {item['definition']} after "
                                                          f"{team_hourly.clock(item['after'])}")
        print(f"in flight: {item['entry']} ({item['owner']}): {what}{' (Prod)' if item['prod'] else ''}")
    for line in missing:
        print(f'not watched: {line}')
    return 0

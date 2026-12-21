"""Off hours: the most important work keeps going, and the user can reach the team at a minute's notice. `hours`
says whether the team is on the user's clock. The
session heartbeat's scheduled run then runs the work monitor as plain code (`Heartbeat.run`): on hours it messages
the lead only when the monitor prints something; off hours it holds the monitor's lines for the morning message and
messages the lead only for a wake line. Every message goes through `team_watchdog.send`, so it opens with its
service's name: code, never the user, never an approval."""

import argparse
import base64
from datetime import datetime, time, timedelta, timezone
import html
import json
import os
from pathlib import Path
import re
import subprocess
import types
import urllib.parse

from dev_cli.ai import teammate as team
from dev_cli.ai import proxy_monitor as team_calls
from dev_cli.ai import status_update as team_hourly
from dev_cli.ai import work_monitor as team_tick
from dev_cli.ai import session_heartbeat_pager as team_timers
from dev_cli.ai import app as app_bridge
from dev_cli.ai import stats_downtime as team_downtime
from dev_cli.core import user as team_user
from dev_cli.ai import _session_runtime as team_watchdog
from dev_cli.dev import work as work_check

START, END = time(8), time(17)
IDLE = timedelta(minutes=60)  # 18:04: "end of day is ... like an hour after I go idle"
GAP = timedelta(minutes=15)
# With the heartbeat, its task runs every minute for the status updates, and the full run (repairs and the monitors)
# once this much has passed since the last; the slack keeps a run that starts a little early from skipping a cycle.
FULL = timedelta(minutes=4, seconds=30)
STUCK = timedelta(minutes=10)
SCOPES = {'p1-in-flight': 'P0 and P1 work and runs in flight', 'queue': 'their queues, quietly'}
WAIT = re.compile(r'^(rollout|policy) \((.*)\) since ')
IN_FLIGHT = work_check.IN_FLIGHT_ITEM  # one item of a WIP header's `In flight:` field
FAILED = ('failed', 'canceled', 'partiallySucceeded')
CURRENT = ('hourly', 'presence:')  # tick lines about the moment, not news for the morning
DURATION = re.compile(r'\b\d+[dhm](?:\d+[hm])*\b')  # "idle 61m", "4d18h": what a repeated line changes each run
ACTIVE = timedelta(minutes=10)  # actively chatting with the team
EVERY = timedelta(minutes=5)  # 18:17: "So when I'm active every five minutes, when I'm not every forty five minutes"
# At the PC, an update shows as a toast under Windows PowerShell's app ID, which Windows shows toasts for out of the
# box; a toast writes nothing into any session, so it starts no turn.
TOAST_APP = r'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
TOAST = """$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{app}')
if ([int]$notifier.Setting -ne 0) {{ [Console]::Error.Write("toasts are $($notifier.Setting)"); exit 3 }}
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml([IO.File]::ReadAllText('{xml}', [Text.Encoding]::UTF8))
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
$toast.Tag = 'status'
$toast.Group = 'team'
$notifier.Show($toast)
"""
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


def user_activity(rows, channels, root, acted=None):
    """When the user last wrote in any member's session (their relay's messages count, by
    `team_watchdog.relay_headers`) or took an action only they take on a team PR (`acted`); None when never. Code's
    messages never count (`team_watchdog.CODE_OPENINGS`)."""
    headers = team_watchdog.relay_headers(channels)
    stamps = [team_watchdog.last_user_message(root / row['id'] / 'events.jsonl', headers) for row in rows]
    return max(filter(None, [*stamps, acted]), default=None)


def typed_at_pc(rows, root):
    """When the user last typed straight into a member's session, which only happens at the PC, or None; their relay's
    messages and code's never count."""
    return max(filter(None, (team_watchdog.last_user_message(root / row['id'] / 'events.jsonl') for row in rows)),
               default=None)


def show_at_pc(text, run=subprocess.run):
    """Show `text` at the PC as a silent toast that replaces the last update's; clicking it opens the full text.
    Returns the completed process: nonzero when it can't show (not Windows, or toasts are off for `TOAST_APP`)."""
    if os.name != 'nt':
        return subprocess.CompletedProcess([], 1, '', 'toasts need Windows')
    folder = team_watchdog.state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    full, xml = folder / 'update-latest.txt', folder / 'update-latest.xml'
    full.write_text(text, encoding='utf-8')
    title, _, body = text.strip().partition('\n')
    lines = f'<text>{html.escape(title)}</text>' + (f'<text>{html.escape(body.strip())}</text>' if body.strip() else '')
    xml.write_text(f'<toast activationType="protocol" launch="{html.escape(full.as_uri())}"><visual>'
                   f'<binding template="ToastGeneric">{lines}</binding></visual><audio silent="true"/></toast>',
                   encoding='utf-8')
    script = TOAST.format(app=TOAST_APP, xml=str(xml).replace("'", "''"))
    return run(['powershell.exe', '-NoProfile', '-NonInteractive', '-EncodedCommand',
                base64.b64encode(script.encode('utf-16-le')).decode('ascii')], capture_output=True, text=True,
               errors='replace', timeout=60, check=False, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def _at_pc_first(github, session, text):
    """`Hourly.send`'s transport while the user is at the PC: the toast, or the relay's chat when it can't show,
    including when PowerShell times out or a file can't be written."""
    try:
        shown = show_at_pc(text)
    except (OSError, subprocess.SubprocessError) as error:
        shown = subprocess.CompletedProcess([], 1, '', str(error))
    return shown if shown.returncode == 0 else app_bridge.send_message(github, session, text)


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


def _hold(held, lines):
    """`held` with `lines` added, each entry [line, times]: a line that repeats a held one but for its durations
    replaces it, so only the newest stays, counted. A plain line from older state counts once."""
    held = [entry if isinstance(entry, list) else [entry, 1] for entry in held]
    for line in lines:
        same = next((entry for entry in held if DURATION.sub('#', entry[0]) == DURATION.sub('#', line)), None)
        if same:
            same[:] = [line, same[1] + 1]
        else:
            held.append([line, 1])
    return held


def _shown(held):
    """The held lines as the morning message lists them, each repeated one with its count."""
    return [f'{line} ({times} times)' if times > 1 else line for line, times in _hold(held, [])]


def _key(line):
    """A wake line's identity, without error text, which can change each run: a can't-see line is the run it names,
    and a can't-repair line the repair that failed."""
    where, sep, rest = line.partition(": can't see ")
    if sep:
        return where + sep + rest.split(':')[0]
    where, sep, rest = line.partition("can't repair ")
    return where + sep + rest.partition(' failed')[0] if sep else line


def _taken(path, since):
    """Whether the session has taken a "Watchdog:" message sent at or after `since`: it arrived (its user.message) and
    a turn ended after it (S-KA-4)."""
    arrived = None
    for event in team_watchdog.session_events(path, 'user.message', 'assistant.turn_end'):
        at = team.event_time(event['timestamp'])
        if event['type'] == 'user.message':
            content = str((event.get('data') or {}).get('content', ''))
            if arrived is None and content.startswith(team_watchdog.CODE_OPENINGS) and at >= since:
                arrived = at
        elif arrived is not None and at > arrived:
            return True
    return False


def _failed_repairs(since):
    """Repairs logged after `since` that failed."""
    return [fields for when, fields in team_watchdog.repairs() if when > since and 'failed' in fields[4]]


class Heartbeat:  # pylint: disable=too-many-instance-attributes
    """The session heartbeat's monitor run, from `ai.teamTick`: `presence` is the lead it wakes, `via` the relay that
    reaches the user, and `offHoursScope` what teammates work on off hours."""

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
        # ai.teamTimers: the timed checks (`team_timers`), and `watch`, who hears that the heartbeat itself failed.
        self.timers = ai.get('teamTimers') or {}
        self.watchers = self.timers.get('watch') or [self.lead]

    @staticmethod
    def saved():
        return team_timers.load_state('hours.json')

    @staticmethod
    def _save(state):
        team_timers.save_state('hours.json', state)

    def guarded(self, step, now=None):
        """Run a heartbeat step (`run` or `status`); on any error, print it and tell the lead once per failing stretch,
        and proxy too off hours, so a broken run never silences the night (S-KA-1). True when it ran."""
        # One record per step: a status step that succeeds every minute never clears a failing run's (S-KA-7).
        name = re.sub(r'\W+', '', step.__name__) or 'step'
        now, record = now or datetime.now(timezone.utc), team_watchdog.state_dir() / f'failed-{name}.txt'
        try:
            step()
        except Exception as error:  # pylint: disable=broad-exception-caught
            print(f'heartbeat run failed: {error!r}')
            if not record.exists():
                github = app_bridge.github_command()
                text = f'heartbeat run failed at {team_hourly.clock(now)}: {error!r}'
                rows = team.newest_sessions(github, self.watchers, self.members)
                results = [self.send(github, rows[name]['id'], text).returncode == 0  # every watcher, no short cut
                           for name in self.watchers if rows.get(name)]
                told = any(results)
                for session in self.proxies if not self.saved().get('on', True) or not told else ():
                    note = f'for {team_user.name()}, off hours:\n- {text}'
                    told = self.send(github, session, note).returncode == 0 or told
                if told:
                    record.parent.mkdir(parents=True, exist_ok=True)
                    record.write_text(now.isoformat(), encoding='utf-8')
            return False
        record.unlink(missing_ok=True)
        return True

    def calls(self, github, now):
        """The group-call check's mismatch lines (`team_calls`), or why it couldn't run."""
        try:
            return team_calls.mismatches(github, self.proxies[0], now) if self.proxies else []
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            return [f'call check failed: {error}']

    def lead_session(self):
        """The lead's live session ID, or None."""
        rows = team.newest_sessions(app_bridge.github_command(), [self.lead], self.members)
        return (rows.get(self.lead) or {}).get('id')

    def full_due(self, now=None):
        """Whether this minute's run is also the full check: none finished within `FULL`."""
        last = team_watchdog.last_checked()
        return last is None or (now or datetime.now(timezone.utc)) - last >= FULL

    def status(self, now=None):
        """Every minute, while the user is active (`user_activity` within 10 minutes): send them the lines written
        with `ai status-update add` since the last send, at most every 5 minutes, with the hourly's lint and send
        path, opening like the hourly: as a toast at the PC when their newest message was typed there
        (`typed_at_pc`), otherwise, or when the toast can't show, through their relay. No new lines: one short
        "No changes since" line, so a quiet cycle still shows they missed nothing. Returns 1 when a send failed."""
        now = now or datetime.now(timezone.utc)
        github, via = app_bridge.github_command(), self.options.get('via', [])
        rows = {member: row for member, row in team.newest_sessions(github, list(self.members), self.members).items()
                if row}
        channels = team_watchdog.user_channels(rows, self.members, via)
        user = user_activity(rows.values(), channels, team.session_root())
        typed = typed_at_pc(rows.values(), team.session_root())
        record = team_watchdog.state_dir() / 'update-sent.json'
        last = team_hourly.last_sent(record)
        if not user or now - user >= ACTIVE or (last and now - last < EVERY) or not self.hourly:
            return 0
        since = last or now - ACTIVE
        lines = [entry for entry in updates() if entry[0] > since]
        opening = f'{team_hourly.OPENING} {team_hourly.clock(now)}.'
        if lines:
            text = '\n'.join([opening, '', *(f'- {team_hourly.clock(at)}: {line}' for at, line in lines)]) + '\n'
        else:
            text = f'{opening} No changes since {team_hourly.clock(since)}.\n'
        transport = _at_pc_first if typed and typed >= user else app_bridge.send_message
        sent, detail = self.hourly().send(now, text, path=record, send=transport)
        if not sent:
            print(f'status update: {detail}')
        return 0 if sent else 1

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
        """One heartbeat run: the work monitor, then this run's messages. `dry` prints each message instead of sending
        it, treats now as the start of off hours, and changes no state. Returns 1 when a send failed."""
        now = now or datetime.now(timezone.utc)
        github, state = app_bridge.github_command(), {} if dry else self.saved()
        found = team.live_survey(self.members, github, self.agents)
        rows = {member: entry['row'] for member, entry in found['members'].items() if entry['row']}
        channels = team_watchdog.user_channels(rows, self.members, self.options.get('via', []))
        eod = team_watchdog.ledger_state(self.work_lists, self.dev.expand_config_path) == 'EOD'
        user = user_activity(rows.values(), channels, team.session_root())
        on, reason = (False, 'dry run: the start of off hours') if dry else hours(now, user, eod)
        lines, acted = team_tick.run(self.roster, self.options, self.agents, self.work_lists,
                                     self.dev.expand_config_path, new=not dry, caller=team_tick.HEARTBEAT,
                                     dev=self.dev, metrics=self.metrics, hourly=self.hourly if on else None,
                                     found=found)
        if acted and not dry:
            on, reason = hours(now, max(filter(None, [user, acted])), eod)
        was = state.get('on')
        failed = 0
        if was is False and state.get('lastRun'):
            last = datetime.fromisoformat(state['lastRun'])
            if now - last > GAP:
                state['held'] = _hold(state.get('held', []), [f'heartbeat gap: no run from {team_hourly.clock(last)} '
                                                              f'to {team_hourly.clock(now)}'])

        def deliver(member, text, session=None, opening=team_watchdog.WORK):
            nonlocal failed
            session = session or (rows.get(member) or {}).get('id')
            if dry:
                print(f"would send {member or 'proxy'}: {opening} {text}")
                return True
            sent = bool(session) and self.send(github, session, text, opening).returncode == 0
            failed |= not sent
            return sent

        def wake(text):
            if not deliver(self.lead, text):
                return False
            state['leadWake'] = {'at': now.isoformat(), 'text': text}
            return True

        calls = [] if dry else self.calls(github, now)
        if on:
            held = state.get('held', [])
            shown = '\n'.join(f'- {line}' for line in _shown(held))
            if held and not deliver(self.lead, f'held off hours:\n{shown}'):
                state['held'] = held  # kept until it reaches her
            else:
                state.pop('held', None)
            if was is False and reason.startswith(team_user.name()):
                wake(f'{reason}: on hours again.')
            state = {'on': True, 'reason': reason, **({'held': state['held']} if 'held' in state else {})}
            if lines:
                deliver(self.lead, f'at {team_hourly.clock(now)}:\n' + '\n'.join(lines))
            if calls:
                deliver(self.lead, f'at {team_hourly.clock(now)}:\n' + '\n'.join(calls),
                        opening=team_watchdog.PROXY_MONITOR)
            for member, text in team_timers.checks(self.timers, self.lists, self.dev, now) if self.timers else ():
                deliver(member, text)
        else:
            runs, missing = in_flight(self.lists)
            woken = state.get('woken', {})
            new = []
            new += missing  # every off run: a field mistyped at 11 PM still wakes the lead, once (S-KA-6)
            polled = [line for item in runs if (line := poll(item, self.dev))]
            new += polled
            if runs:
                new += [line for line in team_watchdog.power_lines() if 'restart' in line]
            repairs = _failed_repairs(datetime.fromisoformat(state['lastRun']) if state.get('lastRun') else now)
            # A credential that fails matters overnight only while it blinds the in-flight polls.
            new += [f"can't repair {member}: {action} {session} {result}"
                    for _, member, action, session, result in repairs if member != 'credentials' or runs]
            fresh = [line for line in new if _key(line) not in woken]
            urgent = [line for line in fresh if '(Prod)' in line and 'can\'t see' not in line]
            urgent += [line for line in fresh if line.startswith(f"can't repair {self.lead}:")]
            if fresh and wake('off hours:\n' + '\n'.join(f'- {line}' for line in fresh)):
                woken.update({_key(line): now.isoformat() for line in fresh})
            elif fresh:
                # A wake that didn't reach the lead is the stuck-lead case: the user hears it now, and the lead's wake
                # is tried again next run (S-KA-2).
                urgent += [f"couldn't reach the lead: {line}" for line in fresh
                           if _key(f"couldn't reach the lead: {line}") not in state.get('told', {})]
            stuck = state.get('leadWake')
            if stuck and not stuck.get('escalated') and now - datetime.fromisoformat(stuck['at']) >= STUCK:
                path = team.session_root() / (rows.get(self.lead) or {}).get('id', '-') / 'events.jsonl'
                if not _taken(path, datetime.fromisoformat(stuck['at'])):
                    urgent.append(f"the lead hasn't taken this in 10 minutes: {stuck['text']}")
                stuck['escalated'] = True
            told = state.get('told', {})
            urgent = [line for line in urgent if _key(line) not in told]
            note = f'for {team_user.name()}, off hours:\n' + '\n'.join(f'- {line}' for line in urgent)
            sent = [deliver(None, note, session)
                    for session in self.proxies] if urgent else []
            if any(sent):
                told.update({_key(line): now.isoformat() for line in urgent})
            held = _hold(state.get('held', []), [line for line in lines + calls if not line.startswith(CURRENT)])
            state.update(on=False, reason=reason, woken=woken, held=held, told=told)
            if dry:
                shown = ''.join(f'\n  {line}' for line in _shown(held))
                print(f'would hold for the morning: {len(held)} line(s){shown}')
        state['lastRun'] = now.isoformat()
        if not dry:
            self._save(state)
        return 1 if failed else 0


UPDATE_USAGE = ('usage: ai status-update add "<text>": one plain line for the user, sent within 5 minutes while '
                'they are active, such as ai status-update add "PR 123 merged"')


def updates_path():
    return team_watchdog.state_dir() / 'updates.jsonl'


def updates():
    """(time, text) for each line `ai status-update add` recorded; an unreadable line is skipped."""
    found = []
    try:
        lines = updates_path().read_text(encoding='utf-8').splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            entry = json.loads(line)
            found.append((datetime.fromisoformat(entry['at']), str(entry['text'])))
        except (ValueError, KeyError, TypeError):
            continue
    return found


def update(hourly, text, now=None, lead=None):
    """`ai status-update add "<text>"`: one line for the user, in plain words, when something lands, is decided or
    blocks. It must pass the hourly's brief lint, and is recorded stamped from the clock; the heartbeat sends it while
    they are active. With `lead` (a callable giving the lead's live session ID), only that session may
    record."""
    now, text = now or datetime.now(timezone.utc), ' '.join(text.split())
    if text in ('-h', '--help'):
        print(UPDATE_USAGE)
        return 0
    if lead is not None and (not (caller := os.environ.get(team_tick.RUNNER_ENV)) or caller != lead()):
        # Only the lead curates what reaches the user; a teammate sends her the news instead.
        raise ValueError('only the lead records status lines for the user; send her your news instead')
    if not text or text.startswith('-'):
        # An option-like line is a mistyped command, never news for the user.
        raise ValueError(f'ai status-update add records one line for the user; {UPDATE_USAGE}')
    findings = hourly().check(f'- {text}\n')
    if findings:
        print(f'not recorded: the brief lint flags it:\n{findings}')
        return 1
    path = updates_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps({'at': now.isoformat(timespec='seconds'), 'text': text}) + '\n')
    print(f'recorded at {team_hourly.clock(now)}; it goes to the user within 5 minutes while they are active')
    return 0


def status_update(arguments, hourly, lead=None, lint=None, now=None):
    """`ai status-update add|list|send|lint`: the lines in the user's 5- and 45-minute updates. `hourly()` gives the
    `team_hourly.Hourly` that drafts and sends them, `lead()` the lead's live session (only it adds), and
    `lint(file)` runs the brief lint."""
    parser = argparse.ArgumentParser(prog='ai status-update', description="The lines in the user's 5- and 45-minute "
                                                                          'updates.')
    actions = parser.add_subparsers(dest='action', required=True)
    adding = actions.add_parser('add', help='Record one plain line for the user, sent within 5 minutes while they '
                                            "are active (the lead's session only)")
    adding.add_argument('text', nargs='+', help='The line, in plain words')
    actions.add_parser('list', help="Print today's lines, whether each went out, and the 45-minute draft")
    sending = actions.add_parser('send', help='Send the 45-minute status now, linted and recorded')
    sending.add_argument('--file', metavar='FILE', help="Send this text instead of the draft; it opens like the "
                                                        "draft, with the time")
    linting = actions.add_parser('lint', help="Check a brief for the user against the brief lint's rules")
    linting.add_argument('file', nargs='?', help='The brief as UTF-8 text; stdin without it')
    args = parser.parse_args(list(arguments))
    now = now or datetime.now(timezone.utc)
    if args.action == 'add':
        return update(hourly, ' '.join(args.text), now, lead)
    if args.action == 'lint':
        return lint(args.file)
    if args.action == 'send':
        text = Path(args.file).read_text(encoding='utf-8-sig') if args.file else None
        sent, detail = hourly().send(now, text)
        print(detail)
        return 0 if sent else 1
    last = team_hourly.last_sent(team_watchdog.state_dir() / 'update-sent.json')
    today = [(at, text) for at, text in updates() if at.astimezone().date() == now.astimezone().date()]
    for at, text in today:
        print(f"{team_hourly.clock(at)}  {'sent' if last and at <= last else 'queued'}  {text}")
    if not today:
        print('no lines today')
    print('\n45-minute draft:\n' + hourly().draft(now), end='')
    return 0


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

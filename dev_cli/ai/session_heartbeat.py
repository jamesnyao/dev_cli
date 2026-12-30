"""`ai session-heartbeat`: `run` is the scheduled pass, which checks every teammate's session and repairs it
while the team runs, and its scheduled task: `ai session-heartbeat install`, `status` and `uninstall` keep the
`ai session-heartbeat run` pass in Windows Task Scheduler as the "session-heartbeat" task, which runs through
`_session_runtime.scheduled`. `Heartbeat` is that run's monitor pass: every minute it sends the user's status update
while they are active (`Heartbeat.send_status_update_if_due`) and makes a due retry of proxy's resume
(`Heartbeat.retry_proxy`), and every full run it runs the work monitor, waking the lead or holding the lines for the
morning by `off_hours.hours`.
"""

import argparse
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from dev_cli.ai import _commands as commands
from dev_cli.ai import _session_runtime as session_runtime
from dev_cli.ai import app
from dev_cli.ai import off_hours
from dev_cli.ai import proxy_monitor
from dev_cli.ai import rollout
from dev_cli.ai import _work_checks as work_checks
from dev_cli.ai import stats_downtime
from dev_cli.ai import status_update
from dev_cli.ai import teammate
from dev_cli.ai import work_monitor
from dev_cli.core import user as core_user
from dev_cli.dev import work
from dev_cli.core.config import expand_config_path


def _status(result, now):
    """Two lines: not installed, or installed with its state and when a scheduled check last finished; then the gaps
    over 15 minutes between finished runs in the last 24 hours, or that there was none. Exit 0 only when the task is
    enabled and a check finished within the last 25 minutes (it runs every 5). A run that crashes leaves no completion
    stamp, whatever exit code Task Scheduler records."""
    if result.returncode:
        print(f'{session_runtime.TASK}: not installed ({(result.stderr or result.stdout).strip()})')
        return 1
    state = next((line.partition(':')[2].strip() for line in result.stdout.splitlines()
                  if line.partition(':')[0].strip() == 'Scheduled Task State'), '?')
    finished = session_runtime.last_checked()
    age = f"{int((now - finished).total_seconds() // 60)}m ago" if finished else 'never'
    print(f'{session_runtime.TASK}: installed, {state}; last completed check {age}')
    since, stretches = session_runtime.gaps(now)
    if since is None:
        print('gaps: no finished run recorded yet')
    elif not stretches:
        print(f'no gap over 15 minutes since {_moment(since)}')
    else:
        print('gaps over 15 minutes in the last 24 hours: ' + '; '.join(
            f"{_moment(start)} to {'now (still open)' if end == now else _moment(end)} "
            f'({int((end - start).total_seconds() // 60)} min)' for start, end in stretches))
    return 0 if state == 'Enabled' and finished and now - finished <= timedelta(minutes=25) else 1


def _moment(moment):
    """A time as the user reads it, with its day: Dec 29, 2:10 AM."""
    local = moment.astimezone()
    return f'{local:%b} {local.day}, {status_update.clock(local)}'


def task_action(action, workspace, escalate=None, every=5):
    """Install, uninstall, or show the scheduled task that runs `ai session-heartbeat run` every `every` minutes
    and at logon, windowless through pythonw. Install records the installing shell's `CONTEXT`, which the task replays
    through `_session_runtime.scheduled`, since a scheduled run gets none of a dev shell's environment."""
    if not session_runtime.WINDOWS:
        raise ValueError('ai session-heartbeat install uses Windows Task Scheduler; elsewhere, schedule '
                         '`ai session-heartbeat run` with cron.')
    if action == 'status':
        return _status(session_runtime.schtasks('/Query', '/TN', session_runtime.TASK, '/V', '/FO', 'LIST'),
                       datetime.now(timezone.utc))
    left = ()
    if action == 'uninstall':
        result = session_runtime.schtasks('/Delete', '/TN', session_runtime.TASK, '/F')
        left = session_runtime.remove_legacy()
    else:
        python = Path(sys.executable)
        command = python.with_name('pythonw.exe') if python.with_name('pythonw.exe').is_file() else python
        missing = [name for name in session_runtime.CONTEXT if not os.environ.get(name)]
        if missing:
            raise ValueError(f"Install the heartbeat from a dev shell; {', '.join(missing)} is not set.")
        # A trailing backslash would escape the closing quote in Windows argv parsing.
        context = ' '.join(f'--env "{name}={os.environ[name].rstrip(chr(92))}"' for name in session_runtime.CONTEXT)
        arguments = (f'"{session_runtime.ENTRY}" {context} ai session-heartbeat run'
                     + (f' --escalate {escalate}' if escalate else ''))
        user = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}".lstrip('\\')
        with tempfile.TemporaryDirectory() as folder:
            definition = Path(folder) / 'task.xml'
            definition.write_text(session_runtime.task_xml(str(command), arguments, workspace, user, every),
                                  encoding='utf-16')
            result = session_runtime.schtasks('/Create', '/TN', session_runtime.TASK, '/XML', str(definition), '/F')
        if result.returncode == 0:
            left = session_runtime.remove_legacy()
    print((result.stdout or result.stderr).strip())
    return result.returncode or (1 if left else 0)


DESCRIPTION = 'Keeps every session alive and runs the monitors, as a scheduled task.'


def main(options, arguments, workspace, agents, work_lists=None, expand=None,  # pylint: disable=too-many-arguments
         team_tables=None, heartbeat=None):
    """Run `ai session-heartbeat`: `run` is the scheduled pass, and `install`, `status` and `uninstall` manage its
    task. `work_lists` and `expand` give the ledger state and the jobs a wake names; `team_tables` the
    `ai.teamTables` files the check compares. `heartbeat` (`Heartbeat`, with ai.teamTick keepalive) runs
    the work monitor after each run, which then also repairs at EOD, as off hours."""
    parser = argparse.ArgumentParser(prog='ai session-heartbeat', description=DESCRIPTION)
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('run', help='The scheduled pass: start the app if it is down, resume offline sessions, '
                                   'wake interrupted idle teammates, and run the monitors')
    for verb, text in (('status', 'Show the scheduled task, when a run last finished, and any gap over 15 minutes '
                                  'between runs in the last 24 hours'),
                       ('install', 'Install the scheduled task'), ('uninstall', 'Remove the scheduled task')):
        actions.add_parser(verb, help=text)
    for name in ('run', 'install'):
        actions.choices[name].add_argument('--escalate', metavar='MEMBER',
                                           help='The teammate told when one stays interrupted after two wakes')
    args = parser.parse_args(arguments)
    team = teammate.members(options, agents, list(teammate.roster(options)))
    if getattr(args, 'escalate', None) and args.escalate not in team:
        raise ValueError(f"Unknown team member {args.escalate}; choose from {', '.join(team)}.")
    if args.action != 'run':
        # With the heartbeat's work monitor, the task runs every minute for the status updates; the full run stays
        # 5-minutely.
        return task_action(args.action, workspace, getattr(args, 'escalate', None), 1 if heartbeat else 5)
    refused = commands.refuse_session('session-heartbeat')
    if refused:
        raise ValueError(refused)
    if heartbeat and not heartbeat.full_due():
        retried = heartbeat.guarded(heartbeat.retry_proxy)
        sent = heartbeat.guarded(heartbeat.send_status_update_if_due)
        folded = heartbeat.guarded(heartbeat.fold_calls)
        return 0 if sent and retried and folded else 1
    state = session_runtime.ledger_state(work_lists, expand)
    repair = state == 'running' or bool(heartbeat) and state == 'EOD'
    if not repair:
        print(f"repairs paused: the team ledger says State: {state or 'nothing'}")
    jobs, asleep = (teammate.member_jobs(team, work_lists, expand), ()) if repair else (None, ())
    if repair and heartbeat:
        jobs, asleep = heartbeat.scoped(jobs)
    status = teammate.check(team, False, workspace, agents,
                            teammate.tables(team_tables, expand) if team_tables is not None else None, repair,
                            args.escalate, jobs, asleep)
    # With the heartbeat, a run counts as finished only once its work monitor ran, so a failing run shows as a
    # stale heartbeat in `ai session-heartbeat status` (S-KA-1).
    ran = not (repair and heartbeat) or heartbeat.guarded(heartbeat.run)
    if ran:
        session_runtime.mark_checked(datetime.now(timezone.utc))
    if heartbeat and not heartbeat.guarded(heartbeat.send_status_update_if_due):
        status = 1
    return status if ran else 1


GAP = timedelta(minutes=15)


# With the heartbeat, its task runs every minute for the status updates, and the full run (repairs and the monitors)
# once this much has passed since the last; the slack keeps a run that starts a little early from skipping a cycle.
FULL = timedelta(minutes=4, seconds=30)


STUCK = timedelta(minutes=10)


CURRENT = ('hourly', 'presence:')  # tick lines about the moment, not news for the morning


DURATION = re.compile(r'\b\d+[dhm](?:\d+[hm])*\b')  # "idle 61m", "4d18h": what a repeated line changes each run


ACTIVE = timedelta(minutes=10)  # actively chatting with the team


EVERY = timedelta(minutes=5)  # 18:17: "So when I'm active every five minutes, when I'm not every forty five minutes"


# 12-23 and 12-24: a same-run resume that failed on the host's recovery took 113 and about 140 seconds later.
RETRY = timedelta(seconds=120)
RETRY_STATE = 'proxy-retry.json'
ROUTING_SENT = 'routing-sent.json'  # the routing line the relay last got
CALLS_FAILING = 'calls-failing.json'  # when the call check started failing, and which of its lines reached the lead
CALLS_FAILED, CALLS_STILL, CALLS_BACK = 'call check failed:', 'call check still failing', 'call check working again'
REMIND = timedelta(hours=1)  # how often a failing call check is told again


def _parsed(text):
    try:
        moment = datetime.fromisoformat(text) if isinstance(text, str) else None
    except ValueError:
        return None
    return moment if moment and moment.tzinfo else None


def _minutes(span):
    return int(span.total_seconds() // 60)


def user_activity(rows, channels, root, acted=None):
    """When the user last wrote in any member's session (their relay's messages count, by
    `session_runtime.relay_headers`) or took an action only they take on a team PR (`acted`); None when never. Code's
    messages never count (`session_runtime.CODE_OPENINGS`)."""
    headers = session_runtime.relay_headers(channels)
    stamps = [session_runtime.last_user_message(root / row['id'] / 'events.jsonl', headers) for row in rows]
    return max(filter(None, [*stamps, acted]), default=None)


def typed_at_pc(rows, root):
    """When the user last typed straight into a member's session, which only happens at the PC, or None; their relay's
    messages and code's never count."""
    return max(filter(None, (session_runtime.last_user_message(root / row['id'] / 'events.jsonl') for row in rows)),
               default=None)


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
    for event in session_runtime.session_events(path, 'user.message', 'assistant.turn_end'):
        at = teammate.event_time(event['timestamp'])
        if event['type'] == 'user.message':
            content = str((event.get('data') or {}).get('content', ''))
            if arrived is None and content.startswith(session_runtime.CODE_OPENINGS) and at >= since:
                arrived = at
        elif arrived is not None and at > arrived:
            return True
    return False


def _failed_repairs(since):
    """Repairs logged after `since` that failed."""
    return [fields for when, fields in session_runtime.repairs() if when > since and 'failed' in fields[4]]


class Heartbeat:  # pylint: disable=too-many-instance-attributes
    """The session heartbeat's monitor run, from `ai.teamTick`: `presence` is the lead it wakes, `via` the relay that
    reaches the user, and `offHoursScope` what teammates work on off hours."""

    def __init__(self, config, dev, agents, metrics=None, hourly=None, send=session_runtime.send):  # pylint: disable=too-many-arguments
        ai = config.get('ai', {})
        self.options, self.roster = ai.get('teamTick') or {}, ai.get('team') or {}
        self.members = teammate.members(self.roster, agents, list(teammate.roster(self.roster)))
        self.lists = work.configured(config.get('workLists') or {}, expand_config_path)
        self.work_lists, self.dev, self.agents = config.get('workLists'), dev, agents
        self.metrics, self.hourly, self.send = metrics, hourly, send
        self.lead = self.options.get('presence')
        self.focus_member = (ai.get('statusFocus') or {}).get('member') if isinstance(ai.get('statusFocus'), dict) \
            else None
        self.runner = next((member for member, spec in self.members.items() if spec.get('scheduled')), None)
        self.proxies = [spec['session'] for name in self.options.get('via', [])
                        if (spec := self.members.get(name, {})).get('location') == 'cloud' and spec.get('session')]
        self.scope = self.options.get('offHoursScope', 'p1-in-flight')
        # ai.teamTimers: the timed checks (`work_checks`), and `watch`, who hears that the heartbeat itself failed.
        self.timers = ai.get('teamTimers') or {}
        self.logs = {name: expand_config_path(path) for name, path in (ai.get('teamLogs') or {}).items()
                     if isinstance(path, str)}
        self.watchers = self.timers.get('watch') or [self.lead]

    @staticmethod
    def saved():
        return session_runtime.load_state('hours.json')

    @staticmethod
    def _save(state):
        session_runtime.save_state('hours.json', state)

    def guarded(self, step, now=None):
        """Run a heartbeat step (`run` or `send_status_update_if_due`); on any error, print it and tell the lead once
        per failing stretch, and proxy too off hours, so a broken run never silences the night (S-KA-1). True when it
        ran."""
        # One record per step: a status step that succeeds every minute never clears a failing run's (S-KA-7). The
        # status step keeps the record name it had before its rename, so a failing stretch isn't reported twice.
        name = re.sub(r'\W+', '', {'send_status_update_if_due': 'status'}.get(step.__name__, step.__name__)) or 'step'
        now, record = now or datetime.now(timezone.utc), session_runtime.state_dir() / f'failed-{name}.txt'
        try:
            step()
        except Exception as error:  # pylint: disable=broad-exception-caught
            print(f'heartbeat run failed: {error!r}')
            if not record.exists():
                github = app.github_command()
                text = f'heartbeat run failed at {status_update.clock(now)}: {error!r}'
                rows = teammate.newest_sessions(github, self.watchers, self.members)
                results = [self.send(github, rows[name]['id'], text).returncode == 0  # every watcher, no short cut
                           for name in self.watchers if rows.get(name)]
                told = any(results)
                for session in self.proxies if not self.saved().get('on', True) or not told else ():
                    note = f'for {core_user.name()}, off hours:\n- {text}'
                    told = self.send(github, session, note).returncode == 0 or told
                if told:
                    record.parent.mkdir(parents=True, exist_ok=True)
                    record.write_text(now.isoformat(), encoding='utf-8')
            return False
        record.unlink(missing_ok=True)
        return True

    def calls(self, github, now, rows=None):
        """The group-call check's mismatch lines (`proxy_monitor`), or why it couldn't run. A check that can't run
        reads proxy's chat, and resumes it in this run when it's offline or its host connection isn't available, so
        a drop is repaired within 5 minutes rather than at the next run's repair. A failing stretch is told once
        (`_failing`), and its end once, with how long it lasted, each again until it reaches the lead (`_reached`);
        the resume's own lines always go. `rows`, the members' live sessions, gives the call roster its sessions."""
        try:
            found = (proxy_monitor.mismatches(github, self.proxies[0], now,
                                              unlogged=proxy_monitor.unlogged_speakers(self.roster),
                                              sessions=proxy_monitor.call_sessions(self.roster, rows)
                                              if rows is not None else None,
                                              lead=(self.lead or '')[:1].upper() or None,
                                              routing=self.routing(now))
                     if self.proxies else [])
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            return [*self._failing(error, now), *self._resume_proxy(github, now)]
        since = _parsed(session_runtime.load_state(CALLS_FAILING).get('since'))
        return [f'{CALLS_BACK} after {_minutes(now - since)} min', *found] if since else found

    def _failing(self, error, now):
        """The line for a call check that couldn't run: the first of a failing stretch, then a reminder each REMIND
        while it lasts, since proxy is the user's only remote channel; the runs between add nothing once each has
        reached the lead."""
        member = next((name for name, spec in self.members.items() if spec.get('session') == self.proxies[0]),
                      'proxy')
        reason = (f"reading {member}'s chat timed out after {error.timeout:g} seconds"
                  if isinstance(error, subprocess.TimeoutExpired) else str(error))
        state = session_runtime.load_state(CALLS_FAILING)
        since = _parsed(state.get('since'))
        if not since:
            since, state = now, {'since': now.isoformat()}
            session_runtime.save_state(CALLS_FAILING, state)
        if not state.get('told'):
            return [f'{CALLS_FAILED} {reason}']
        if now - (_parsed(state.get('reminded')) or since) >= REMIND:
            return [f'{CALLS_STILL} after {_minutes(now - since)} min: {reason}']
        return []

    @staticmethod
    def _reached(calls, now):
        """Record that this run's call-check lines reached the lead, or were held for her morning: a stretch's first
        line, its reminder and its end count only once they do, so one that didn't is made again next run."""
        state = session_runtime.load_state(CALLS_FAILING)
        if any(line.startswith(CALLS_BACK) for line in calls):
            session_runtime.save_state(CALLS_FAILING, {})
            return
        marks = {key: now.isoformat() for key, opening in (('told', CALLS_FAILED), ('reminded', CALLS_STILL))
                 if any(line.startswith(opening) for line in calls)}
        if marks and state.get('since'):
            session_runtime.save_state(CALLS_FAILING, {**state, **marks})

    def _resume_proxy(self, github, now):
        """`_repair_proxy` in the run whose call check failed; when its resume fails, the one retry is due `RETRY`
        later, in a minute pass (`retry_proxy`), so this run doesn't wait for it. Its lines."""
        lines, failed = self._repair_proxy(github, now)
        if failed:
            session_runtime.save_state(RETRY_STATE, {'at': (now + RETRY).isoformat()})
            lines.append(f'call check: one retry at {status_update.clock(now + RETRY)}')
        return lines

    @staticmethod
    def initial(member):
        """A member's initial as the guard and the call lines write it, from her roster ID."""
        return str(member)[:1].upper()

    def routing(self, now):
        """The call's routing for the guard and the relay: the remote members' initials, and `mirror`, the lead and
        the `ai.statusFocus` member while she conducts (the lead turned focus on, or she's on the call), whose
        messages to each other also go through the relay."""
        remote = sorted(member[:1].upper() for member, spec in self.roster.items() if teammate.remote(spec))
        focus = self.focus_member
        conducting = bool(focus and self.lead) and (
            bool(session_runtime.load_state(status_update.FOCUS).get('on'))
            or self.initial(focus) in proxy_monitor.on_call(proxy_monitor.read_roster(), now))
        pair = sorted({self.initial(self.lead), self.initial(focus)}) if conducting else []
        return {'remote': remote, 'mirror': pair}

    def routing_line(self, now):
        """The relay's routing line: whom the user removed, the remote members' chats she may forward from, and the
        pair that conducts. It changes only with those, never with who joins or leaves."""
        roster = proxy_monitor.read_roster()
        # The cloud member relays the call and is never named in it, so her initial can't take a member's marker.
        marks = {self.initial(member): spec.get('color', '') for member, spec in self.roster.items()
                 if teammate.location(spec) != teammate.CLOUD}
        named = lambda initial: ' '.join(filter(None, [marks.get(initial), initial]))  # pylint: disable=unnecessary-lambda-assignment
        chats = [f"{named(member[:1].upper())} {spec['session']}" for member, spec in self.roster.items()
                 if teammate.remote(spec) and spec.get('session')]
        mirror = self.routing(now)['mirror']
        return (f"{proxy_monitor.ROUTING} removed: {', '.join(map(named, roster['removed'])) or 'none'}; remote chats: "
                f"{', '.join(chats) or 'none'}; conducting: "
                f"{' with '.join(map(named, mirror)) if mirror else 'no one'}")

    def fold_calls(self, now=None):
        """Every minute between full runs: fold proxy's joined and left lines into the call roster
        (`proxy_monitor.fold_calls`), so the relay guard follows a call change within a minute, not at the next full
        run, then send the relay the routing line when it changed. A chat it can't read is left to the full run's
        call check, which reports it."""
        if not self.proxies:
            return
        now = now or datetime.now(timezone.utc)
        github = app.github_command()
        try:
            proxy_monitor.fold_calls(github, self.proxies[0], now, routing=self.routing(now))
        except (ValueError, OSError, subprocess.SubprocessError):
            return
        line = self.routing_line(now) if proxy_monitor.routing_on() else None
        if line and session_runtime.load_state(ROUTING_SENT).get('line') != line and \
                self.send(github, self.proxies[0], line, proxy_monitor.ROUTING).returncode == 0:
            session_runtime.save_state(ROUTING_SENT, {'line': line, 'at': now.isoformat(timespec='seconds')})

    def retry_proxy(self, now=None):
        """Every minute: once a retry `_resume_proxy` set is due, that one retry: `_repair_proxy` with her status read
        again, so she isn't resumed if she's back, logged either way; the lead hears it on hours. A retry that fails is
        left to the next run's repair."""
        now = now or datetime.now(timezone.utc)
        due = session_runtime.load_state(RETRY_STATE).get('at')
        if not due or now < datetime.fromisoformat(due) or not self.proxies:
            return
        session_runtime.save_state(RETRY_STATE, {})
        github = app.github_command()
        lines, _ = self._repair_proxy(github, now, ' on the retry')
        lead = self.lead_session()
        if lines and lead and self.saved().get('on', True):
            self.send(github, lead, f'at {status_update.clock(now)}:\n' + '\n'.join(lines),
                      session_runtime.PROXY_MONITOR)

    def _repair_proxy(self, github, now, note=''):
        """`session_runtime.repair` on proxy's chat when her status, read now, is offline or her host connection isn't
        available: the same resume, repair log, and state as the run's repair, so she's never resumed twice within its
        GAP. (its lines, each ending `note`; whether its resume failed)."""
        session = self.proxies[0]
        member = next(name for name, spec in self.members.items() if spec.get('session') == session)
        try:
            status = app.session_status(github, session)
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            return [f"call check: can't read {member}'s chat{note}: {error}"], False
        activity = status.get('activity') or {}
        state = f"{member}'s chat was {activity.get('status')} ({activity.get('connection')})"
        if activity.get('status') != 'offline' and activity.get('connection') in (None, 'available'):
            return [f'call check: {state}{note}; no resume needed'] if note else [], False
        before = len(session_runtime.repairs())
        session_runtime.repair(github, {member: {'id': session, 'status': status}}, None, now, held={member})
        added = [fields for _, fields in session_runtime.repairs()[before:]]
        return ([f'call check: {state}; {action} {result}{note}' for _, _, action, _, result in added],
                any(action == 'resume' and result.startswith('failed') for _, _, action, _, result in added))

    def lead_session(self):
        """The lead's live session ID, or None."""
        rows = teammate.newest_sessions(app.github_command(), [self.lead], self.members)
        return (rows.get(self.lead) or {}).get('id')

    def full_due(self, now=None):
        """Whether this minute's run is also the full check: none finished within `FULL`."""
        last = session_runtime.last_checked()
        return last is None or (now or datetime.now(timezone.utc)) - last >= FULL

    def send_status_update_if_due(self, now=None):  # pylint: disable=too-many-locals
        """Every minute, while the user is active (`user_activity` within 10 minutes): send them the lines written
        with `ai status-update add` since the last send, at most every 5 minutes, with the hourly's lint and send
        path, opening like the hourly: as a toast at the PC when their newest message was typed there
        (`typed_at_pc`), otherwise, or when the toast can't show, through their relay. No new lines: one short
        "No changes since" line, so a quiet cycle still shows they missed nothing; a Prod rollout in progress opens
        every update instead, with "No other changes since"; a recorded verdict shows until the user has received it
        through the relay's chat, since a toast the next one replaces may go unseen. While the statuses are focused
        (`Hourly.focus_news`), a focus line the user hasn't received in the chat goes too. While they're away, off hours
        included, the update goes through their relay only when a rollout's line says something new since they last
        received it (its stage, steps, result, watch note or verdict), read at most every 5 minutes. Returns 1 when a
        send failed."""
        now = now or datetime.now(timezone.utc)
        github, via = app.github_command(), self.options.get('via', [])
        rows = {member: row for member, row
                in teammate.newest_sessions(github, list(self.members), self.members).items() if row}
        channels = session_runtime.user_channels(rows, self.members, via)
        user = user_activity(rows.values(), channels, teammate.session_root())
        typed = typed_at_pc(rows.values(), teammate.session_root())
        record = session_runtime.state_dir() / 'update-sent.json'
        last = status_update.last_sent(record)
        active = bool(user) and now - user < ACTIVE
        if (last and now - last < EVERY) or not self.hourly or not (active or rollout.due(now, EVERY)):
            return 0
        hourly = self.hourly()
        # A Prod rollout in progress opens every update, so a quiet cycle never hides it behind "No changes since".
        live, keys = hourly.rollout_state(now)
        if not active and not rollout.changed(keys):
            return 0
        since = last or now - ACTIVE
        lines = [entry for entry in status_update.updates() if entry[0] > since]
        news, focus = hourly.focus_news(now) if active else ([], None)
        opening = f'{status_update.OPENING} {status_update.clock(now)}.'
        if lines or news:
            text = '\n'.join([opening, '', *live, *([''] if live else []), *news, *([''] if news and lines else []),
                              *(f'- {status_update.clock(at)}: {line}' for at, line in lines)]) + '\n'
        elif live:
            text = '\n'.join([opening, '', *live, '', f'No other changes since {status_update.clock(since)}.']) + '\n'
        else:
            text = f'{opening} No changes since {status_update.clock(since)}.\n'
        transport = status_update.at_pc_first if active and typed and typed >= user else app.send_message
        sent, detail = hourly.send(now, text, path=record, send=transport)
        # Only an update through the relay's chat counts as received: a toast the next one replaces may go unseen, so
        # a verdict or focus line it carried stays in the updates until one reaches the chat.
        if sent and transport is app.send_message:
            rollout.received(keys)
            if focus is not None:
                status_update.focus_received(focus)
        elif not sent:
            print(f'status update: {detail}')
        return 0 if sent else 1

    def scoped(self, jobs):
        """(jobs, asleep) for the repair: off hours with the p1-in-flight scope, each member's jobs are only her P0
        and P1 work and runs in flight, and a member with none is not woken."""
        if self.saved().get('on', True) or self.scope != 'p1-in-flight':
            return jobs, ()
        keep = {entry for entry, header, _ in self._wips() if (header or {}).get('Priority') in ('P0', 'P1')}
        keep |= {item['entry'] for item in off_hours.in_flight(self.lists)[0]}
        jobs = {member: [entry for entry in entries if entry in keep] for member, entries in (jobs or {}).items()}
        return jobs, {member for member, entries in jobs.items() if not entries}

    def _wips(self):
        return [wip for path, kind in self.lists.items() if kind == 'work' for wip in stats_downtime.active_wips(path)]

    def _recheck(self, held, found, now):
        """`held` without the state lines (`work_monitor.STATES`) the work monitor's tick no longer writes, such as an
        idle line for a teammate who is working again; all of it when the tick can't run."""
        try:
            lines = work_monitor.states(self.roster, self.options, self.agents, self.work_lists, expand_config_path,
                                        found, now)
        except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError):
            return held
        holding = {DURATION.sub('#', line) for line in lines}
        return [entry for entry in _hold(held, [])
                if not entry[0].startswith(work_monitor.STATES) or DURATION.sub('#', entry[0]) in holding]

    def run(self, now=None, dry=False):  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
        """One heartbeat run: the work monitor, then this run's messages. `dry` prints each message instead of sending
        it, treats now as the start of off hours, and changes no state. Returns 1 when a send failed."""
        now = now or datetime.now(timezone.utc)
        github, state = app.github_command(), {} if dry else self.saved()
        found = teammate.live_survey(self.members, github, self.agents)
        rows = {member: entry['row'] for member, entry in found['members'].items() if entry['row']}
        channels = session_runtime.user_channels(rows, self.members, self.options.get('via', []))
        eod = session_runtime.ledger_state(self.work_lists, expand_config_path) == 'EOD'
        user = user_activity(rows.values(), channels, teammate.session_root())
        on, reason = (False, 'dry run: the start of off hours') if dry else off_hours.hours(now, user, eod)
        lines, acted = work_monitor.run(self.roster, self.options, self.agents, self.work_lists,
                                        expand_config_path, new=not dry, caller=work_monitor.HEARTBEAT,
                                        dev=self.dev, metrics=self.metrics, hourly=self.hourly if on else None,
                                        found=found)
        if acted and not dry:
            on, reason = off_hours.hours(now, max(filter(None, [user, acted])), eod)
        was = state.get('on')
        failed = 0
        if was is False and state.get('lastRun'):
            last = datetime.fromisoformat(state['lastRun'])
            if now - last > GAP:
                state['held'] = _hold(state.get('held', []), [f'heartbeat gap: no run from {status_update.clock(last)} '
                                                              f'to {status_update.clock(now)}'])

        def deliver(member, text, session=None, opening=session_runtime.WORK):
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

        calls = [] if dry else self.calls(github, now, rows)
        if on:
            held = self._recheck(state['held'], found, now) if state.get('held') else []
            shown = '\n'.join(f'- {line}' for line in _shown(held))
            if held and not deliver(self.lead, f'held off hours:\n{shown}'):
                state['held'] = held  # kept until it reaches her
            else:
                state.pop('held', None)
            if was is False and reason.startswith(core_user.name()):
                wake(f'{reason}: on hours again.')
            state = {'on': True, 'reason': reason, **({'held': state['held']} if 'held' in state else {})}
            if lines:
                deliver(self.lead, f'at {status_update.clock(now)}:\n' + '\n'.join(lines))
            reached = bool(calls) and deliver(self.lead, f'at {status_update.clock(now)}:\n' + '\n'.join(calls),
                                              opening=session_runtime.PROXY_MONITOR)
            for member, text in work_checks.checks(self.timers, self.lists, self.dev, now,
                                                   self.logs) if self.timers else ():
                deliver(member, text)
        else:
            runs, missing = off_hours.in_flight(self.lists)
            woken = state.get('woken', {})
            new = []
            new += missing  # every off run: a field mistyped at 11 PM still wakes the lead, once (S-KA-6)
            polled = [line for item in runs if (line := off_hours.poll(item, self.dev))]
            new += polled
            if runs:
                new += [line for line in session_runtime.power_lines() if 'restart' in line]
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
                path = teammate.session_root() / (rows.get(self.lead) or {}).get('id', '-') / 'events.jsonl'
                if not _taken(path, datetime.fromisoformat(stuck['at'])):
                    urgent.append(f"the lead hasn't taken this in 10 minutes: {stuck['text']}")
                stuck['escalated'] = True
            told = state.get('told', {})
            urgent = [line for line in urgent if _key(line) not in told]
            note = f'for {core_user.name()}, off hours:\n' + '\n'.join(f'- {line}' for line in urgent)
            sent = [deliver(None, note, session)
                    for session in self.proxies] if urgent else []
            if any(sent):
                told.update({_key(line): now.isoformat() for line in urgent})
            fresh = [line for line in lines + calls if not line.startswith(CURRENT)]
            kept = state.get('held', [])
            if any(line.startswith(CALLS_STILL) for line in fresh):
                # The morning hears a failing call check's newest reminder only, not one per hour of the night.
                kept = [entry for entry in kept
                        if not str(entry[0] if isinstance(entry, list) else entry).startswith(CALLS_STILL)]
            held = _hold(kept, fresh)
            reached = bool(calls)  # held until the morning send reaches the lead
            state.update(on=False, reason=reason, woken=woken, held=held, told=told)
            if dry:
                shown = ''.join(f'\n  {line}' for line in _shown(held))
                print(f'would hold for the morning: {len(held)} line(s){shown}')
        state['lastRun'] = now.isoformat()
        if not dry:
            self._save(state)
            if reached:
                self._reached(calls, now)
        return 1 if failed else 0

"""The session heartbeat: `ai session-heartbeat run` restarts what a scheduled run can see is down, and
`ai session-heartbeat install` keeps that run in Windows Task Scheduler as the "session-heartbeat" task. Each repair
is logged where `ai teammate check` reports it.

A scheduled run sees three failures: the app is not running, a member's session is offline, and a member whose last
turn was interrupted, by anything but a user's Stop, sitting idle. It repairs only while the team ledger says
`State: running`, so an EOD or a deliberate stop is never undone. A failed turn is not visible from the app's command
line, so the team's scheduled checks own that case. It also confirms the credentials unattended work needs: an ADO
token from `az`, and `gh`'s sign-in.
"""

from datetime import datetime, timedelta, timezone
import html
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import tempfile

from dev_cli.ai import app as app_bridge
from dev_cli.core import user as team_user

GAP = timedelta(minutes=30)
WAKE_LIMIT = 2
RECENT = timedelta(hours=24)
TASK = 'session-heartbeat'
# The task's earlier names; install and uninstall remove them, so nothing runs twice.
LEGACY_TASKS = ('dev_cli Copilot app keepalive', 'dev_cli team watchdog')
# Each service's messages open with its name, as its command and task are named, so they are code: never the user's
# words and never an approval, even when they quote the user.
HEARTBEAT, PAGER, WORK, PROXY_MONITOR, POP = ('session-heartbeat:', 'session-heartbeat-pager:', 'work-monitor:',
                                              'proxy-monitor:', 'pop:')
TEAMMATE = 'teammate:'  # `ai teammate greet`
# Every service message before the rename opened with this; it stays code for good, since the user's activity is read
# from session history.
LEGACY_OPENING = 'Watchdog:'
HOURLY_OPENING = "Here's where the team stands at"  # the status updates sent to the user's relay
# Messages code sends that never count as the user; a profile reload (`ai teammate kickoff --reload`) is matched by
# `NOT_USER`.
CODE_OPENINGS = (HEARTBEAT, PAGER, WORK, PROXY_MONITOR, POP, TEAMMATE, LEGACY_OPENING, HOURLY_OPENING,
                 'Roster probe:')
# `team_user.pattern` templates, with the user's name for {user}.
NOT_USER = r"This is for [^:\n]+, not for {user}:"
# A line of the user's that their relay forwards, with the time they wrote it, anywhere in her message:
# "<user> to 🟥 L, 21:24:" on a call, or in relay mode "<user>, 21:18:" and "<user>, 21:18, to me:"; or
# "<user> to L: ..." opening a line on a call, which she sends as they write.
RELAYED = r'{user}(?: to [^\n:]{1,40}?)?, (\d{1,2}):(\d{2})(?:, to me)?:|^{user} to [^\n:,]{1,40}:'
WAKE = 'your last turn was interrupted and you are idle; resume your queue where you left off.'
RESUMED = 'your session was offline and is back; resume your queue where you left off.'
# The work monitor's scheduled runner is nudged when its last run is this old; it runs every 5 minutes.
TICK_STALE = timedelta(minutes=15)
TICK_NUDGE = ('`ai work-monitor run` last ran at {}; run your scheduled check now, and tell the lead if your '
              'automation stopped firing.')
SW_SHOWMINNOACTIVE = 7
WINDOWS = os.name == 'nt'
HIDDEN = 'DEV_CLI_HIDDEN_CONSOLE'  # set on the scheduled run's hidden-console rerun
ADO_RESOURCE = '499b84ac-1321-427f-aa17-267ca6975798'
# The shell context a dev shell sets and a Task Scheduler run lacks: the workspace root and the machine config.
CONTEXT = ('DEV', 'DEVCONFIG')


# The scheduled tasks run this checkout's root team_watchdog.py, which calls `scheduled`.
ENTRY = Path(__file__).resolve().parents[2] / 'team_watchdog.py'


def state_dir():
    return Path.home() / '.dev_temp' / 'dev_cli' / 'team-watchdog'


def _log(now, member, action, session, result):
    folder = state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / 'repairs.log').open('a', encoding='utf-8') as stream:
        stream.write('\t'.join([now.isoformat(timespec='seconds'), member, action, session, result]) + '\n')
    print('  '.join(['repair', member, action, session, result]))


def _failed(result):
    """`failed` and the first line of the command's error output, on one line without tabs, so the repair log says
    why."""
    output = (result.stderr or result.stdout or '').splitlines()
    line = next((' '.join(text.split()) for text in output if text.strip()), '')
    return f'failed: {line[:160]}' if line else 'failed'


def log_refusal(now, session, reason):
    """Record a scheduled work-monitor run that a session other than the runner's tried to make."""
    folder = state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / 'tick-refused.log').open('a', encoding='utf-8') as stream:
        stream.write('\t'.join([now.isoformat(timespec='seconds'), session or '?', reason]) + '\n')


def refusals(now):
    """A `runner:` line when a scheduled work-monitor run was refused in the last hour: a second host is still running
    it."""
    try:
        lines = (state_dir() / 'tick-refused.log').read_text(encoding='utf-8').splitlines()
    except OSError:
        return []
    found = []
    for line in lines:
        fields = line.split('\t')
        try:
            if len(fields) == 3 and now - datetime.fromisoformat(fields[0]) <= timedelta(hours=1):
                found.append(fields)
        except (ValueError, TypeError):
            continue
    if not found:
        return []
    latest = datetime.fromisoformat(found[-1][0]).astimezone()
    return [f'runner: {len(found)} scheduled work-monitor run(s) refused in the last hour, latest {latest:%H:%M} from '
            f'session {found[-1][1]}: {found[-1][2]}; stop that host']


def recent(now):
    """The repair log's entries from the last day as printable lines; a missing log or malformed line is skipped."""
    return ['  '.join(['repaired', *fields]) for when, fields in repairs() if timedelta(0) <= now - when <= RECENT]


def repairs():
    """(time, its five fields) for each well-formed repair log entry; none when the log can't be read."""
    try:
        lines = (state_dir() / 'repairs.log').read_text(encoding='utf-8').splitlines()
    except OSError:
        return []
    found = []
    for line in lines:
        fields = line.split('\t')
        try:
            when = datetime.fromisoformat(fields[0])
        except ValueError:
            continue
        if len(fields) == 5:
            found.append((when, fields))
    return found


USER_STOP = ('user', 'stop', 'cancel', 'abort')


def running(work_lists, expand):
    """Whether the team ledger's `State:` line, near its top, says running; no ledger or no such line means no."""
    return ledger_state(work_lists, expand) == 'running'


def ledger_state(work_lists, expand):
    """The first word of the team ledger's `State:` line, near its top, such as running or EOD; None without one."""
    for path, kind in (work_lists or {}).items() if isinstance(work_lists, dict) else []:
        if kind != 'ledger':
            continue
        try:
            lines = Path(expand(path)).read_text(encoding='utf-8-sig').splitlines()[:10]
        except OSError:
            return None
        state = next((line.partition(':')[2].strip() for line in lines if line.startswith('State:')), '')
        return (state.split() or [None])[0]
    return None


def app_down(github, now):
    """After the app's session list failed: start the app on the second failure in a row, since one failure can be
    a busy app timing out."""
    state = _load()
    failures = state.get('appFailures', 0) + 1 if isinstance(state.get('appFailures'), int) else 1
    state['appFailures'] = 0 if failures >= 2 else failures
    _save(state)
    if failures >= 2:
        launch_app(github, now)
    else:
        print('app did not answer; it is started if it still does not on the next run')


def app_up():
    state = _load()
    if state.pop('appFailures', None) is not None:
        _save(state)


def launch_app(github, now):
    """Start the app detached, minimized and without taking focus."""
    if WINDOWS:
        info = subprocess.STARTUPINFO()
        info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        info.wShowWindow = SW_SHOWMINNOACTIVE
        options = {'startupinfo': info,
                   'creationflags': subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
    else:
        options = {'start_new_session': True}
    try:
        subprocess.Popen([github], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,  # pylint: disable=consider-using-with
                         stderr=subprocess.DEVNULL, close_fds=True, **options)
        result = 'started'
    except OSError as error:
        result = f'failed: {error}'
    _log(now, 'app', 'launch', '-', result)


def _load():
    try:
        state = json.loads((state_dir() / 'state.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _save(state):
    folder = state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'state.json').write_text(json.dumps(state, indent=2), encoding='utf-8')


def send(github, session, text, opening=HEARTBEAT):
    """Send `text` to a session as a service: every service message goes through here and opens with its service's
    name (`opening`, one of `CODE_OPENINGS`), so it is code: it never counts as the user and never approves anything,
    even when it quotes him."""
    return app_bridge.send_message(github, session, text if text.startswith(CODE_OPENINGS) else f'{opening} {text}')


def _due(entry, key, now):
    try:
        return not entry.get(key) or now - datetime.fromisoformat(entry[key]) >= GAP
    except (TypeError, ValueError):
        return True


def repair(github, primaries, escalate, now, held=(), jobs=None, runner=None, asleep=()):  # pylint: disable=too-many-arguments,too-many-locals,too-many-branches,too-many-statements
    """Resume each member's offline session, and a `held` (cloud) member's whose host connection isn't `available`,
    such as a remote host stopped while idle; wake an interrupted idle one whose recorded interruption reason is
    not a user's Stop (a missing reason is never woken), each at most once per GAP; the wake names her active work
    from `jobs` (member to entry IDs), when it lists any, and a resumed member with work gets one too. The work
    monitor's scheduled `runner` is nudged when its last run is TICK_STALE old. An `asleep` member (off hours, with no
    work in scope) is resumed but never woken or escalated.
    After WAKE_LIMIT wakes that did not take, message the `escalate` member's session once. A `held` member takes
    messages only from people, so she is never woken and goes straight to the escalation. Returns how many members
    still need attention. `primaries` maps each member to her session's row, with its `status`."""
    state, attention = _load(), 0
    for member, row in primaries.items():
        status = row.get('status') or {}
        activity = (status.get('activity') or {}).get('status')
        connection = (status.get('activity') or {}).get('connection')
        entry = state.get(member) if isinstance(state.get(member), dict) else {}
        entry = entry if entry.get('session') == row['id'] else {'session': row['id']}
        if activity == 'offline' or (member in held and connection not in (None, 'available')):
            attention += 1
            if _due(entry, 'resumeAt', now):
                resumed = app_bridge.resume(github, row['id'])
                done = resumed.returncode == 0
                _log(now, member, 'resume', row['id'], 'ok' if done else _failed(resumed))
                # Only a resume that took waits out GAP; a failed one (its host still down) is tried again next run.
                if done:
                    entry['resumeAt'] = now.isoformat()
                work = (jobs or {}).get(member)
                if done and work and member not in held:
                    sent = send(github, row['id'], f"{RESUMED} Your active work: {', '.join(work)}.")
                    _log(now, member, 'wake', row['id'], 'ok' if sent.returncode == 0 else 'failed')
            state[member] = entry
            continue
        reason = str(row.get('interruption_reason') or '').casefold()
        if not (status.get('was_interrupted') and activity == 'idle' and reason
                and not any(word in reason for word in USER_STOP)) or member in asleep:
            state.pop(member, None)
            continue
        attention += 1
        wakes = entry.get('wakes', 0) if isinstance(entry.get('wakes'), int) else 0
        if _due(entry, 'wakeAt', now) and wakes < WAKE_LIMIT and member not in held:
            work = (jobs or {}).get(member)
            text = WAKE + (f" Your active work: {', '.join(work)}." if work else '')
            sent = send(github, row['id'], text).returncode == 0
            _log(now, member, 'wake', row['id'], 'ok' if sent else 'failed')
            entry.update(wakes=wakes + 1, wakeAt=now.isoformat())
        elif _due(entry, 'wakeAt', now) and not entry.get('escalated'):
            target = primaries.get(escalate) if escalate != member else None
            text = f'{member} is still interrupted and idle after {wakes} wakes (session {row["id"]}).'
            sent = bool(target) and send(github, target['id'], text).returncode == 0
            _log(now, member, 'escalate', row['id'], f"{escalate or 'nobody'} {'ok' if sent else 'failed'}")
            entry['escalated'] = True
        state[member] = entry
    if primaries.get(runner):
        attention += _nudge_tick(github, runner, primaries[runner]['id'], state, now)
    _save(state)
    return attention


def _nudge_tick(github, runner, session, state, now):
    """Message the work monitor's runner when its last scheduled run (tick.json's write time) is TICK_STALE old, at
    most once per TICK_STALE, so an automation that stops firing is noticed; 1 while the monitor is stale. No
    tick.json, as before any scheduled run, is not stale."""
    try:
        ran = datetime.fromtimestamp((state_dir() / 'tick.json').stat().st_mtime, timezone.utc)
    except OSError:
        return 0
    if now - ran < TICK_STALE:
        state.pop('tick', None)
        return 0
    nudged = (state.get('tick') or {}).get('nudgeAt') if isinstance(state.get('tick'), dict) else None
    if not nudged or now - datetime.fromisoformat(nudged) >= TICK_STALE:
        sent = send(github, session, TICK_NUDGE.format(f'{ran.astimezone():%H:%M}')).returncode == 0
        _log(now, runner, 'tick-nudge', session, 'ok' if sent else 'failed')
        if sent:
            state['tick'] = {'nudgeAt': now.isoformat()}
    return 1


def _credential_failures():
    """The credentials that fail: `ado` when `az` cannot mint an Azure DevOps token, `github` when `gh` is not
    signed in to github.com (other hosts' accounts do not decide it). Each runs with no console window, so a
    windowless scheduled run stays invisible."""
    checks = {'ado': [shutil.which('az') or 'az', 'account', 'get-access-token', '--resource', ADO_RESOURCE,
                      '--query', 'expiresOn', '--output', 'tsv'],
              'github': [shutil.which('gh') or 'gh', 'auth', 'status', '--hostname', 'github.com']}
    failed = []
    for name, command in checks.items():
        try:
            result = subprocess.run(command, capture_output=True, text=True, errors='replace', timeout=60,
                                    check=False, creationflags=subprocess.CREATE_NO_WINDOW if WINDOWS else 0)
        except (OSError, subprocess.SubprocessError):
            failed.append(name)
            continue
        if result.returncode:
            failed.append(name)
    return failed


def credentials(now):
    """Log each failing credential at most once per GAP and clear it once it works; return how many fail."""
    state, failed = _load(), _credential_failures()
    for name in ('ado', 'github'):
        key = f'credential:{name}'
        if name not in failed:
            state.pop(key, None)
        elif _due(state.get(key) if isinstance(state.get(key), dict) else {}, 'loggedAt', now):
            _log(now, 'credentials', name, '-', 'failed')
            state[key] = {'loggedAt': now.isoformat()}
    folder = state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'state.json').write_text(json.dumps(state, indent=2), encoding='utf-8')
    return len(failed)


def session_events(path, *kinds):
    """The parsed events of the given types from a session's events.jsonl; a missing file or bad line is skipped."""
    try:
        with path.open(encoding='utf-8', errors='replace') as stream:
            for line in stream:
                if not any(f'"{kind}"' in line for kind in kinds):
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get('type') in kinds:
                    yield event
    except OSError:
        pass


def last_user_message(path, relays=None):
    """The time of the newest message a person typed into a session, from its events.jsonl, or None. Teammates'
    messages carry an `agent-...` source and automation wakes a `system` one; code's messages (`CODE_OPENINGS`) are
    skipped.
    `relays` maps a relaying member's session ID to her header: her messages carry the user's words, so they count
    when they arrive. Lines of theirs she forwards (`RELAYED`) count at the time each was written instead, so a late
    batch never extends their activity: in a message that opens with her header, her own note, which otherwise
    doesn't count, or with "FYI", a batch of lines someone missed, which otherwise is the user's own words."""
    newest = None
    for event in session_events(path, 'user.message'):
        data = event.get('data') or {}
        source, content = data.get('source') or '', str(data.get('content', ''))
        header = (relays or {}).get(source.removeprefix('agent-')) if source.startswith('agent-') else None
        arrived = datetime.fromisoformat(event['timestamp'].replace('Z', '+00:00'))
        if header is not None and content.startswith((header, 'FYI')):
            relayed = _relayed(content, arrived)
            if relayed:
                arrived = max(relayed)
            elif content.startswith(header):
                continue
        elif header is None and (source or content.startswith(CODE_OPENINGS)
                                 or team_user.pattern(NOT_USER).match(content)):
            continue
        newest = max(newest or arrived, arrived)
    return newest


def _relayed(content, arrived):
    """When each line of the user's in a relay's message was written: its own time stamp, on the day it arrived (the day
    before when that time is later), or `arrived` for an unstamped call line."""
    local, times = arrived.astimezone(), []
    for match in team_user.pattern(RELAYED, re.M).finditer(content):
        if not match[1]:
            times.append(arrived)
            continue
        at = local.replace(hour=int(match[1]) % 24, minute=int(match[2]) % 60, second=0, microsecond=0)
        times.append((at - timedelta(days=1) if at > local + timedelta(minutes=1) else at).astimezone(timezone.utc))
    return times


def away_since(path):
    """When the session last switched to autopilot, from its events.jsonl (any switch: ours, or the member's own
    `github session set --mode`), or None."""
    times = [event['timestamp'] for event in session_events(path, 'session.mode_changed')
             if (event.get('data') or {}).get('newMode') == 'autopilot']
    return datetime.fromisoformat(max(times).replace('Z', '+00:00')) if times else None


def wanted_mode(mode, last, away, now, idle):
    """The mode that follows the user: interactive when they wrote within `idle` and after her last switch to autopilot
    (`away`), so the message that sent her away never reads as a return; autopilot once he has been quiet `idle`
    or never wrote; otherwise her current `mode`."""
    if last and now - last < idle and (away is None or last > away):
        return 'interactive'
    if last is None or now - last >= idle:
        return 'autopilot'
    return mode


def presence(github, member, row, channels, root, now, idle, action, on_back=None, label=None):  # pylint: disable=too-many-arguments
    """Report whether the user is present, from their newest message in the member's session and her channel sessions
    (`channels` maps each one's session ID to its member's name, and that member's relays count, by `relay_headers`),
    and with `action` keep her mode with it: `switch` sets autopilot once he has been idle `idle` and interactive once
    he writes after she went to autopilot; `away` sets autopilot now, after his explicit "I'm away". `on_back` runs
    once when it switches her to interactive. `label` is how the report names her, her ID by default."""
    last = user_last(row, channels, root)
    mode = row.get('mode') or '?'
    want = 'autopilot' if action == 'away' else wanted_mode(mode, last, away_since(root / row['id'] / 'events.jsonl'),
                                                            now, idle)
    minutes = f'{int((now - last).total_seconds() // 60)}m ago' if last else 'never'
    print(f"{team_user.name()} last wrote {minutes}: {'present' if want == 'interactive' else 'away'}; "
          f'{label or member} is {mode}')
    if action and want != mode:
        done = set_mode_logged(github, member, row['id'], want, now)
        if done and want == 'interactive' and on_back:
            on_back()
        return 0 if done else 1
    return 0


def user_last(row, channels, root):
    """When the user last wrote in the member's session or one of her `channels` sessions, whose relays count, or
    None."""
    return max((stamp for session in [row['id'], *channels]
                if (stamp := last_user_message(root / session / 'events.jsonl', relay_headers(channels)))),
               default=None)


def user_channels(rows, members, via):
    """{session ID: name or None} for each `via` member with a live session (`rows`): the chats besides the member's
    own where the user's messages count. A relay (a cloud member, such as proxy) passes on the user's words, so her
    messages count under her name (`relay_headers`); in any other member's chat (None) only what the user types there
    counts, never her own messages to others."""
    return {rows[name]['id']: members[name]['name'] if members[name].get('location') == 'cloud' else None
            for name in via if rows.get(name)}


def relay_headers(channels):
    """The `last_user_message` relays for channels mapping session ID to a relay's name, or None for a chat that only
    holds the user's own messages: each relay's name, then a colon."""
    return {session: f'{name}:' for session, name in channels.items() if name}


def set_mode_logged(github, member, session, mode, now):
    done = app_bridge.set_mode(github, session, mode).returncode == 0
    _log(now, member, f'mode {mode}', session, 'ok' if done else 'failed')
    return done


def _task_xml(command, arguments, workspace, user, every=5):
    value = html.escape
    return f'''<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled><UserId>{value(user)}</UserId></LogonTrigger>
    <TimeTrigger>
      <Repetition><Interval>PT{every}M</Interval></Repetition>
      <StartBoundary>2026-01-01T00:00:00</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <WakeToRun>true</WakeToRun>
    <ExecutionTimeLimit>PT5M</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{value(command)}</Command>
      <Arguments>{value(arguments)}</Arguments>
      <WorkingDirectory>{value(str(workspace))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
'''


# Present while Windows has an installed update waiting on a restart, which ends every session when it happens.
RESTART_KEYS = (r'SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired',
                r'SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending')


def power_lines():
    """`power:` lines for what can stop unattended runs on Windows: a pending update restart, or a heartbeat task
    that cannot wake the PC from standby. A key or task it cannot read is reported as unknown, never as fine."""
    if not WINDOWS:
        return []
    import winreg  # pylint: disable=import-outside-toplevel
    lines = []
    for key in RESTART_KEYS:
        try:
            winreg.CloseKey(winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key))
        except FileNotFoundError:
            continue
        except OSError as error:
            lines.append(f'power: unknown whether an update restart is pending ({error})')
            continue
        lines.append(f'power: a Windows Update restart is pending ({key.rsplit(chr(92), 1)[-1]}); it ends every '
                     'session when it happens')
    task = _schtasks('/Query', '/TN', TASK, '/XML')
    if task.returncode and 'cannot find' not in (task.stderr or task.stdout or '').lower():
        lines.append(f'power: unknown whether {TASK} can wake the PC ({(task.stderr or task.stdout).strip()})')
    elif task.returncode == 0 and '<WakeToRun>true</WakeToRun>' not in task.stdout:
        lines.append(f'power: {TASK} cannot wake the PC from standby; reinstall it with '
                     '`ai session-heartbeat install`')
    return lines


def _schtasks(*arguments):
    return subprocess.run(['schtasks', *arguments], capture_output=True, text=True, errors='replace', timeout=60,
                          check=False)


def last_checked():
    """When a `check --repair` run last finished, or None."""
    try:
        return datetime.fromisoformat((state_dir() / 'last-check.txt').read_text(encoding='utf-8').strip())
    except (OSError, ValueError):
        return None


def mark_checked(now):
    """Record that a `check --repair` run finished, drift or not; a crashed run never gets here."""
    folder = state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'last-check.txt').write_text(now.isoformat(), encoding='utf-8')


def _status(result, now):
    """One line: not installed, or installed with its state and when a scheduled check last finished; exit 0 only
    when the task is enabled and a check finished within the last 25 minutes (it runs every 5). A run that crashes
    leaves no completion stamp, whatever exit code Task Scheduler records."""
    if result.returncode:
        print(f'{TASK}: not installed ({(result.stderr or result.stdout).strip()})')
        return 1
    state = next((line.partition(':')[2].strip() for line in result.stdout.splitlines()
                  if line.partition(':')[0].strip() == 'Scheduled Task State'), '?')
    finished = last_checked()
    age = f"{int((now - finished).total_seconds() // 60)}m ago" if finished else 'never'
    print(f'{TASK}: installed, {state}; last completed check {age}')
    return 0 if state == 'Enabled' and finished and now - finished <= timedelta(minutes=25) else 1


def watchdog(action, workspace, escalate=None, every=5):
    """Install, uninstall, or show the scheduled task that runs `ai session-heartbeat run` every `every` minutes
    and at logon, windowless through pythonw. Install records the installing shell's `CONTEXT`, which the task replays
    through `scheduled`, since a scheduled run gets none of a dev shell's environment."""
    if not WINDOWS:
        raise ValueError('ai session-heartbeat install uses Windows Task Scheduler; elsewhere, schedule '
                         '`ai session-heartbeat run` with cron.')
    if action == 'status':
        return _status(_schtasks('/Query', '/TN', TASK, '/V', '/FO', 'LIST'), datetime.now(timezone.utc))
    left = ()
    if action == 'uninstall':
        result = _schtasks('/Delete', '/TN', TASK, '/F')
        left = _remove_legacy()
    else:
        python = Path(sys.executable)
        command = python.with_name('pythonw.exe') if python.with_name('pythonw.exe').is_file() else python
        missing = [name for name in CONTEXT if not os.environ.get(name)]
        if missing:
            raise ValueError(f"Install the heartbeat from a dev shell; {', '.join(missing)} is not set.")
        # A trailing backslash would escape the closing quote in Windows argv parsing.
        context = ' '.join(f'--env "{name}={os.environ[name].rstrip(chr(92))}"' for name in CONTEXT)
        arguments = (f'"{ENTRY}" {context} ai session-heartbeat run'
                     + (f' --escalate {escalate}' if escalate else ''))
        user = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}".lstrip('\\')
        with tempfile.TemporaryDirectory() as folder:
            definition = Path(folder) / 'task.xml'
            definition.write_text(_task_xml(str(command), arguments, workspace, user, every), encoding='utf-16')
            result = _schtasks('/Create', '/TN', TASK, '/XML', str(definition), '/F')
        if result.returncode == 0:
            left = _remove_legacy()
    print((result.stdout or result.stderr).strip())
    return result.returncode or (1 if left else 0)


def _remove_legacy(names=LEGACY_TASKS):
    """Delete the task under each old name still registered, only after the new one exists, so the heartbeat never
    lapses; the names that are still registered, each named on stdout, since it would run beside the new task."""
    left = []
    for name in names:
        if _schtasks('/Query', '/TN', name).returncode == 0:
            removed = _schtasks('/Delete', '/TN', name, '/F')
            print((removed.stdout or removed.stderr).strip())
            if removed.returncode:
                left.append(name)
                print(f'still registered: "{name}", which would run beside the new task; delete it with '
                      f'schtasks /Delete /TN "{name}" /F')
    return left


def _console_less():
    """Whether this Windows process has no console, as under pythonw: each console child would then open its own
    visible window. A rerun under CREATE_NO_WINDOW also reports no console window, so it carries HIDDEN and never
    reruns again."""
    if not WINDOWS or os.environ.get(HIDDEN):
        return False
    import ctypes  # pylint: disable=import-outside-toplevel
    return not ctypes.windll.kernel32.GetConsoleWindow()


def scheduled(arguments):
    """The scheduled task's entry point: apply its leading `--env NAME=VALUE` pairs, then run dev with the rest.
    pythonw gives it no console, so it reruns itself under python.exe with a hidden console that every child
    process (git, az, the app CLI, .cmd launchers) shares, and its output and any traceback go to `scheduled.log`
    in the state folder."""
    python = Path(sys.executable).with_name('python.exe')
    if _console_less() and python.is_file():
        folder = state_dir()
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / 'scheduled.log').open('w', encoding='utf-8') as log:
            sys.exit(subprocess.run([str(python), str(ENTRY), *arguments], check=False,
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                    env={**os.environ, HIDDEN: '1'},
                                    creationflags=subprocess.CREATE_NO_WINDOW).returncode)
    if sys.stdout is None:
        folder = state_dir()
        folder.mkdir(parents=True, exist_ok=True)
        sys.stdout = sys.stderr = (folder / 'scheduled.log').open('w', encoding='utf-8')  # pylint: disable=consider-using-with
    while arguments[:1] == ['--env'] and len(arguments) > 1:
        name, _, value = arguments[1].partition('=')
        os.environ[name] = value
        arguments = arguments[2:]
    dev = str(ENTRY.with_name('dev.py'))
    sys.argv = [dev, *arguments]
    runpy.run_path(dev, run_name='__main__')

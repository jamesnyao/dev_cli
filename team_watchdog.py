"""The team watchdog: `ai team check --repair` restarts what a scheduled run can see is down, and `ai team watchdog`
keeps that run in Windows Task Scheduler. Each repair is logged where `ai team check` reports it.

A scheduled run sees three failures: the app is not running, a member's session is offline or its state unknown, and
a member whose last turn was interrupted sitting idle. A failed turn is not visible from the app's command line, so
the team's scheduled checks own that case. It also confirms the credentials unattended work needs: an ADO token from
`az`, and `gh`'s sign-in.
"""

from datetime import datetime, timedelta
import html
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import app_bridge

GAP = timedelta(minutes=30)
WAKE_LIMIT = 2
RECENT = timedelta(hours=24)
TASK = 'dev_cli team watchdog'
WAKE = 'Watchdog: your last turn was interrupted and you are idle; resume your queue where you left off.'
SW_SHOWMINNOACTIVE = 7
WINDOWS = os.name == 'nt'
ADO_RESOURCE = '499b84ac-1321-427f-aa17-267ca6975798'


def state_dir():
    return Path.home() / '.dev_temp' / 'dev_cli' / 'team-watchdog'


def _log(now, member, action, session, result):
    folder = state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / 'repairs.log').open('a', encoding='utf-8') as stream:
        stream.write('\t'.join([now.isoformat(timespec='seconds'), member, action, session, result]) + '\n')
    print('  '.join(['repair', member, action, session, result]))


def recent(now):
    """The repair log's entries from the last day as printable lines; a missing log or malformed line is skipped."""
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
        if len(fields) == 5 and timedelta(0) <= now - when <= RECENT:
            found.append('  '.join(['repaired', *fields]))
    return found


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


def _due(entry, key, now):
    try:
        return not entry.get(key) or now - datetime.fromisoformat(entry[key]) >= GAP
    except (TypeError, ValueError):
        return True


def repair(github, primaries, escalate, now):
    """Resume each member's offline or unknown session, and wake an interrupted idle one, each at most once per GAP.
    After WAKE_LIMIT wakes that did not take, message the `escalate` member's session once. Returns how many members
    still need attention. `primaries` maps each member to her session's row, with its `status`."""
    state, attention = _load(), 0
    for member, row in primaries.items():
        status = row.get('status') or {}
        activity = (status.get('activity') or {}).get('status')
        entry = state.get(member) if isinstance(state.get(member), dict) else {}
        entry = entry if entry.get('session') == row['id'] else {'session': row['id']}
        if activity in ('offline', 'unknown'):
            attention += 1
            if _due(entry, 'resumeAt', now):
                done = app_bridge.resume(github, row['id']).returncode == 0
                _log(now, member, 'resume', row['id'], 'ok' if done else 'failed')
                entry['resumeAt'] = now.isoformat()
            state[member] = entry
            continue
        if not (status.get('was_interrupted') and activity == 'idle'):
            state.pop(member, None)
            continue
        attention += 1
        wakes = entry.get('wakes', 0) if isinstance(entry.get('wakes'), int) else 0
        if _due(entry, 'wakeAt', now) and wakes < WAKE_LIMIT:
            sent = app_bridge.send_message(github, row['id'], WAKE).returncode == 0
            _log(now, member, 'wake', row['id'], 'ok' if sent else 'failed')
            entry.update(wakes=wakes + 1, wakeAt=now.isoformat())
        elif _due(entry, 'wakeAt', now) and not entry.get('escalated'):
            target = primaries.get(escalate) if escalate != member else None
            text = f'Watchdog: {member} is still interrupted and idle after {WAKE_LIMIT} wakes (session {row["id"]}).'
            sent = bool(target) and app_bridge.send_message(github, target['id'], text).returncode == 0
            _log(now, member, 'escalate', row['id'], f"{escalate or 'nobody'} {'ok' if sent else 'failed'}")
            entry['escalated'] = True
        state[member] = entry
    folder = state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'state.json').write_text(json.dumps(state, indent=2), encoding='utf-8')
    return attention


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


def _task_xml(command, arguments, workspace, user):
    value = html.escape
    return f'''<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled><UserId>{value(user)}</UserId></LogonTrigger>
    <TimeTrigger>
      <Repetition><Interval>PT10M</Interval></Repetition>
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


def _schtasks(*arguments):
    return subprocess.run(['schtasks', *arguments], capture_output=True, text=True, errors='replace', timeout=60,
                          check=False)


def watchdog(action, workspace, escalate=None):
    """Install, uninstall, or show the scheduled task that runs `ai team check --repair` every 10 minutes and at
    logon, windowless through pythonw."""
    if not WINDOWS:
        raise ValueError('ai team watchdog uses Windows Task Scheduler; elsewhere, schedule '
                         '`ai team check --repair` with cron.')
    if action == 'status':
        result = _schtasks('/Query', '/TN', TASK, '/V', '/FO', 'LIST')
    elif action == 'uninstall':
        result = _schtasks('/Delete', '/TN', TASK, '/F')
    else:
        python = Path(sys.executable)
        command = python.with_name('pythonw.exe') if python.with_name('pythonw.exe').is_file() else python
        dev = Path(__file__).resolve().with_name('dev.py')
        arguments = f'"{dev}" ai team check --repair' + (f' --escalate {escalate}' if escalate else '')
        user = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}".lstrip('\\')
        with tempfile.TemporaryDirectory() as folder:
            definition = Path(folder) / 'task.xml'
            definition.write_text(_task_xml(str(command), arguments, workspace, user), encoding='utf-16')
            result = _schtasks('/Create', '/TN', TASK, '/XML', str(definition), '/F')
    print((result.stdout or result.stderr).strip())
    return result.returncode

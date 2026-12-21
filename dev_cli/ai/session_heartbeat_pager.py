"""`ai session-heartbeat-pager` is the second watcher: a scheduled task that pages its watchers once when the session
heartbeat's last finished run is over 15 minutes old. `ai.teamTimers` `watch` names who it pages (default the
`lead`), each a roster member ID.
"""

import argparse
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys
import tempfile

from dev_cli.ai import app as app_bridge
from dev_cli.ai import teammate as team
from dev_cli.ai import _commands as team_commands
from dev_cli.ai import status_update as team_hourly
from dev_cli.ai import _session_runtime as team_watchdog
from dev_cli.ai._session_runtime import load_state, save_state

TASK = 'session-heartbeat-pager'
LEGACY_TASKS = ('dev_cli keepalive watch',)  # the task's name before the rename; install and uninstall remove it
PAGED = 'pager.json'  # the stale stretch the pager last paged for, apart from timers.json (separate processes)
STALE = timedelta(minutes=15)


def watch(now):
    """The pager's alert when the heartbeat's last finished run is over `STALE` old (or never), once per stale
    stretch; None while it's fresh."""
    last, state = team_watchdog.last_checked(), load_state(PAGED)
    if last and now - last <= STALE:
        if state:
            save_state(PAGED, {})
        return None
    stretch = last.isoformat() if last else 'never'
    if state.get('alerted') == stretch:
        return None
    save_state(PAGED, {'alerted': stretch})
    if not last:
        return 'the heartbeat has no finished run on record; run `ai session-heartbeat status`.'
    return (f"the heartbeat's last finished run was at {team_hourly.clock(last)}, "
            f'{int((now - last).total_seconds() // 60)} minutes ago; run `ai session-heartbeat status`.')


def main(config, arguments):
    """`ai session-heartbeat-pager run|status|install|uninstall`: the second watcher and its scheduled task, every 5
    minutes."""
    parser = argparse.ArgumentParser(prog='ai session-heartbeat-pager',
                                     description='Pages its watchers if the session heartbeat stops.')
    actions = parser.add_subparsers(dest='action', required=True)
    for verb, text in (('run', 'The scheduled pass: page the watchers once if the heartbeat has stopped'),
                       ('status', "Show the pager's task, the heartbeat's last finished run, and any page sent"),
                       ('install', 'Install the scheduled task'), ('uninstall', 'Remove the scheduled task')):
        actions.add_parser(verb, help=text)
    action = parser.parse_args(list(arguments)).action
    ai = config.get('ai') or {}
    if action == 'status':
        return _status(datetime.now(timezone.utc))
    if action == 'run':
        refused = team_commands.refuse_session('session-heartbeat-pager')
        if refused:
            raise ValueError(refused)
        alert = watch(datetime.now(timezone.utc))
        if not alert:
            return 0
        timers, github = ai.get('teamTimers') or {}, app_bridge.github_command()
        # `watch` hears it first, since checking the services run is its owner's job; without it, the lead.
        watchers = [name for name in timers.get('watch') or [timers.get('lead')] if name]
        rows = [row for row in team.newest_sessions(github, watchers, ai.get('team') or {}).values() if row]
        results = [team_watchdog.send(github, row['id'], alert, team_watchdog.PAGER).returncode == 0  # every watcher
                   for row in rows]
        if any(results):
            return 0
        save_state(PAGED, {})  # unsent, so the next run alerts again
        print(f'{alert} (not sent: no session for the watchers)' if not rows else f'{alert} (send failed)')
        return 1
    if not team_watchdog.WINDOWS:
        raise ValueError('ai session-heartbeat-pager install uses Windows Task Scheduler; elsewhere, schedule '
                         '`ai session-heartbeat-pager run` with cron.')
    left = ()
    if action == 'uninstall':
        result = team_watchdog._schtasks('/Delete', '/TN', TASK, '/F')  # pylint: disable=protected-access
        left = team_watchdog._remove_legacy(LEGACY_TASKS)  # pylint: disable=protected-access
    else:
        missing = [name for name in team_watchdog.CONTEXT if not os.environ.get(name)]
        if missing:
            raise ValueError(f"Install the pager from a dev shell; {', '.join(missing)} is not set.")
        python = Path(sys.executable)
        command = python.with_name('pythonw.exe') if python.with_name('pythonw.exe').is_file() else python
        context = ' '.join(f'--env "{name}={os.environ[name].rstrip(chr(92))}"' for name in team_watchdog.CONTEXT)
        arguments = f'"{team_watchdog.ENTRY}" {context} ai session-heartbeat-pager run'
        user = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}".lstrip('\\')
        with tempfile.TemporaryDirectory() as folder:
            definition = Path(folder) / 'task.xml'
            definition.write_text(team_watchdog._task_xml(str(command), arguments, os.environ['DEV'], user,  # pylint: disable=protected-access
                                                          every=5), encoding='utf-16')
            result = team_watchdog._schtasks('/Create', '/TN', TASK, '/XML', str(definition), '/F')  # pylint: disable=protected-access
        if result.returncode == 0:
            left = team_watchdog._remove_legacy(LEGACY_TASKS)  # pylint: disable=protected-access
    print((result.stdout or result.stderr).strip())
    return result.returncode or (1 if left else 0)


def _status(now):
    """One line: the pager's task and its state, the heartbeat's last finished run, and whether this stale stretch
    was paged; exit 0 only when the task is enabled and the heartbeat finished a run within `STALE`, so a watcher that
    reads only the exit status still hears a stopped heartbeat."""
    if team_watchdog.WINDOWS:
        query = team_watchdog._schtasks('/Query', '/TN', TASK, '/V', '/FO', 'LIST')  # pylint: disable=protected-access
        state = 'not installed' if query.returncode else next(
            (line.partition(':')[2].strip() for line in query.stdout.splitlines()
             if line.partition(':')[0].strip() == 'Scheduled Task State'), '?')
    else:
        state = 'no Windows task (schedule `ai session-heartbeat-pager run` with cron)'
    last = team_watchdog.last_checked()
    stale = not last or now - last > STALE
    age = (f'{int((now - last).total_seconds() // 60)}m ago' if last else 'never') + (' (stale)' if stale else '')
    paged = load_state(PAGED).get('alerted')
    print(f"{TASK}: {state}; the heartbeat's last finished run {age}; " +
          ('paged for this stale stretch' if paged else 'nothing paged'))
    return 0 if state == 'Enabled' and not stale else 1

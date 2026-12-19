"""The work monitor's timed checks as plain code, run by the session heartbeat on hours: PR discovery and the tooling
sync every hour, waiting rollouts and stale files once a day, and the weekday replay wake once a day between 8:00 AM
and 5:00 PM. Each yields messages only for findings, and a check that can't run is itself a finding. `ai
session-heartbeat-pager` is the second watcher: a scheduled task that pages its watchers once when the heartbeat's
last finished run is over 15 minutes old.

Configured by `ai.teamTimers`: `lead` (findings), `replay` (the replay wake), `tooling` (sync failures; default
the lead), `stale` (the stale-file recipients; default the lead), and `watch` (who the pager pages; default the
lead), each a roster member ID.
"""

import argparse
from datetime import datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import app_bridge
import team
import team_commands
import team_downtime
import team_hourly
import team_watchdog
import work_check

TASK = 'session-heartbeat-pager'
LEGACY_TASKS = ('dev_cli keepalive watch',)  # the task's name before the rename; install and uninstall remove it
PAGED = 'pager.json'  # the stale stretch the pager last paged for, apart from timers.json (separate processes)
HOURLY = timedelta(hours=1)
REPLAY_AT, REPLAY_END = time(8), time(17)  # on hours only (James, December 18 17:45 and 18:26)
STALE = timedelta(minutes=15)
AGED = timedelta(days=7)
REPLAY = ("weekday replay: check each commit staged on rcfiles staging/daily against the last working day's misses "
          "and James's corrections, then send the lead one landing ask.")
FINDINGS = re.compile(r'\d+ findings?')
COUNTS = re.compile(r'\d+ (?:folders under|entries in) .+: (.+)')
# The tooling sync fast-forwards this code, so it runs last.
CHECKS = (('discovery', False), ('rollouts', True), ('stale', True), ('tooling', False))


def load_state(name):
    try:
        state = json.loads((team_watchdog.state_dir() / name).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def save_state(name, state):
    folder = team_watchdog.state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(json.dumps(state, indent=2), encoding='utf-8')


def _dev(*arguments):
    """(exit code, output lines) of a `dev` command, run as this process's own dev.py."""
    result = subprocess.run([sys.executable, str(Path(__file__).with_name('dev.py')), *arguments],
                            capture_output=True, text=True, errors='replace', timeout=900, check=False,
                            stdin=subprocess.DEVNULL)
    return result.returncode, (result.stdout + result.stderr).splitlines()


def _due(last, now, daily):
    """Whether a check last attempted at `last` is due: a new local day for a daily check, an hour for the rest."""
    try:
        then = datetime.fromisoformat(last)
    except (TypeError, ValueError):
        return True
    return then.astimezone().date() < now.astimezone().date() if daily else now - then >= HOURLY


def _bullets(lines):
    return '\n'.join(f'- {line}' for line in lines)


def _work_paths(lists):
    return [Path(path) for path, kind in lists.items() if kind == 'work']


def _discovery(state, lists, lead):
    """`dev work check --live`'s total, its change, and each new finding to the lead; each WIP owner her new ones."""
    code, lines = _dev('work', 'check', '--live')
    findings = [line for line in lines if line.strip() and not FINDINGS.fullmatch(line.strip())]
    if code and not findings:
        return [(lead, f'PR discovery could not run: `dev work check --live` exited {code} with no output')]
    previous = state.get('discovery')
    state['discovery'] = findings
    new = [line for line in findings if line not in (previous or [])]
    if not new:
        return []
    change = f' ({len(findings) - len(previous):+d} since the last run)' if previous is not None else ''
    messages = [(lead, f'PR discovery: {len(findings)} findings{change}; new:\n{_bullets(new)}')]
    owners = {}
    for path in _work_paths(lists):
        for entry, header, _ in team_downtime.active_wips(path):
            owner = (header or {}).get('Owner', '').lower()
            if not owner or owner == lead:
                continue
            for line in new:
                if (re.search(rf'(?:(?<![\w-])|(?<=wip-)){re.escape(entry)}(?![\w-])', line)
                        and line not in owners.get(owner, [])):
                    owners.setdefault(owner, []).append(line)
    return messages + [(owner, f'PR discovery, your work:\n{_bullets(lines)}') for owner, lines in owners.items()]


def _tooling(state, recipient):
    """`dev repo sync --tooling`'s output when it fails, once per distinct failure."""
    code, lines = _dev('repo', 'sync', '--tooling')
    failure = '\n'.join(lines[-10:]) if code else None
    if failure == state.get('tooling'):
        return []
    state['tooling'] = failure
    return [(recipient, f'tooling sync failed (exit {code}):\n{failure}')] if failure else []


def _rollouts(state, lists, lead, now):
    """Rollout waits that started or ended since the last daily run, and each one older than `AGED`."""
    waits = {}
    for path in _work_paths(lists):
        for wip in sorted((path.parent / 'wip').glob('wip-*.md')):
            try:
                header = work_check._tracking_header(wip.read_text(encoding='utf-8-sig'))  # pylint: disable=protected-access
            except (OSError, UnicodeDecodeError, ValueError):
                continue  # `dev work check` reports an unreadable header
            if work_check.awaits_rollout(header):
                waits[wip.stem[len('wip-'):]] = (header.get('Owner', '?'),
                                                header.get('Waiting on', 'shipped; closeout pending'))
    previous = state.get('rollouts')
    state['rollouts'] = sorted(waits)
    lines = []
    if previous is not None:
        lines += [f'rollout wait started: {entry} ({waits[entry][0]}): {waits[entry][1]}'
                  for entry in sorted(set(waits) - set(previous))]
        lines += [f'rollout wait ended: {entry}' for entry in sorted(set(previous) - set(waits))]
    for entry, (owner, waiting) in sorted(waits.items()):
        match = work_check.WAITING_ON.fullmatch(waiting)
        since = datetime.strptime(match[2], '%Y-%m-%d %H:%M').astimezone() if match else None
        if since and now - since >= AGED:
            lines.append(f'rollout wait aged: {entry} ({owner}) waiting on {waiting} ({(now - since).days} days)')
    return [(lead, f'waiting rollouts:\n{_bullets(lines)}')] if lines else []


def _stale(recipients):
    """`dev wt stale`'s counts and ask items, when anything isn't a keep."""
    code, lines = _dev('wt', 'stale')
    counts = [line for line in lines if COUNTS.fullmatch(line.strip())]
    if not counts:
        return [(member, f'stale files could not run: `dev wt stale` exited {code} without its counts')
                for member in recipients]
    actionable = any(int(number) for line in counts for number, verdict in
                     re.findall(r'(\d+) (\w+)', COUNTS.fullmatch(line.strip())[1]) if verdict != 'keep')
    if not actionable:
        return []
    asks = [line for line in lines if line.startswith('ask ')]
    return [(member, f'stale files (dry run):\n{_bullets(counts + asks)}') for member in recipients]


def checks(options, lists, dev, now):  # pylint: disable=unused-argument
    """Each due timed check's messages as (roster member ID, text), only for findings; `timers.json` in the
    heartbeat's state folder records when each last ran, and its last findings to compare against."""
    options = options or {}
    lead = options.get('lead')
    if not lead:
        return []
    state, messages = load_state('timers.json'), []
    local = now.astimezone()
    replay = options.get('replay')
    if (replay and local.weekday() < 5 and REPLAY_AT <= local.time() < REPLAY_END
            and state.get('replay') != local.date().isoformat()):
        state['replay'] = local.date().isoformat()
        messages.append((replay, REPLAY))
    at = state['at'] = state['at'] if isinstance(state.get('at'), dict) else {}
    for name, daily in CHECKS:
        if not _due(at.get(name), now, daily):
            continue
        at[name] = now.isoformat()
        try:
            if name == 'discovery':
                messages += _discovery(state, lists, lead)
            elif name == 'tooling':
                messages += _tooling(state, options.get('tooling', lead))
            elif name == 'rollouts':
                messages += _rollouts(state, lists, lead, now)
            else:
                stale = options.get('stale', [lead])
                messages += _stale([stale] if isinstance(stale, str) else stale)
        except Exception as error:  # pylint: disable=broad-exception-caught
            # Any check that fails, even on a corrupt timers.json, is a finding, never an escape from the heartbeat.
            messages.append((lead, f'{name} check failed: {error!r}'))
    save_state('timers.json', state)
    return messages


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
        # `watch` hears it first (James, December 18 19:30: "When I said own, that includes checking they are
        # running"); without it, the lead.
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
        arguments = f'"{Path(team_watchdog.__file__).resolve()}" {context} ai session-heartbeat-pager run'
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

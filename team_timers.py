"""The admin's timed checks as plain code, run by the keepalive on hours: PR discovery and the tooling sync every hour,
waiting rollouts and stale files once a day, and the weekday replay wake once a day between 8:00 AM and 5:00 PM. Each
yields messages only for findings, and a check that can't run is itself a finding. `ai team keepalive-watch` is the
second watcher: a scheduled task that tells the lead once when the keepalive's last finished check is over 15 minutes
old.

Configured by `ai.teamTimers`: `lead` (findings), `replay` (the replay wake), `tooling` (sync failures; default
the lead) and `stale` (the stale-file recipients; default the lead), each a roster member ID.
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
import team_downtime
import team_hourly
import team_watchdog
import work_check

TASK = 'dev_cli keepalive watch'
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
    keepalive's state folder records when each last ran, and its last findings to compare against."""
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
            # Any check that fails, even on a corrupt timers.json, is a finding, never an escape from the keepalive.
            messages.append((lead, f'{name} check failed: {error!r}'))
    save_state('timers.json', state)
    return messages


def watch(now):
    """The second watcher's alert when the keepalive's last finished check is over `STALE` old (or never), once per
    stale stretch; None while it's fresh."""
    last, state = team_watchdog.last_checked(), load_state('keepalive-watch.json')
    if last and now - last <= STALE:
        if state:
            save_state('keepalive-watch.json', {})
        return None
    stretch = last.isoformat() if last else 'never'
    if state.get('alerted') == stretch:
        return None
    save_state('keepalive-watch.json', {'alerted': stretch})
    if not last:
        return 'keepalive watch: the keepalive has no finished check on record; run `ai team copilot-keepalive status`.'
    return (f"keepalive watch: the keepalive's last finished check was at {team_hourly.clock(last)}, "
            f'{int((now - last).total_seconds() // 60)} minutes ago; run `ai team copilot-keepalive status`.')


def main(config, arguments):
    """`ai team keepalive-watch install|uninstall|run`: the second watcher's scheduled task, every 5 minutes."""
    parser = argparse.ArgumentParser(prog='ai team keepalive-watch',
                                     description="Alert the lead when the keepalive's checks stop finishing.")
    parser.add_argument('action', choices=('install', 'uninstall', 'run'))
    action = parser.parse_args(list(arguments)).action
    ai = config.get('ai') or {}
    if action == 'run':
        alert = watch(datetime.now(timezone.utc))
        if not alert:
            return 0
        timers, github = ai.get('teamTimers') or {}, app_bridge.github_command()
        # `watch` hears it first (James, December 18 19:30: "When I said own, that includes checking they are
        # running"); without it, the lead.
        watchers = [name for name in timers.get('watch') or [timers.get('lead')] if name]
        rows = [row for row in team.newest_sessions(github, watchers, ai.get('team') or {}).values() if row]
        results = [team_watchdog.send(github, row['id'], alert).returncode == 0 for row in rows]  # every watcher
        if any(results):
            return 0
        save_state('keepalive-watch.json', {})  # unsent, so the next run alerts again
        print(f'{alert} (not sent: no session for the watchers)' if not rows else f'{alert} (send failed)')
        return 1
    if not team_watchdog.WINDOWS:
        raise ValueError('ai team keepalive-watch uses Windows Task Scheduler; elsewhere, schedule '
                         '`ai team keepalive-watch run` with cron.')
    if action == 'uninstall':
        result = team_watchdog._schtasks('/Delete', '/TN', TASK, '/F')  # pylint: disable=protected-access
    else:
        missing = [name for name in team_watchdog.CONTEXT if not os.environ.get(name)]
        if missing:
            raise ValueError(f"Install the keepalive watch from a dev shell; {', '.join(missing)} is not set.")
        python = Path(sys.executable)
        command = python.with_name('pythonw.exe') if python.with_name('pythonw.exe').is_file() else python
        context = ' '.join(f'--env "{name}={os.environ[name].rstrip(chr(92))}"' for name in team_watchdog.CONTEXT)
        arguments = f'"{Path(team_watchdog.__file__).resolve()}" {context} ai team keepalive-watch run'
        user = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}".lstrip('\\')
        with tempfile.TemporaryDirectory() as folder:
            definition = Path(folder) / 'task.xml'
            definition.write_text(team_watchdog._task_xml(str(command), arguments, os.environ['DEV'], user,  # pylint: disable=protected-access
                                                          every=5), encoding='utf-16')
            result = team_watchdog._schtasks('/Create', '/TN', TASK, '/XML', str(definition), '/F')  # pylint: disable=protected-access
    print((result.stdout or result.stderr).strip())
    return result.returncode

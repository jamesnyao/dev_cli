"""The work monitor's timed checks as plain code, run by the session heartbeat on hours: PR discovery and the tooling
sync every hour, waiting rollouts and stale files once a day, and the weekday replay wake once a day between 8:00 AM
and 5:00 PM. Each yields messages only for findings, and a check that can't run is itself a finding.

Configured by `ai.teamTimers`: `lead` (findings), `replay` (the replay wake), `tooling` (sync failures; default
the lead), and `stale` (the stale-file recipients; default the lead), each a roster member ID.
"""

from datetime import datetime, time, timedelta
from pathlib import Path
import re
import subprocess
import sys

from dev_cli.ai import stats_downtime as team_downtime
from dev_cli.ai import _session_runtime as team_watchdog
from dev_cli.ai._session_runtime import load_state, save_state
from dev_cli.dev import work as work_check

HOURLY = timedelta(hours=1)
REPLAY_AT, REPLAY_END = time(8), time(17)  # on hours only
AGED = timedelta(days=7)
REPLAY = ("weekday replay: check each commit staged on rcfiles staging/daily against the last working day's misses "
          "and the user's corrections, then send the lead one landing ask.")
FINDINGS = re.compile(r'\d+ findings?')
COUNTS = re.compile(r'\d+ (?:folders under|entries in) .+: (.+)')
# The tooling sync fast-forwards this code, so it runs last.
CHECKS = (('discovery', False), ('rollouts', True), ('stale', True), ('tooling', False))


def _dev(*arguments):
    """(exit code, output lines) of a `dev` command, run as this process's own dev.py."""
    result = subprocess.run([sys.executable, str(team_watchdog.ENTRY.with_name('dev.py')), *arguments],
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
    waits = {entry: (header.get('Owner', '?'), header.get('Waiting on', 'shipped; closeout pending'))
             for path in _work_paths(lists) for entry, header in work_check.rollout_waits(path).items()}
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

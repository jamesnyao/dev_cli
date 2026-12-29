"""Live Prod rollout lines for the user's 5- and 45-minute updates (`ai status-update rollout start|done|list`).

While a rollout is active, its line opens every update: the owner's marker, the run's link, the running stage and
step timed against the definition's recent runs (as `dev build progress` reads them), and the owner's `ai teammate
now` line, which carries the health watch. It stays until the owner records the verdict, which shows for an hour.
"""

from datetime import datetime, timedelta, timezone
import re
import urllib.parse

from dev_cli.ai import _session_runtime as session_runtime
from dev_cli.core import ado_client
from dev_cli.dev.build import progress
from dev_cli.dev.pipeline import API

FILE = 'rollouts.json'
SHOWN = timedelta(hours=1)  # how long a recorded verdict stays in the updates
RUN = re.compile(r'^https://(?:dev\.azure\.com/([^/?#]+)|([^./?#]+)\.visualstudio\.com)/([^/?#]+)/_build/results\?'
                 r'(?:[^#]*&)?buildId=(\d+)')
# Pictographs, which the brief lint refuses, as in a stage named "🔒 Sources".
PICTOGRAPHS = re.compile('[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]')


def age(span):
    """How long ago, in whole minutes: the user reads durations, never clock times."""
    return f'{max(int(span.total_seconds() // 60), 0)} min ago'


def _when(text):
    try:
        return datetime.fromisoformat(text) if isinstance(text, str) else None
    except ValueError:
        return None


def parse(url):
    """(organization, project, build ID) from a run's results URL."""
    match = RUN.match(str(url).strip())
    if not match:
        raise ValueError(f'not a run link: {url} '
                         '(use https://dev.azure.com/<org>/<project>/_build/results?buildId=<id>)')
    return urllib.parse.unquote(match[1] or match[2]), urllib.parse.unquote(match[3]), int(match[4])


def start(member, url, roster, now=None):
    """`rollout start`: show `member`'s rollout of this run in every update until its verdict."""
    spec = (roster or {}).get(member)
    if not isinstance(spec, dict) or spec.get('location') == 'cloud':
        raise ValueError(f'{member} is not a teammate on the roster')
    org, project, build = parse(url)
    state = session_runtime.load_state(FILE)
    state[str(build)] = {'member': member, 'org': org, 'project': project,
                         'at': (now or datetime.now(timezone.utc)).isoformat(timespec='seconds')}
    session_runtime.save_state(FILE, state)
    print(f'rollout {build} ({member}) now opens every update until '
          f'`ai status-update rollout done {build} "<verdict>"`')
    return 0


def done(build, verdict, now=None):
    """`rollout done`: record the verdict, which replaces the live line for an hour."""
    state = session_runtime.load_state(FILE)
    entry = state.get(str(build))
    if not isinstance(entry, dict) or entry.get('verdict'):
        raise ValueError(f'no active rollout {build}; `ai status-update rollout list` shows them')
    entry.update(verdict=' '.join(verdict.split()),
                 closed=(now or datetime.now(timezone.utc)).isoformat(timespec='seconds'))
    session_runtime.save_state(FILE, state)
    print(f'rollout {build}: verdict recorded; it shows in the updates for the next hour')
    return 0


def _status(dev, project_url, build, now):
    """The running stage, with whether it waits on its checks or approval, then each running job's step and run
    timing from `progress.lines`, or the finished run's result."""
    response = dev.ado_request('GET', f'{project_url}/_apis/build/builds/{build}/timeline?api-version={API}')
    records = [record for record in (response or {}).get('records') or [] if isinstance(record, dict)]
    running = [record for record in records if record.get('state') == 'inProgress']
    stages = [PICTOGRAPHS.sub('', str(record.get('name') or '')).strip()
              for record in sorted(running, key=lambda record: record.get('order') or 0)
              if record.get('type') == 'Stage']
    gated = any(str(record.get('type')).startswith('Checkpoint') for record in running)
    jobs = [line.replace(f' {build}: ', ': ', 1)
            for line in progress.lines(dev, project_url, build, now=now, durations=True)]
    stage = f"stage {', '.join(stages)}" + (', waiting on its checks or approval' if gated else '') if stages else ''
    return '; '.join(part for part in (stage, *jobs) if part)


def _line(build, entry, roster, notes, now, dev):  # pylint: disable=too-many-arguments
    """One rollout's (head, detail), or None when it isn't shown (malformed, or its verdict is over an hour old)."""
    if not isinstance(entry, dict) or not entry.get('member'):
        return None
    closed = _when(entry.get('closed'))
    if closed and now - closed >= SHOWN:
        return None
    spec = (roster or {}).get(entry['member']) or {}
    project_url = ado_client.project_url(entry.get('org', ''), entry.get('project', ''))
    head = (f"{(str(spec.get('color') or '') + ' ').lstrip()}{str(spec.get('name') or entry['member'])[0].upper()}"
            f"'s Prod rollout, [run {build}]({project_url}/_build/results?buildId={build})")
    if closed:
        return head, f"verdict, {age(now - closed)}: {entry.get('verdict', '')}"
    try:
        detail = _status(dev, project_url, int(build), now) or 'between stages'
    except Exception as error:  # pylint: disable=broad-exception-caught
        detail = f"can't read the run: {error}"
    note = (notes or {}).get(entry['member'])
    return head, detail + (f'; watch: {note}' if note else '')


def lines(roster, notes, now, dev=ado_client):
    """(head, detail) for each rollout to show: the head is the owner's marker and initial and the run's link; the
    detail is the run's live status and the owner's watch note (`notes`: member to text), or the verdict. A rollout
    that fails to render, for any reason, shows why in its line, so it never stops the update it opens."""
    found = []
    state = session_runtime.load_state(FILE)
    for build, entry in sorted(state.items(), key=lambda pair: str(pair[1].get('at', ''))
                               if isinstance(pair[1], dict) else ''):
        try:
            line = _line(build, entry, roster, notes, now, dev)
        except Exception as error:  # pylint: disable=broad-exception-caught
            line = (f'Prod rollout, run {build}', f"can't show it: {type(error).__name__}: {error}")
        if line:
            found.append(line)
    return found

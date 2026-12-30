"""Live Prod rollout lines for the user's 5- and 45-minute updates (`ai status-update rollout start|done|list`).

While a rollout is active, its line opens every update: the owner's marker, the run's link, the running stage and
step timed against the definition's recent runs (as `dev build progress` reads them), and the owner's `ai teammate
now` line, which carries the health watch. It stays until the owner records the verdict, which shows until the user
has received it once (`repeat`), for at most an hour.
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
# The counts in a durations line (`progress.lines`) that move every minute: elapsed and usual minutes, an end
# estimate, an age, the median's run count and a ninja count.
DURATIONS = re.compile(r'\d+(?: of about \d+)? min(?: past its usual \d+| ago)?|\(median of \d+ runs\)|'
                       r'ninja [\d,]+/[\d,]+ \(\d+%\)')
SENT = 'rollouts-sent.json'  # each rollout's key as the user last received it
CHECKED = 'rollouts-checked.json'  # when the rollouts were last read for a change while the user was away
# A run that finished with part of it failing never reads as a pass.
PARTIALS = {'partiallySucceeded': 'partially succeeded, not a clean run',
            'succeededWithIssues': 'succeeded with issues, not a clean run'}
PARTIAL = re.compile(r'\b(partiallySucceeded|succeededWithIssues)\b')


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
    """`rollout done`: record the verdict, which replaces the live line until the user has received it once."""
    state = session_runtime.load_state(FILE)
    entry = state.get(str(build))
    if not isinstance(entry, dict) or entry.get('verdict'):
        raise ValueError(f'no active rollout {build}; `ai status-update rollout list` shows them')
    entry.update(verdict=' '.join(verdict.split()),
                 closed=(now or datetime.now(timezone.utc)).isoformat(timespec='seconds'))
    session_runtime.save_state(FILE, state)
    print(f'rollout {build}: verdict recorded; it shows in the next update the user receives, within the hour')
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
    jobs = [PARTIAL.sub(lambda match: PARTIALS[match[1]], line.replace(f' {build}: ', ': ', 1))
            for line in progress.lines(dev, project_url, build, now=now, durations=True)]
    stage = f"stage {', '.join(stages)}" + (', waiting on its checks or approval' if gated else '') if stages else ''
    return '; '.join(part for part in (stage, *jobs) if part)


def _line(build, entry, roster, notes, now, dev):  # pylint: disable=too-many-arguments
    """One rollout's (head, detail, key), or None when it isn't shown (malformed, or its verdict is over an hour
    old). The key changes when the line says something new: its stage, steps or result, its watch note, or its
    verdict; the minutes counting up don't change it. A run that can't be read has no run part in its key (None),
    so a passing failure never counts as news while a new watch note still does."""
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
        verdict = entry.get('verdict', '')
        return head, f'verdict, {age(now - closed)}: {verdict}', ['verdict', verdict]
    text, suffix = (notes or {}).get(entry['member']) or (None, None)
    watch = f'; watch: {text} {suffix}' if text else ''
    try:
        detail = _status(dev, project_url, int(build), now) or 'between stages'
    except Exception as error:  # pylint: disable=broad-exception-caught
        return head, f"can't read the run: {error}{watch}", ['live', None, text]
    return head, detail + watch, ['live', DURATIONS.sub('#', detail), text]


def due(now, every):
    """Whether to read the rollouts for a change while the user is away: there are any, and they weren't read in the
    last `every`, so the runs aren't read every minute; a read is recorded."""
    checked = _when(session_runtime.load_state(CHECKED).get('at'))
    if not session_runtime.load_state(FILE) or (checked and timedelta(0) <= now - checked < every):
        return False
    session_runtime.save_state(CHECKED, {'at': now.isoformat(timespec='seconds')})
    return True


def _news(key, last):
    """Whether a rollout's key says something the one the user last received (`last`) didn't. A run part that
    couldn't be read now (None) is never news by itself; its watch note still is. A run part read after one the user
    got unread is news, as are its later changes."""
    if key is None:
        return False
    if not last:
        return True
    if key[0] == 'live' == last[0] and key[1] is None:
        return key[2] != last[2]
    return key != last


def changed(keys):
    """Whether any rollout's key (`lines`) says something new to the user (`_news`); a new rollout counts, and one
    with no key (it couldn't be shown) doesn't."""
    sent = session_runtime.load_state(SENT)
    return any(_news(key, sent.get(build)) for build, key in keys.items())


def repeat(build, key, sent):
    """Whether a rollout's line is a verdict the user already received (`sent`: the `received` record), which stays
    out of later updates; a live line always shows."""
    return bool(key) and key[0] == 'verdict' and sent.get(build) == key


def received(keys):
    """Record the keys of the rollout lines the user just received; one with no key keeps the last it had, and an
    unread run part keeps the last one read."""
    sent = session_runtime.load_state(SENT)
    known = {}
    for build, key in keys.items():
        last = sent.get(build)
        if key is not None and last and key[0] == 'live' == last[0] and key[1] is None:
            key = ['live', last[1], key[2]]
        if key is not None or last:
            known[build] = key if key is not None else last
    session_runtime.save_state(SENT, known)


def lines(roster, notes, now, dev=ado_client):
    """(build, head, detail, key) for each rollout to show (`_line`): the head is the owner's marker and initial and
    the run's link; the detail is the run's live status and the owner's watch note (`notes`: member to (text, how old
    it is)), or the verdict. A rollout that fails to render, for any reason, shows why in its line, so it never stops
    the update it opens."""
    found = []
    state = session_runtime.load_state(FILE)
    for build, entry in sorted(state.items(), key=lambda pair: str(pair[1].get('at', ''))
                               if isinstance(pair[1], dict) else ''):
        try:
            line = _line(build, entry, roster, notes, now, dev)
        except Exception as error:  # pylint: disable=broad-exception-caught
            line = (f'Prod rollout, run {build}', f"can't show it: {type(error).__name__}: {error}", None)
        if line:
            found.append((build, *line))
    return found

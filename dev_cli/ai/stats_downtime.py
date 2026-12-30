"""`ai stats downtime`: how long each active task has gone without progress, and what it waits on now.

A task is a WIP in State active, waiting, or review, with the ADO PRs its "Work items and PRs" section links; it moved
when any of them moved, so its newest PR decides. A PR's progress is a push or a comment (`last_progress`). A PR waits
on, in order: `policy` while a blocking build runs or a status check is pending; its owner while a human thread has
no reply, a blocking build waits to be queued (no run behind it, or its pass expired, as `dev pr policy` reads
`needsRun`), or a blocking check failed; once it is published, the user (`user`'s name)
while a thread they opened is open or their vote is requested, else `reviewers` (code owners). A draft with green
checks waits, from the WIP's Review coverage section for that PR, on the user once a `Ready for <user>:` line names its
current head, on `final look` once every cell passes and it was handed off for the final look, else on `review`. The
header's `Waiting on` field takes precedence, and an `upstream (<event>)` wait counts as `external`. It only reads; a
WIP or PR it cannot read, or a WIP with no PR section, is unknown (`?`), never idle or all clear.
"""

from datetime import datetime, timedelta, timezone
import re
import time
import urllib.parse

from dev_cli.dev.pr import policies as pr_policies
from dev_cli.dev.pr import ready as pr_ready
from dev_cli.core import user as core_user
from dev_cli.dev import work
from dev_cli.dev.work.join import NESTED_UNDER
from dev_cli.core import ado_client

MACHINE = ('Build', 'Status')
RUNNING = ('queued', 'running')
FAILED = ('rejected', 'broken')
BOT_PREFIX = 'Code-review-bot:'  # dev.BOT_COMMENT_PREFIX: a teammate's comment posted under the user's account
READY = r'Ready for {user}: [^\n]*?head `?([0-9a-f]{7,40})'  # with `user.pattern`, re.IGNORECASE
HEAD = re.compile(r'\bhead `?([0-9a-f]{7,40})', re.IGNORECASE)
# A coverage cell's reviewed source, as in "Pass (Dee @ `abc`/`def`)".
CELL_PIN = re.compile(r'@ `?([0-9a-f]{7,40})', re.IGNORECASE)


def _time(stamp):
    moment = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
    return moment if moment.tzinfo else moment.astimezone()


def duration(delta):
    minutes = int(delta.total_seconds() // 60)
    return f'{minutes // 1440}d{minutes // 60 % 24:02}h' if minutes >= 1440 else f'{minutes // 60}h{minutes % 60:02}m'


def _texts(thread):
    return [comment for comment in thread.get('comments') or []
            if comment.get('commentType') == 'text' and not comment.get('isDeleted')]


def last_progress(pr, iterations, threads):
    """A PR's last progress: its newest push (iteration) or text comment, else its creation."""
    stamps = [_time(item['createdDate']) for item in iterations if item.get('createdDate')]
    stamps += [_time(comment['publishedDate']) for thread in threads for comment in _texts(thread)
               if comment.get('publishedDate')]
    return max(stamps, default=_time(pr['creationDate']))


def policies(evaluations, states, started=None, stale=False):
    """The blocking machine checks (builds and status checks) in `states`; with `started`, only builds with (True)
    or without (False) a live run behind them: an evaluation that went back to queued when its pass expired keeps the
    old run's buildId, so `pr_policies.needs_run` decides, not the buildId; with `stale`, only passes ADO no longer
    accepts, as in dev's
    `needsRun`; one that is only not current still counts. Reviewer policies are approvals, which a published PR
    waits on the user for, and others resolve at completion."""
    names = set()
    for item in evaluations:
        config = item.get('configuration') or {}
        kind = (config.get('type') or {}).get('displayName')
        if not (config.get('isBlocking') and kind in MACHINE and item.get('status') in states):
            continue
        if started is not None and kind == 'Build' and pr_policies.needs_run(item) == started:
            continue
        if stale and not pr_policies.expired(item):
            continue
        settings = config.get('settings') or {}
        names.add(settings.get('displayName') or settings.get('statusName') or kind)
    return sorted(names)


def user_threads(pr, threads):
    """The open threads the user opened. Their account creates the team's PRs, so their comments are the creator's
    without the teammate prefix."""
    user = (pr.get('createdBy') or {}).get('id')
    return [thread for thread in threads if thread.get('status') in ('active', 'pending')
            and (texts := _texts(thread)) and (texts[0].get('author') or {}).get('id') == user
            and not (texts[0].get('content') or '').lstrip().startswith(BOT_PREFIX)]


def outside_threads(pr, threads):
    """The open threads someone outside the team opened: a reviewer, or a bot such as an AI code review. The team
    writes under the account that created its PRs, so their first comment (`first_text`) is another author's. ADO's
    own threads (votes, status changes) are left out."""
    user = (pr.get('createdBy') or {}).get('id')
    return [thread for thread in threads if thread.get('status') in ('active', 'pending')
            and not (thread.get('properties') or {}).get('CodeReviewThreadType')
            and (texts := _texts(thread)) and (texts[0].get('author') or {}).get('id') != user]


def first_text(thread):
    """A thread's first text comment that isn't deleted, which names who opened it."""
    return _texts(thread)[0]


def _user_needed(pr, threads):
    """Why a published PR waits on the user, else None."""
    user = (pr.get('createdBy') or {}).get('id')
    if any(reviewer.get('id') == user and not reviewer.get('vote') for reviewer in pr.get('reviewers') or []):
        return 'published, their vote is requested'
    opened = [str(thread['id']) for thread in user_threads(pr, threads)]
    return f"published, their thread {', '.join(opened)} is open" if opened else None


def waits_on(pr, threads, evaluations, owner):
    """(what an active PR waits on, why)."""
    running, failed = policies(evaluations, RUNNING, started=True), policies(evaluations, FAILED)
    unqueued = [name for name in policies(evaluations, RUNNING, started=False) if name not in running]
    stale = policies(evaluations, ('approved',), stale=True)
    unanswered = [str(thread['id']) for thread in threads
                  if thread.get('status') in ('active', 'pending')
                  and not (thread.get('properties') or {}).get('CodeReviewThreadType')
                  and len(texts := _texts(thread)) == 1
                  and not (texts[0].get('content') or '').lstrip().startswith(BOT_PREFIX)]
    if running:
        return 'policy', f"running: {', '.join(running)}"
    if unanswered:
        return owner, f"unanswered thread {', '.join(unanswered)}"
    if unqueued:
        return owner, f"waiting to queue (needs requeue): {', '.join(unqueued)}"
    if stale:
        return owner, f"needs a fresh run (expired): {', '.join(stale)}"
    if failed:
        return owner, f"failed: {', '.join(failed)}"
    if not pr.get('isDraft'):
        reason = _user_needed(pr, threads)
        return (core_user.name(), reason) if reason else ('reviewers', 'published, awaiting code-owner reviewers')
    return 'review', 'draft with green checks'


# Actions only the user takes on a team PR (a team rule), as ADO's system threads name them under their account.
USER_ACTIONS = ('published the pull request', 'set auto-complete', 'cancelled auto-complete',
                 'updated the pull request status to Completed')


def user_action(pr, threads):
    """When the user last took an action only they take on this PR (publish, set or cancel auto-complete, complete),
    from its system threads, or None. ADO completes an auto-complete PR under the setter's name when its policies pass,
    so a completion while auto-complete is on is ADO's, not theirs."""
    name = (pr.get('createdBy') or {}).get('displayName')
    if not name:
        return None
    events = sorted((comment['publishedDate'], ' '.join(str(comment.get('content') or '').split()).rstrip('.'))
                    for thread in threads for comment in thread.get('comments') or []
                    if comment.get('commentType') == 'system' and isinstance(comment.get('publishedDate'), str))
    auto, newest = False, None
    for stamp, content in events:
        action = content.removeprefix(f'{name} ') if content.startswith(f'{name} ') else None
        if action not in USER_ACTIONS:
            continue
        if action == 'updated the pull request status to Completed' and auto:
            continue
        auto = {'set auto-complete': True, 'cancelled auto-complete': False}.get(action, auto)
        newest = _time(stamp)
    return newest


class ReadOnce:  # pylint: disable=too-few-public-methods
    """`dev` for one run whose ADO reads (GETs) each happen once, since a work-monitor run's readers read many of the
    same PRs. A read that fails or returns nothing is tried once more after RETRY_DELAY, since a single read fails now
    and then and reads fine minutes later; its outcome, failure included, is kept for the run, so other readers don't
    wait on it again."""

    KEPT = ('ado_request', 'fetch_pr_policy_evaluations')

    def __init__(self, dev):
        self._dev, self._reads = dev, {}

    def __getattr__(self, name):
        target = getattr(self._dev, name)
        if name not in self.KEPT:
            return target

        def read(*args):
            if name == 'ado_request' and args[:1] != ('GET',):
                return target(*args)
            if (name, args) not in self._reads:
                self._reads[name, args] = _attempt(target, args)
            result, error = self._reads[name, args]
            if error:
                raise error
            return result
        return read


RETRY_DELAY = 3  # seconds before the one retry of a failed ADO read
TF_CODE = re.compile(r'\b(?:TF|VS)\d{5,6}\b')


def _attempt(target, args):
    """(result, None) from the first of two tries that returns something, else (None, the last error or None)."""
    outcome = (None, None)
    for attempt in range(2):
        if attempt:
            time.sleep(RETRY_DELAY)
        try:
            result = target(*args)
        except (OSError, ValueError) as error:
            outcome = (None, error)
            continue
        if result is not None:
            return result, None
        outcome = (None, None)
    return outcome


def failure(error):
    """A failed ADO read's class: the HTTP status and ADO's TF code when ADO answered, else the error itself."""
    if getattr(error, 'code', None):
        code = TF_CODE.search(str(error))
        return f"HTTP {error.code}{f' {code[0]}' if code else ''}"
    return f'{type(error).__name__}: {error}'[:120]


def _get(dev, url, what):
    """An ADO JSON body; raises ValueError naming `what` and the failure's class when it can't be read."""
    try:
        body = dev.ado_request('GET', url)
    except (OSError, ValueError) as error:
        raise ValueError(f'could not read {what} ({failure(error)})') from error
    if body is None:
        raise ValueError(f'could not read {what} (empty response)')
    return body


def _pr_url(org, project, repo, pr_id, tail=''):
    """A PR's REST URL from the parts of a PR link, which are percent-encoded as written."""
    org, project, repo = (urllib.parse.unquote(part) for part in (org, project, repo))
    return (f'{ado_client.project_url(org, project)}/_apis/git/repositories/{ado_client.quoted(repo)}'
            f'/pullrequests/{pr_id}{tail}?api-version={ado_client.ADO_API_VERSION}')


def read_threads(dev, org, project, repo, pr_id, closed_since=None):
    """(pr, threads) for an active PR, or for one closed at or after `closed_since`; None for another closed one;
    raises when unreadable."""
    pr = _get(dev, _pr_url(org, project, repo, pr_id), f'PR {pr_id}')
    if not isinstance(pr, dict) or pr.get('pullRequestId') != pr_id:
        raise ValueError(f'could not read PR {pr_id}')
    if pr.get('status') != 'active' and not (
            closed_since and isinstance(pr.get('closedDate'), str) and _time(pr['closedDate']) >= closed_since):
        return None
    threads = _get(dev, _pr_url(org, project, repo, pr_id, '/threads'), f'PR {pr_id} threads')
    if not isinstance(threads, dict) or not isinstance(threads.get('value'), list) or not all(
            isinstance(thread, dict) for thread in threads['value']):
        raise ValueError(f'could not read PR {pr_id} threads')
    return pr, threads['value']


def read_pr(dev, org, project, repo, pr_id):
    """(pr, iterations, threads, policy evaluations) for an active PR, None for a closed one; raises when unreadable."""
    read = read_threads(dev, org, project, repo, pr_id)
    if read is None:
        return None
    pr, threads = read
    iterations = _get(dev, _pr_url(org, project, repo, pr_id, '/iterations'), f'PR {pr_id} iterations')
    if not isinstance(iterations, dict) or not isinstance(iterations.get('value'), list):
        raise ValueError(f'could not read PR {pr_id} iterations')
    return pr, iterations['value'], threads, read_evaluations(dev, org, pr)


def read_evaluations(dev, org, pr):
    """The policy evaluations of PR `pr`, as read, less those the configuration excludes; raises when unreadable."""
    pr_id, project_id = pr['pullRequestId'], pr['repository']['project']['id']
    try:
        evaluations = dev.fetch_pr_policy_evaluations(urllib.parse.unquote(org), project_id, pr_id)
    except (OSError, ValueError) as error:
        raise ValueError(f'could not read PR {pr_id} policies ({failure(error)})') from error
    exclude = dev.pr_policy_exclusions()
    return [item for item in evaluations if dev.pr_policy_included(item, exclude)]


def read_statuses(dev, org, project, repo, pr_id):
    """The PR's statuses, such as an aggregate policy service's; raises when unreadable."""
    statuses = _get(dev, _pr_url(org, project, repo, pr_id, '/statuses'), f'PR {pr_id} statuses')
    if not isinstance(statuses, dict) or not isinstance(statuses.get('value'), list):
        raise ValueError(f'could not read PR {pr_id} statuses')
    return statuses['value']


def policies_done(evaluations, statuses, iterations):
    """(what passed, when the last of it finished) once a PR's checks have all passed on its newest push: every
    blocking build or status-check policy approved and not expired, and each status context's latest status (such as
    an aggregate policy service's) succeeded, or not applicable, on the newest iteration. None while any is pending,
    failed, or stale, or when the PR has no such check."""
    machine = [item for item in evaluations if (item.get('configuration') or {}).get('isBlocking')
               and ((item.get('configuration') or {}).get('type') or {}).get('displayName') in MACHINE]
    if any(item.get('status') != 'approved' or pr_policies.expired(item) for item in machine):
        return None
    latest, newest = pr_ready.latest_statuses(statuses, iterations)
    if any(status.get('state') not in ('succeeded', 'notApplicable')
           or (status.get('iterationId') and status['iterationId'] != newest) for status in latest.values()):
        return None
    stamps = [item.get('completedDate') for item in machine]
    stamps += [status.get('updatedDate') or status.get('creationDate') for status in latest.values()]
    stamps = [_time(stamp) for stamp in stamps if stamp]
    if not stamps:
        return None
    names = [name for _, name in latest if name]
    if machine:
        names.append(f"{len(machine)} blocking polic{'ies' if len(machine) != 1 else 'y'}")
    return ' and '.join(names), max(stamps)


def _task(text, header, dev, now):
    """(idle, waits on, reason) for one WIP. Idle is None when it waits on nobody (its PR section lists no open PR)
    or is unknown (`?`: no PR section, or a PR it could not read). A task moved when any of its PRs moved, so its idle
    time and what it waits on come from its newest PR."""
    waiting = header.get('Waiting on')
    if waiting:
        who, since = work.WAITING_ON.fullmatch(waiting).groups()
        idle = now - datetime.strptime(since, '%Y-%m-%d %H:%M').astimezone()
        return idle, 'external' if who.startswith('upstream') else who, waiting
    if not work.PR_SECTION.search(text):
        return None, '?', 'no "Work items and PRs" section to measure'
    try:
        links = work.linked_prs(text)
        found = [(link[3], read) for link in links if (read := read_pr(dev, *link))]
    except (OSError, ValueError, KeyError, TypeError) as error:
        return None, '?', f'unknown: {error}'
    if not found:
        return None, 'nobody', 'no open PR and no Waiting on line'
    pr_id, (pr, iterations, threads, evaluations) = max(
        found, key=lambda item: last_progress(item[1][0], item[1][1], item[1][2]))
    waits, reason = waits_on(pr, threads, evaluations, header['Owner'])
    if waits == 'review':
        waits, reason = review_stage(text, pr_id, pr)
    return now - last_progress(pr, iterations, threads), waits, f'!{pr_id} {reason}'


def outside_coverage(text):
    """The WIP's text outside every Review coverage section (sections may nest)."""
    outside, covered = [], 0
    for start, end in work.coverage_sections(text):
        if start > covered:
            outside.append(text[covered:start])
        covered = max(covered, end)
    return ''.join(outside) + text[covered:]


def _own_section(text, pr_id):
    """The WIP's Review coverage section for this PR: its heading names the PR, or it is the WIP's only one."""
    sections = [text[start:end] for start, end in work.coverage_sections(text)]
    own = [section for section in sections if str(pr_id) in section.splitlines()[0]]
    if not own and len(sections) == 1:
        own = sections
    return own[0] if own else None


def handoff_due(text, pr_id, pr):
    """Whether a draft with green checks is ready for its final-look handoff but has none: `review_stage` still says
    review, every check cell passes, and every cell's pinned source is the PR's current head."""
    section = _own_section(text, pr_id)
    head = (pr.get('lastMergeSourceCommit') or {}).get('commitId', '')
    if section is None or not head or work.unreviewed_coverage(section):
        return False
    table = [line for line in section.splitlines() if line.startswith('|')]
    pins = [pin for line in table for pin in CELL_PIN.findall(line)]
    return bool(pins) and all(head.startswith(pin) for pin in pins) and review_stage(text, pr_id, pr)[0] == 'review'


def review_stage(text, pr_id, pr):
    """(waits on, why) for a draft with green checks, from the WIP's Review coverage section for this PR (its heading
    names the PR, or it is the WIP's only one): the user once a `Ready for <user>:` line in that section, or outside
    every coverage section, names the PR's current head; `final look` once every cell passes and it was handed off
    for the final look; else `review`."""
    section = _own_section(text, pr_id)
    if section is None:
        return 'review', 'draft with green checks'
    head, ready = (pr.get('lastMergeSourceCommit') or {}).get('commitId', ''), core_user.pattern(READY, re.IGNORECASE)
    if head and any(head.startswith(sha) for sha in ready.findall(section) + ready.findall(outside_coverage(text))):
        return core_user.name(), 'ready (draft), waiting for publish'
    if work.HANDED_OFF.search(section) and not work.unreviewed_coverage(section):
        handoff = [line for line in section.splitlines() if work.HANDED_OFF.search(line)][-1]
        pinned = HEAD.search(handoff)
        if not (pinned and head and not head.startswith(pinned.group(1))):
            return 'final look', 'every cell passes, waiting for the final look'
    return 'review', 'draft with green checks, review cells open'


def _read_wips(work_path):
    """({entry: (header, text, error)}, {entry: the WIP it nests under}) for each WIP beside `work_path`: one without a
    header nests under the WIP its `Nested under <id>` line names, or the parent whose folder keeps it."""
    wips, nested = {}, {}
    for entry, path, folder in work.wip_paths(work_path):
        try:
            text = path.read_text(encoding='utf-8-sig')
            header = work.tracking_header(text)
        except (OSError, UnicodeDecodeError, ValueError) as error:
            wips[entry] = (None, None, f'unreadable: {error}')
            continue
        wips[entry] = (header, text, None)
        parent = NESTED_UNDER.search(text)
        if not header and (parent or folder):
            nested[entry] = parent[1] if parent else folder
    return wips, nested


def nesting(work_path):
    """{entry: the WIP it nests under} beside `work_path`, as `active_wips` resolves them."""
    return _read_wips(work_path)[1]


def active_wips(work_path):
    """(entry, header, text) per WIP beside `work_path` in State active, waiting, or review; for a WIP it cannot read
    or whose tracking header is invalid, header is None and text says why. A WIP without a header but with a
    `Nested under <id>` line, or kept in its parent's folder (`work.wip_paths`), takes its nearest headed ancestor's
    Owner and State, so its waits come from its own PRs
    rather than the ancestor's Waiting on, unless it has its own `- Waiting on:` line, which makes it waiting on that;
    a missing or cyclic parent chain, or a malformed own wait, is a header-None row."""
    wips, nested = _read_wips(work_path)
    for entry, (header, text, error) in wips.items():
        if error:
            yield entry, None, error
            continue
        if entry in nested:
            target, seen = nested[entry], {entry}
            while target in nested and target not in seen:
                seen.add(target)
                target = nested[target]
            if target in seen or target not in wips:
                yield entry, None, f'nested under {nested[entry]}, which leads to no WIP (missing or cyclic)'
                continue
            inherited, _, error = wips[target]
            if error or not inherited:
                continue
            header = {key: inherited[key] for key in ('Owner', 'State')}
            try:
                waiting = work.nested_waiting(text)
            except ValueError as error:
                yield entry, None, f'unreadable: {error}'
                continue
            if waiting and header['State'] in ('active', 'waiting', 'review'):
                header.update({'State': 'waiting', 'Waiting on': waiting})
        if header and header['State'] in ('active', 'waiting', 'review'):
            yield entry, header, text


def tasks(work_path, dev, now):
    """(idle, waits on, entry id, owner, reason) per active WIP beside `work_path`; a WIP it cannot read or whose
    tracking header is invalid is a `?` row, never skipped."""
    rows = []
    for entry, header, text in active_wips(work_path):
        if header is None:
            rows.append((None, '?', entry, '?', text))
            continue
        idle, waits, reason = _task(text, header, dev, now)
        rows.append((idle, waits, entry, header['Owner'], reason))
    return rows


def report(rows):
    """Worst first, then the unmeasured tasks, then the idle time summed by what it waits on."""
    known = sorted((row for row in rows if row[0] is not None), key=lambda row: row[0], reverse=True)
    lines = [f'{duration(idle):>7}  {waits:<8}  {entry} ({owner}): {reason}' for idle, waits, entry, owner, reason
             in known]
    lines += [f"{'-':>7}  {waits:<8}  {entry} ({owner}): {reason}" for idle, waits, entry, owner, reason in rows
              if idle is None]
    totals = {}
    for idle, waits, *_ in known:
        totals[waits] = totals.get(waits, timedelta()) + idle
    if totals:
        lines.append('waiting: ' + ', '.join(f'{waits} {duration(total)}' for waits, total
                                             in sorted(totals.items(), key=lambda item: item[1], reverse=True)))
    return lines


def main(work_lists, expand, dev):
    """Run `ai stats downtime` over the configured work list; exit 1 when a task could not be read."""
    paths = [path for path, kind in work.configured(work_lists or {}, expand).items() if kind == 'work']
    if not paths:
        raise ValueError('workLists has no work list to measure.')
    rows = tasks(paths[0], dev, datetime.now(timezone.utc))
    for line in report(rows):
        print(line)
    return 1 if any(row[1] == '?' for row in rows) else 0

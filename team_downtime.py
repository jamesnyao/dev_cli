"""`ai team downtime`: how long each active task has gone without progress, and what it waits on now.

A task is a WIP in State active, waiting, or review, with the ADO PRs its "Work items and PRs" section links. A PR's
progress is a push or a comment (`last_progress`). A PR waits on, in order: `policy` while a blocking policy is queued
or running; its owner while a human thread has no reply or a blocking policy failed; `James` while it is published;
`review` while it is a draft with green policies. A WIP's `- Waiting on: <who> since <yyyy-mm-dd HH:MM>` line takes
precedence, since its owner wrote down what she waits on; a WIP with neither waits on nobody. It only reads; a PR it
cannot read makes its task unknown, never idle.
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import urllib.parse

import work_check

WAITING_ON = re.compile(r'^- Waiting on: (\S.*?) since (\d{4}-\d{2}-\d{2} \d{2}:\d{2})\s*$', re.MULTILINE)
MACHINE = ('Build', 'Status')
RUNNING = ('queued', 'running')
FAILED = ('rejected', 'broken')


def _time(stamp):
    moment = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
    return moment if moment.tzinfo else moment.astimezone()


def _duration(delta):
    minutes = int(delta.total_seconds() // 60)
    return f'{minutes // 1440}d{minutes // 60 % 24:02}h' if minutes >= 1440 else f'{minutes // 60}h{minutes % 60:02}m'


def _texts(thread):
    return [comment for comment in thread.get('comments') or [] if comment.get('commentType') == 'text']


def last_progress(pr, iterations, threads):
    """A PR's last progress: its newest push (iteration) or text comment, else its creation."""
    stamps = [_time(item['createdDate']) for item in iterations if item.get('createdDate')]
    stamps += [_time(comment['publishedDate']) for thread in threads for comment in _texts(thread)
               if comment.get('publishedDate')]
    return max(stamps, default=_time(pr['creationDate']))


def _policies(evaluations, states):
    """The blocking machine checks (builds and status checks) in `states`. Reviewer policies are approvals, which a
    published PR waits on James for, and others resolve at completion."""
    names = set()
    for item in evaluations:
        config = item.get('configuration') or {}
        kind = (config.get('type') or {}).get('displayName')
        if config.get('isBlocking') and kind in MACHINE and item.get('status') in states:
            names.add((config.get('settings') or {}).get('displayName') or (config.get('settings') or {}).get(
                'statusName') or kind)
    return sorted(names)


def waits_on(pr, threads, evaluations, owner):
    """(what an active PR waits on, why)."""
    running, failed = _policies(evaluations, RUNNING), _policies(evaluations, FAILED)
    unanswered = [str(thread['id']) for thread in threads
                  if thread.get('status') in ('active', 'pending')
                  and not (thread.get('properties') or {}).get('CodeReviewThreadType') and len(_texts(thread)) == 1]
    if running:
        return 'policy', f"running: {', '.join(running)}"
    if unanswered:
        return owner, f"unanswered thread {', '.join(unanswered)}"
    if failed:
        return owner, f"failed: {', '.join(failed)}"
    if not pr.get('isDraft'):
        return 'James', 'published, awaiting his review'
    return 'review', 'draft with green policies'


def read_pr(dev, org, project, repo, pr_id):
    """(pr, iterations, threads, policy evaluations) for an active PR, None for a closed one; raises when unreadable."""
    parts = [urllib.parse.quote(urllib.parse.unquote(part), safe='') for part in (org, project, repo)]
    pr = dev._fetch_pr(*parts, pr_id)  # pylint: disable=protected-access
    if not isinstance(pr, dict) or pr.get('pullRequestId') != pr_id:
        raise ValueError(f'could not read PR {pr_id}')
    if pr.get('status') != 'active':
        return None
    url = (f'https://dev.azure.com/{parts[0]}/{parts[1]}/_apis/git/repositories/{parts[2]}/pullrequests/{pr_id}'
           f'/iterations?api-version={dev.ADO_API_VERSION}')
    iterations = dev._ado_get_json(url)  # pylint: disable=protected-access
    threads = dev._fetch_pr_threads(*parts, pr_id)  # pylint: disable=protected-access
    if not isinstance(iterations, dict) or not isinstance(iterations.get('value'), list) or threads is None:
        raise ValueError(f'could not read PR {pr_id} iterations or threads')
    project_id = pr['repository']['project']['id']
    evaluations = dev._fetch_pr_policy_evaluations(parts[0], project_id, pr_id)  # pylint: disable=protected-access
    exclude = dev._pr_policy_exclusions()  # pylint: disable=protected-access
    included = [item for item in evaluations if dev._pr_policy_included(item, exclude)]  # pylint: disable=protected-access
    return pr, iterations['value'], threads, included


def _task(text, owner, dev, now):
    """(idle, waits on, reason) for one WIP's text; idle is None when it waits on nobody or is unknown."""
    waiting = WAITING_ON.search(text)
    if waiting:
        since = datetime.strptime(waiting[2], '%Y-%m-%d %H:%M').astimezone()
        who = 'external' if waiting[1].startswith('upstream') else waiting[1]
        return now - since, who, f'{waiting[1]} since {waiting[2]}'
    try:
        links = work_check._linked_prs(text)  # pylint: disable=protected-access
        found = [(link[3], read) for link in links if (read := read_pr(dev, *link))]
    except (OSError, ValueError, KeyError, TypeError) as error:
        return None, '?', f'unknown: {error}'
    if not found:
        return None, 'nobody', 'no open PR and no Waiting on line'
    pr_id, (pr, iterations, threads, evaluations) = min(
        found, key=lambda item: last_progress(item[1][0], item[1][1], item[1][2]))
    waits, reason = waits_on(pr, threads, evaluations, owner)
    return now - last_progress(pr, iterations, threads), waits, f'!{pr_id} {reason}'


def tasks(work_path, dev, now):
    """(idle, waits on, entry id, owner, reason) per active WIP beside `work_path`."""
    rows = []
    for path in sorted((Path(work_path).parent / 'wip').glob('wip-*.md')):
        if '-review-' in path.name:
            continue
        text = path.read_text(encoding='utf-8-sig')
        try:
            header = work_check._tracking_header(text)  # pylint: disable=protected-access
        except ValueError:
            continue
        if header and header['State'] in ('active', 'waiting', 'review'):
            idle, waits, reason = _task(text, header['Owner'], dev, now)
            rows.append((idle, waits, path.stem[len('wip-'):], header['Owner'], reason))
    return rows


def report(rows):
    """Worst first, then the unmeasured tasks, then the idle time summed by what it waits on."""
    known = sorted((row for row in rows if row[0] is not None), key=lambda row: row[0], reverse=True)
    lines = [f'{_duration(idle):>7}  {waits:<7}  {entry} ({owner}): {reason}' for idle, waits, entry, owner, reason
             in known]
    lines += [f"{'-':>7}  {waits:<7}  {entry} ({owner}): {reason}" for idle, waits, entry, owner, reason in rows
              if idle is None]
    totals = {}
    for idle, waits, *_ in known:
        totals[waits] = totals.get(waits, timedelta()) + idle
    if totals:
        lines.append('waiting: ' + ', '.join(f'{waits} {_duration(total)}' for waits, total
                                             in sorted(totals.items(), key=lambda item: item[1], reverse=True)))
    return lines


def main(work_lists, expand, dev):
    """Run `ai team downtime` over the configured work list; exit 1 when a task could not be read."""
    paths = [path for path, kind in work_check.configured(work_lists or {}, expand).items() if kind == 'work']
    if not paths:
        raise ValueError('workLists has no work list to measure.')
    rows = tasks(paths[0], dev, datetime.now(timezone.utc))
    for line in report(rows):
        print(line)
    return 1 if any(row[1] == '?' for row in rows) else 0

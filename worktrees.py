"""`dev wt stale`: every Git worktree under a folder, what it holds, and whether it can go.

A worktree is kept when it changed in the last day, tracked work names it (its folder, branch, or PR appears in an
open WIP, an open ledger or work-list section, or the state file), its PR is active, or an app session works in it.
It can be removed when nothing but ignored files is left in it, its PR (if any) is completed or abandoned, and its
HEAD is published: a cached remote branch or the PR's last source commit contains it, every commit on it is already
upstream by content (as after a rebased publish), or the server has its commit (as for a review checkout of a PR's
commit). Everything else, and anything a failed read leaves unknown, is for a person to decide. Nothing is fetched.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import subprocess

CLOSED = ('completed', 'abandoned')
RECENT = timedelta(hours=24)


def _git(path, *arguments, timeout=600):
    try:
        result = subprocess.run(['git', '--no-pager', '-C', str(path), *arguments], capture_output=True, text=True,
                                encoding='utf-8', errors='replace', timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        return False, str(error)
    return result.returncode == 0, (result.stdout if result.returncode == 0 else result.stderr).strip()


def _same(one, other):
    try:
        return Path(one).resolve() == Path(other).resolve()
    except (OSError, ValueError):
        return False


def _named(item, tracking):
    """The first tracked-work source naming the worktree's folder or branch, '' when none does, or None when it
    couldn't be read. `tracking` is a list of (source, text)."""
    if tracking is None:
        return None
    names = {item['name'], item.get('branch') or '', (item.get('branch') or '').rsplit('/', 1)[-1]} - {''}
    patterns = [re.compile(rf'(?<![\w.-]){re.escape(name)}(?![\w-])', re.I) for name in names]
    if isinstance(item.get('pr'), dict):
        patterns.append(re.compile(rf'(?<!\d){item["pr"]["id"]}(?!\d)'))
    return next((source for source, text in tracking if any(pattern.search(text) for pattern in patterns)), '')


def _changed(path, lines):
    """When the worktree last changed: its HEAD commit, its HEAD or reflog moving, or a changed file's write."""
    times = []
    ok, committed = _git(path, 'log', '-1', '--format=%ct')
    if ok and committed.isdigit():
        times.append(int(committed))
    ok, git_dir = _git(path, 'rev-parse', '--absolute-git-dir')
    candidates = [Path(git_dir) / 'HEAD', Path(git_dir) / 'logs' / 'HEAD'] if ok else []
    candidates += [Path(path) / line[3:].strip().strip('"').split(' -> ')[-1] for line in lines
                   if not line.startswith('!!')]
    for candidate in candidates:
        try:
            times.append(os.stat(candidate).st_mtime)
        except OSError:
            continue
    return datetime.fromtimestamp(max(times), timezone.utc) if times else None


def _upstream(path):
    ok, ref = _git(path, 'rev-parse', '--abbrev-ref', 'origin/HEAD')
    if ok and ref:
        return ref
    return next((ref for ref in ('origin/main', 'origin/master') if _git(path, 'rev-parse', '--verify', ref)[0]), None)


def _published(item, path, url, find_commit):
    """Whether HEAD is published (see the module docstring), or None when it couldn't be told."""
    if item['in_pr'] or item['on_remote']:
        return True
    upstream = _upstream(path)
    if upstream:
        ok, cherry = _git(path, 'cherry', upstream, 'HEAD')
        if ok and not any(line.startswith('+') for line in cherry.splitlines()):
            return True
    try:
        return bool(find_commit(url, item['head'])) if url else False
    except (OSError, ValueError) as error:
        item['commit_error'] = str(error)
        return None


def inspect(path, find_pr, tracking, sessions, find_commit=lambda url, sha: False, now=None):  # pylint: disable=R0913
    """What one folder under the root holds: its branch, HEAD, PR, containment, local changes, and uses.

    `find_pr(remote_url, branch)` returns None (no PR, or not an ADO repository) or {id, status, source}, and
    `find_commit(remote_url, sha)` whether the server has a commit; both raise OSError or ValueError when they can't
    tell. `tracking` is tracked work as (source, text) pairs, `sessions` the app sessions' folders; either is None
    when it couldn't be read."""
    item = {'path': str(path), 'name': path.name}
    ok, top = _git(path, 'rev-parse', '--show-toplevel')
    if not ok or not _same(top, path):
        item['error'] = 'not a Git worktree'
        return item
    ok, listing = _git(path, 'worktree', 'list', '--porcelain')
    main = listing.split('\n', 1)[0].removeprefix('worktree ').strip() if ok else ''
    if not main or _same(main, path):
        item['error'] = 'a main checkout, not a linked worktree' if main else f'cannot list its worktrees: {listing}'
        return item
    item['main'] = main
    item['branch'] = _git(path, 'branch', '--show-current')[1] or None
    ok, head = _git(path, 'rev-parse', 'HEAD')
    item['head'] = head if ok else None
    ok, status = _git(path, 'status', '--porcelain', '--ignored')
    if not ok:
        item['error'] = f'cannot read its status: {status}'
        return item
    lines = status.splitlines()
    item['tracked'] = sum(1 for line in lines if not line.startswith(('??', '!!')))
    item['untracked'] = sum(1 for line in lines if line.startswith('??'))
    item['ignored'] = any(line.startswith('!!') for line in lines)
    changed = _changed(path, lines)
    item['changed'] = changed.isoformat(timespec='minutes') if changed else None
    item['recent'] = bool(changed) and (now or datetime.now(timezone.utc)) - changed < RECENT
    ok, contains = _git(path, 'for-each-ref', '--contains', 'HEAD', '--count=1', '--format=%(refname)', 'refs/remotes')
    item['on_remote'] = bool(contains) if ok and item['head'] else None
    ok, url = _git(path, 'remote', 'get-url', 'origin')
    try:
        item['pr'] = find_pr(url, item['branch']) if ok and item['branch'] else None
    except (OSError, ValueError) as error:
        item['pr'], item['pr_error'] = 'unknown', str(error)
    pr = item['pr']
    item['in_pr'] = None
    if isinstance(pr, dict) and pr.get('source') and item['head']:
        if pr['source'] == item['head']:
            item['in_pr'] = True
        elif _git(path, 'cat-file', '-e', f"{pr['source']}^{{commit}}")[0]:
            item['in_pr'] = _git(path, 'merge-base', '--is-ancestor', item['head'], pr['source'])[0]
    item['published'] = _published(item, path, url if ok else None, find_commit) if item['head'] else None
    item['named'] = _named(item, tracking)
    item['session'] = None if sessions is None else any(_same(folder, path) for folder in sessions)
    return item


def verdict(item):
    """(keep|remove|ask, why) under James's cleanup rules (12-17 11:54-11:55)."""
    if item.get('error'):
        return 'ask', item['error']
    pr = item['pr']
    kept = [why for why, holds in (('it changed in the last 24 hours', item['recent']),
                                   (f"tracked work names it ({item['named']})", item['named']),
                                   ('its PR is active', isinstance(pr, dict) and pr['status'] == 'active'),
                                   ('an app session uses it', item['session'])) if holds]
    if kept:
        return 'keep', '; '.join(kept)
    unknown = [what for what, value in (('tracked work', item['named']), ('app sessions', item['session']),
                                        ('whether HEAD is published', item['published'])) if value is None]
    if pr == 'unknown':
        unknown.append(f"its PR ({item.get('pr_error', 'unreadable')})")
    if unknown:
        return 'ask', f"couldn't read {', '.join(unknown)}"
    if item['tracked'] or item['untracked']:
        return 'ask', f"local changes: {item['tracked']} tracked, {item['untracked']} untracked"
    if isinstance(pr, dict) and pr['status'] not in CLOSED:
        return 'ask', f"PR !{pr['id']} is {pr['status']}"
    owner = f"PR !{pr['id']} {pr['status']}" if isinstance(pr, dict) else 'no PR'
    if item['published']:
        return 'remove', f'{owner}; clean, and HEAD is published'
    return 'ask', f'{owner}, and HEAD is not published anywhere we can see'


def remove(item):
    """Remove one worktree judged `remove`, then its branch when its PR is completed and the branch tip is the PR's
    last source commit. Its HEAD and status are read again first: anything that changed since the survey leaves it
    for a person, and --force is used only when that fresh read finds nothing but ignored files. Returns what
    happened; a refusal starts with "not removed"."""
    ok, head = _git(item['path'], 'rev-parse', 'HEAD')
    if not ok or head != item['head']:
        return 'not removed: its HEAD changed since the survey; ask'
    ok, status = _git(item['path'], 'status', '--porcelain', '--ignored')
    if not ok:
        return f'not removed: cannot read its status again ({status}); ask'
    lines = status.splitlines()
    if any(not line.startswith('!!') for line in lines):
        return 'not removed: it has local changes since the survey; ask'
    ok, output = _git(item['main'], 'worktree', 'remove', *(['--force'] if lines else []), item['path'])
    if not ok:
        return f'not removed: {output}; ask'
    pr, branch = item['pr'], item['branch']
    if isinstance(pr, dict) and pr['status'] == 'completed' and branch and pr.get('source'):
        ok, tip = _git(item['main'], 'rev-parse', f'refs/heads/{branch}')
        if ok and tip == pr['source']:
            ok, output = _git(item['main'], 'branch', '-D', branch)
            return f'removed; branch {branch} deleted' if ok else f'removed; branch {branch} kept: {output}'
    return 'removed'


def survey(root, find_pr, tracking, sessions, find_commit=lambda url, sha: False, now=None):  # pylint: disable=R0913
    """Every folder under `root`, inspected in parallel and judged, sorted by verdict then name."""
    folders = sorted(path for path in Path(root).iterdir() if path.is_dir())
    with ThreadPoolExecutor(max_workers=8) as pool:
        items = list(pool.map(lambda path: inspect(path, find_pr, tracking, sessions, find_commit, now), folders))
    for item in items:
        item['verdict'], item['why'] = verdict(item)
    order = {'remove': 0, 'ask': 1, 'keep': 2}
    return sorted(items, key=lambda item: (order[item['verdict']], item['name']))


def describe(item):
    """One line for a worktree: verdict, folder, branch, PR, changes, and why."""
    pr = item.get('pr')
    pr_text = ('PR unknown' if pr == 'unknown' else f"!{pr['id']} {pr['status']}" if isinstance(pr, dict)
               else 'no PR')
    changes = ('?' if 'tracked' not in item else
               f"{item['tracked']} tracked, {item['untracked']} untracked" + (', ignored' if item['ignored'] else ''))
    return (f"{item['verdict']:<6}  {item['name']}  {item.get('branch') or '-'}  {pr_text}  [{changes}]  "
            f"{item['why']}")

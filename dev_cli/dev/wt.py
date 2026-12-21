"""`dev wt stale`: every Git worktree under a folder and every entry in the workspace temp folder, what it holds, and
whether it can go.

A worktree is kept when it changed in the last day, tracked work names it (its folder, branch, or PR appears in an
open WIP, an open ledger or work-list section, or the state file), its PR is active, or an app session works in it.
It can be removed when nothing but ignored files is left in it, its PR (if any) is completed or abandoned, and its
HEAD is published: a cached remote branch or the PR's last source commit contains it, every commit on it is already
upstream by content (as after a rebased publish), or the server has its commit (as for a review checkout of a PR's
commit). An empty folder Git doesn't know can be removed too. One that is stale but not provably safe to remove (local
changes, an unpublished HEAD, or a loose folder with something in it: a plain one or an orphan worktree whose Git admin
folder is gone) is for the archive, which keeps everything. Anything a failed read leaves unknown is for a person to
decide. Nothing is fetched.

A temp entry is kept when tracked work names it or it changed in the last 7 days, deleted once nothing names it and it
is 30 days unchanged, and archived in between.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import urllib.parse

from dev_cli.core.config import expand_config_path
from dev_cli.dev import cli  # pylint: disable=cyclic-import
# The helpers every family shares stay in cli, some with private names, until they move to dev_cli.core.
# pylint: disable=protected-access

CLOSED = ('completed', 'abandoned')
RECENT = timedelta(hours=24)
TEMP_RECENT, TEMP_OLD = timedelta(days=7), timedelta(days=30)
CLAIM = timedelta(days=30)  # how long an archived item waits for its owner to claim it
ROW = '| Item | Branch | Reason | How it moved |\n| --- | --- | --- | --- |\n'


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


def _link(path):
    path = Path(path)
    return path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())


def _newest(path, floor):
    """The newest write time of `path` and everything under it, following no link or junction, as a UTC datetime; it
    stops early at one on or after `floor`. None when any of it can't be read, so an unreadable part never counts as
    old."""
    try:
        newest = os.lstat(path).st_mtime
    except OSError:
        return None
    folders = [path] if Path(path).is_dir() and not _link(path) else []
    while folders and newest < floor.timestamp():
        try:
            with os.scandir(folders.pop()) as entries:
                for entry in entries:
                    newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
                    if entry.is_dir(follow_symlinks=False) and not _link(entry.path):
                        folders.append(entry.path)
        except OSError:
            return None
    return datetime.fromtimestamp(newest, timezone.utc)


def _loose(path):
    """Why a folder Git can't read moves safely as plain files: it has no `.git`, or its `.git` file names an admin
    folder that is gone. None otherwise, as for a checkout Git refuses for some other reason."""
    marker = Path(path) / '.git'
    if not marker.exists():
        return 'a plain folder, not Git'
    if marker.is_file():
        try:
            admin = Path(marker.read_text(encoding='utf-8').strip().removeprefix('gitdir:').strip())
        except (OSError, UnicodeDecodeError):
            return None
        if not (admin if admin.is_absolute() else Path(path) / admin).exists():
            return 'an orphan worktree: its Git admin folder is gone'
    return None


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
        loose = _loose(path)
        item['error'] = loose or 'not a Git worktree'
        if loose:
            now = now or datetime.now(timezone.utc)
            changed = _newest(path, now - RECENT)
            item.update(loose=True, changed=changed.isoformat(timespec='minutes') if changed else None,
                        recent=None if changed is None else now - changed < RECENT, named=_named(item, tracking),
                        session=None if sessions is None else any(_same(folder, path) for folder in sessions),
                        empty=not any(path.iterdir()))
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
    """(keep|remove|archive|ask, why) under the user's cleanup rules: `archive` is stale but not
    provably safe to remove, and `ask` is anything a read left unknown."""
    if item.get('error') and not item.get('loose'):
        return 'ask', item['error']
    pr = item.get('pr')
    kept = [why for why, holds in (('it changed in the last 24 hours', item['recent']),
                                   (f"tracked work names it ({item['named']})", item['named']),
                                   ('its PR is active', isinstance(pr, dict) and pr['status'] == 'active'),
                                   ('an app session uses it', item['session'])) if holds]
    if kept:
        return 'keep', '; '.join(kept)
    reads = [('tracked work', item['named']), ('app sessions', item['session'])]
    reads += [('when it changed', item['recent'])] if item.get('loose') else [
        ('whether HEAD is published', item['published'])]
    unknown = [what for what, value in reads if value is None]
    if pr == 'unknown':
        unknown.append(f"its PR ({item.get('pr_error', 'unreadable')})")
    if unknown:
        return 'ask', f"couldn't read {', '.join(unknown)}"
    if item.get('loose'):
        return ('remove', 'an empty folder') if item['empty'] else ('archive', item['error'])
    if item['tracked'] or item['untracked']:
        return 'archive', f"local changes: {item['tracked']} tracked, {item['untracked']} untracked"
    if isinstance(pr, dict) and pr['status'] not in CLOSED:
        return 'ask', f"PR !{pr['id']} is {pr['status']}"
    owner = f"PR !{pr['id']} {pr['status']}" if isinstance(pr, dict) else 'no PR'
    if item['published']:
        return 'remove', f'{owner}; clean, and HEAD is published'
    return 'archive', f'{owner}, and HEAD is not published anywhere we can see'


def remove(item):
    """Remove one worktree judged `remove` (an empty loose folder with rmdir, which refuses one no longer empty), then
    its branch when its PR is completed and the branch tip is the PR's
    last source commit. Its HEAD and status are read again first: anything that changed since the survey leaves it
    for a person, and --force is used only when that fresh read finds nothing but ignored files. Returns what
    happened; a refusal starts with "not removed"."""
    if item.get('loose'):
        try:
            Path(item['path']).rmdir()
        except OSError:
            return 'not removed: it is no longer an empty folder; ask'
        return 'removed'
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


def archive(item, folder):
    """Move one item judged `archive` into `folder`, keeping everything in it: a linked worktree with `git worktree
    move` once its HEAD reads as it did in the survey, a loose folder or a temp entry as plain files. Returns what
    happened; a refusal starts with "not archived"."""
    target = Path(folder) / item['name']
    if target.exists() or target.is_symlink():
        return f'not archived: {target} already exists; ask'
    if item.get('main'):
        ok, head = _git(item['path'], 'rev-parse', 'HEAD')
        if not ok or head != item['head']:
            return 'not archived: its HEAD changed since the survey; ask'
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if not item.get('main'):
            shutil.move(item['path'], target)
            return 'archived'
    except OSError as error:
        return f'not archived: {error}; ask'
    ok, output = _git(item['main'], 'worktree', 'move', item['path'], str(target))
    return 'archived' if ok else f'not archived: {output}; ask'


def record(folder, rows, now=None):
    """Add `rows` of (item, branch, why, how it moved) to the dated archive `folder`'s README, which states the claim-by
    date: the folder's date plus 30 days. The rows join the README's last table, or start one."""
    readme = Path(folder) / 'README.md'
    day = (now or datetime.now()).astimezone().date()
    text = readme.read_text(encoding='utf-8') if readme.exists() else (
        f'# Archived stale files, {day:%Y-%m-%d}\n\n`dev wt stale --archive` moved these here, and nothing was '
        f'deleted. Claim an item by {day + CLAIM:%Y-%m-%d} by moving it back; after that this folder can be deleted.\n')
    if not text.rstrip().splitlines()[-1].startswith('|'):
        text = text.rstrip('\n') + '\n\n' + ROW

    def cell(value):
        return str(value).replace('|', '\\|')
    text += ''.join(f'| `{cell(name)}` | {cell(branch)} | {cell(why)} | {cell(how)} |\n'
                    for name, branch, why, how in rows)
    readme.write_text(text, encoding='utf-8', newline='\n')


def temp_survey(root, tracking, now=None):
    """Every entry in the temp folder `root`, judged keep, archive, delete, or ask (see the module docstring), sorted
    by verdict then name."""
    now, items = now or datetime.now(timezone.utc), []
    for path in sorted(Path(root).iterdir()):
        changed = _newest(path, now - TEMP_RECENT)
        item = {'path': str(path), 'name': path.name, 'changed': changed.isoformat(timespec='minutes') if changed
                else None}
        item['named'] = named = _named(item, tracking)
        age = now - changed if changed else None
        if named:
            item['verdict'], item['why'] = 'keep', f'tracked work names it ({named})'
        elif age is not None and age < TEMP_RECENT:
            item['verdict'], item['why'] = 'keep', 'it changed in the last 7 days'
        elif age is None or named is None:
            item['verdict'] = 'ask'
            item['why'] = f"couldn't read {'when it changed' if age is None else 'tracked work'}"
        else:
            item['verdict'] = 'delete' if age >= TEMP_OLD else 'archive'
            item['why'] = f'unchanged for {age.days} days, and nothing names it'
        items.append(item)
    order = {'delete': 0, 'archive': 1, 'ask': 2, 'keep': 3}
    return sorted(items, key=lambda item: (order[item['verdict']], item['name']))


def _writable(function, path, _):
    os.chmod(path, stat.S_IWRITE)
    function(path)


def delete_temp(item, now=None):
    """Delete one temp entry judged `delete`, once a fresh read finds it still 30 days unchanged. Returns what
    happened; a refusal starts with "not deleted"."""
    path, now = Path(item['path']), now or datetime.now(timezone.utc)
    changed = _newest(path, now - TEMP_OLD)
    if changed is None or now - changed < TEMP_OLD:
        return 'not deleted: it changed since the survey, or can no longer be read; ask'
    try:
        if path.is_dir() and not _link(path):
            shutil.rmtree(path, **{'onexc' if sys.version_info >= (3, 12) else 'onerror': _writable})
        else:
            path.unlink()
    except OSError as error:
        return f'not deleted: {error}; ask'
    return 'deleted'


def survey(root, find_pr, tracking, sessions, find_commit=lambda url, sha: False, now=None):  # pylint: disable=R0913
    """Every folder under `root`, inspected in parallel and judged, sorted by verdict then name."""
    folders = sorted(path for path in Path(root).iterdir() if path.is_dir())
    with ThreadPoolExecutor(max_workers=8) as pool:
        items = list(pool.map(lambda path: inspect(path, find_pr, tracking, sessions, find_commit, now), folders))
    for item in items:
        item['verdict'], item['why'] = verdict(item)
    order = {'remove': 0, 'archive': 1, 'ask': 2, 'keep': 3}
    return sorted(items, key=lambda item: (order[item['verdict']], item['name']))


def describe(item):
    """One line for a worktree: verdict, folder, branch, PR, changes, and why."""
    pr = item.get('pr')
    pr_text = ('PR unknown' if pr == 'unknown' else f"!{pr['id']} {pr['status']}" if isinstance(pr, dict)
               else 'no PR')
    changes = ('?' if 'tracked' not in item else
               f"{item['tracked']} tracked, {item['untracked']} untracked" + (', ignored' if item['ignored'] else ''))
    return (f"{item['verdict']:<7}  {item['name']}  {item.get('branch') or '-'}  {pr_text}  [{changes}]  "
            f"{item['why']}")


def _worktree_pr(url, branch):
    """The PR whose source is `branch` in the ADO repository at `url`: its active one, else its newest, as
    {id, status, source}; None when it has none or `url` isn't an ADO repository. Raises ValueError or OSError when
    ADO can't be read."""
    remote = cli._parse_ado_remote(url)
    if not remote:
        return None
    org, project, repo = remote
    query = urllib.parse.urlencode({'searchCriteria.sourceRefName': f'refs/heads/{branch}',
                                    'searchCriteria.status': 'all', '$top': 20, 'api-version': cli.ADO_API_VERSION})
    try:
        data = cli._ado_request('GET', f'https://dev.azure.com/{org}/{project}/_apis/git/repositories/'
                                   f'{urllib.parse.quote(repo, safe="")}/pullrequests?{query}')
    except cli.AdoError as error:
        raise ValueError(str(error)) from error
    if not isinstance(data, dict) or not isinstance(data.get('value'), list):
        raise ValueError('unexpected PR search response')
    prs = [pr for pr in data['value'] if isinstance(pr, dict) and pr.get('pullRequestId')]
    if not prs:
        return None
    pr = next((pr for pr in prs if pr.get('status') == 'active'), None) or max(
        prs, key=lambda pr: pr.get('creationDate') or '')
    return {'id': pr['pullRequestId'], 'status': pr.get('status'),
            'source': (pr.get('lastMergeSourceCommit') or {}).get('commitId')}


def _worktree_commit(url, sha):
    """Whether the ADO repository at `url` has commit `sha`; None when `url` isn't an ADO repository. Raises
    ValueError or OSError when ADO can't be read."""
    remote = cli._parse_ado_remote(url)
    if not remote:
        return None
    org, project, repo = remote
    try:
        cli._ado_request('GET', f'https://dev.azure.com/{org}/{project}/_apis/git/repositories/'
                            f'{urllib.parse.quote(repo, safe="")}/commits/{sha}?api-version={cli.ADO_API_VERSION}')
    except cli.AdoError as error:
        if error.code == 404:
            return False
        raise
    return True


def _open_wips(work_path):
    """(source, text) for each WIP beside the work list that isn't closed, backlog included; one whose header can't
    be read counts as open."""
    import work_check  # pylint: disable=import-outside-toplevel
    for path in sorted((Path(work_path).parent / 'wip').glob('wip-*.md')):
        if '-review-' in path.name:
            continue
        text = path.read_text(encoding='utf-8-sig')
        try:
            header = work_check._tracking_header(text)  # pylint: disable=protected-access
        except ValueError:
            header = None
        if not header or header.get('State') != 'closed':
            yield path.stem, text


def _tracking_text(config):
    """Tracked work as (source, text): the work lists, up to a heading that names done work (`# Done`, `# Work Done
    since ...`), every WIP that isn't closed, and the team state file."""
    import work_check  # pylint: disable=import-outside-toplevel
    parts = []
    for path, kind in work_check.configured(config.get('workLists') or {}, expand_config_path).items():
        text = Path(path).read_text(encoding='utf-8-sig')
        parts.append((Path(path).name, re.split(r'(?m)^# .*\bDone\b.*$', text)[0]))
        if kind == 'work':
            parts += list(_open_wips(path))
    state = ((config.get('ai') or {}).get('teamTick') or {}).get('state')
    if state:
        path = Path(expand_config_path(state))
        parts.append((path.name, path.read_text(encoding='utf-8-sig')))
    return parts


def cmd_wt_stale(args):
    """List every worktree under the workspace's `_wt` folder (or --root) and every entry in its temp folder (or
    --temp) with a verdict. --remove removes the `remove` worktrees and deletes the `delete` temp entries; --archive
    moves the `archive` ones into a dated `_archive` folder whose README lists them and the claim-by date."""
    from dev_cli.ai import app as app_bridge  # pylint: disable=import-outside-toplevel
    config = cli.load_config()
    base = Path(cli.get_base_path(config))
    root = Path(args.root) if args.root else base / '_wt'
    temp = Path(args.temp) if args.temp else base / 'temp'
    if not root.is_dir():
        cli.emit_error(f'No worktree folder at {root}')
        return 1
    try:
        tracking = _tracking_text(config)
    except (OSError, ValueError) as error:
        cli.emit_warn(f'Tracked work unknown, so nothing is removed for lack of it: {error}')
        tracking = None
    try:
        sessions = [row['path'] for row in app_bridge.list_sessions(app_bridge.github_command()) if row.get('path')]
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        cli.emit_warn(f'App sessions unknown, so nothing is removed for lack of them: {error}')
        sessions = None
    cli.get_ado_token()
    items = survey(root, _worktree_pr, tracking, sessions, _worktree_commit)
    entries = temp_survey(temp, tracking) if temp.is_dir() else []
    if args.json:
        print(json.dumps({'worktrees': items, 'temp': entries}, indent=1))
    else:
        for item in items:
            print(describe(item))
        for item in entries:
            print(f"{item['verdict']:<7}  temp/{item['name']}  {item['why']}")
    def tally(found, verdicts):
        return ', '.join(f"{sum(item['verdict'] == verdict for item in found)} {verdict}" for verdict in verdicts)
    print(f"{len(items)} folders under {root}: {tally(items, ('remove', 'archive', 'ask', 'keep'))}")
    if temp.is_dir():
        print(f"{len(entries)} entries in {temp}: {tally(entries, ('delete', 'archive', 'ask', 'keep'))}")
    failed = 0
    if args.remove:
        for item in (item for item in items if item['verdict'] == 'remove'):
            result = remove(item)
            print(f"{item['name']}: {result}")
            failed += result.startswith('not removed')
        for item in (item for item in entries if item['verdict'] == 'delete'):
            result = delete_temp(item)
            print(f"temp/{item['name']}: {result}")
            failed += result.startswith('not deleted')
    if args.archive:
        folder, rows = base / '_archive' / f'{datetime.now():%Y-%m-%d}', []
        for item, into, name in ([(item, folder, item['name']) for item in items] +
                                 [(item, folder / 'temp', f"temp/{item['name']}") for item in entries]):
            if item['verdict'] != 'archive':
                continue
            result = archive(item, into)
            print(f'{name}: {result}')
            failed += result.startswith('not archived')
            if result == 'archived':
                rows.append((name, item.get('branch') or 'none', item['why'],
                             'git worktree move' if item.get('main') else 'plain move'))
        if rows:
            record(folder, rows)
            print(f"Recorded {len(rows)} in {folder / 'README.md'}")
    return 1 if failed else 0


def register(subparsers):
    """Add `dev wt` and its `stale` command to the dev parser."""
    wt_parser = subparsers.add_parser('wt', help='Worktrees under the workspace\'s _wt folder')
    wt_sub = wt_parser.add_subparsers(dest='wt_command', required=True)
    stale_p = wt_sub.add_parser('stale', help='Judge every worktree keep, remove, archive, or ask, and every temp '
                                              'entry keep, archive, delete, or ask; a dry run without --remove or '
                                              '--archive')
    stale_p.add_argument('--remove', action='store_true',
                         help='Remove the worktrees judged remove and delete the temp entries judged delete')
    stale_p.add_argument('--archive', action='store_true',
                         help='Move the worktrees and temp entries judged archive into <workspace>/_archive/<date>')
    stale_p.add_argument('--root', help='Folder of worktrees (default: <workspace>/_wt)')
    stale_p.add_argument('--temp', help='Temp folder (default: <workspace>/temp)')
    stale_p.add_argument('--json', action='store_true',
                         help='Print every worktree\'s and temp entry\'s details as JSON')


def run(args):
    """Run the parsed `dev wt` command."""
    return cmd_wt_stale(args)

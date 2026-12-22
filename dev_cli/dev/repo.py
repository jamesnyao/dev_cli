"""`dev repo`: track, clone, sync and publish repositories, and the detached background sync that its hidden
`__bg_sync__` re-entry runs."""

import argparse
from datetime import datetime, timedelta, timezone
import getpass
import io
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tarfile
import time

from dev_cli.ai import cli
from dev_cli.core.config import expand_config_path
from dev_cli.core import ado_client
from dev_cli.core import dev_config
from dev_cli.core import git_tools
from dev_cli.core import terminal



def _sync_repo_dir():
    """Find the private superproject, or the tool's own repository when standalone."""
    success, parent = git_tools.run_git(dev_config.SCRIPT_DIR, 'rev-parse', '--show-superproject-working-tree')
    if success and parent:
        return Path(parent)
    success, root = git_tools.run_git(dev_config.SCRIPT_DIR, 'rev-parse', '--show-toplevel')
    if not success:
        raise RuntimeError(f"Cannot find the sync repository: {root}")
    return Path(root)


def _bootstrap_repo_path(config):
    """Return the enabled bootstrap checkout, or None when configuration omits one."""
    entries = [repo for repo in config.get('repos', []) if repo.get('bootstrap')]
    if len(entries) > 1:
        terminal.emit_error('Only one repository may set bootstrap: true')
        return False
    if not entries:
        return None
    entry = entries[0]
    devconfig = os.getenv('DEVCONFIG', '')
    if devconfig and devconfig in entry.get('skipOn', []):
        return None
    base_path = Path(dev_config.get_base_path(config))
    path = entry.get('pathLinksTo')
    repo_path = Path(expand_config_path(path)) if path else base_path / entry['path']
    if not (repo_path / '.git').exists():
        terminal.emit_error(f"Bootstrap repository is not initialized at {repo_path}; initialize it there before "
                            "syncing.")
        return False
    try:
        sync_root = _sync_repo_dir()
    except RuntimeError as exc:
        terminal.emit_error(str(exc))
        return False
    if repo_path.resolve() != sync_root.resolve():
        terminal.emit_error(f"Bootstrap repository must be the sync repository: {repo_path}")
        return False
    return repo_path


def _sync_upstream(repo_path):
    """Use the current branch's upstream rather than rebasing feature work onto main."""
    success, upstream = git_tools.run_git(repo_path, 'rev-parse', '--abbrev-ref',
                                          '--symbolic-full-name', '@{upstream}')
    if success and upstream:
        return upstream
    return f"origin/{get_default_branch(repo_path) or 'main'}"


def _git_config_value(key, default=''):
    """Read a value from global git config (e.g. 'user.email'), independent of any repo."""
    try:
        result = subprocess.run(['git', 'config', '--global', key],
                                capture_output=True, text=True, timeout=10)
        return result.stdout.strip() if result.returncode == 0 else default
    except Exception:
        return default


def _normalize_url_for_comparison(url):
    """Normalize a URL for comparison: strip credentials and resolve GitHub SSH aliases."""
    url = git_tools.strip_url_credentials(url)
    # Normalize github.com-* aliases back to github.com
    url = re.sub(r'git@github\.com-[^:]+:', 'git@github.com:', url)
    return url.rstrip('/').removesuffix('.git')


def get_current_branch(repo_path):
    success, branch = git_tools.run_git(repo_path, 'rev-parse', '--abbrev-ref', 'HEAD')
    return branch if success else None


def get_default_branch(repo_path, configured=None):
    """Resolve a repo's default branch.

    ``configured`` is the optional per-repo ``defaultBranch`` from dev_config.json. It
    wins over origin/HEAD when the branch actually exists on origin, so a repo can
    be pinned to a working default (e.g. ``mirror/main``) that is not the remote's
    own HEAD.
    """
    if configured:
        success, _ = git_tools.run_git(repo_path, 'show-ref', '--verify', '--quiet',
                                       f'refs/remotes/origin/{configured}')
        if success:
            return configured
    success, ref = git_tools.run_git(repo_path, 'symbolic-ref', 'refs/remotes/origin/HEAD')
    if success and ref:
        exists, _ = git_tools.run_git(repo_path, 'show-ref', '--verify', '--quiet', ref)
        if exists:
            return ref.replace('refs/remotes/origin/', '')
    for branch in ['main', 'master']:
        success, _ = git_tools.run_git(repo_path, 'show-ref', '--verify', '--quiet', f'refs/remotes/origin/{branch}')
        if success:
            return branch
    return None


def get_branch_age_days(repo_path):
    success, timestamp = git_tools.run_git(repo_path, 'log', '-1', '--format=%ct')
    if not success or not timestamp:
        return 0
    try:
        commit_time = datetime.fromtimestamp(int(timestamp), tz=timezone.utc)
        return (datetime.now(timezone.utc) - commit_time).days
    except Exception:
        return 0


# Age at which local work is considered abandoned: a stale branch is offered up for
# switching, and stale uncommitted changes on a default branch are stashed and reset.
STALE_DAYS = 14


def get_dirty_paths(repo_path):
    """Return real local changes, excluding byte-identical normalization artifacts.

    None means inspection failed; callers must not reset the working tree.
    """
    try:
        result = subprocess.run(
            ['git', '-C', str(repo_path), 'status', '--porcelain=v2', '-z',
             '--untracked-files=all', '--ignore-submodules=none'],
            capture_output=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        terminal.emit_error(f"Cannot inspect local changes in {repo_path}: {exc}")
        return None
    if result.returncode != 0:
        terminal.emit_error(f"Cannot inspect local changes in {repo_path}: {os.fsdecode(result.stderr).strip()}")
        return None
    if not result.stdout:
        return []
    success, root_prefix = git_tools.run_git(repo_path, 'rev-parse', '--show-cdup')
    if not success:
        terminal.emit_error(f"Cannot locate repository root for {repo_path}")
        return None

    paths = []
    records = iter(os.fsdecode(result.stdout).split('\0'))
    for record in records:
        if not record or record.startswith('#'):
            continue
        if record.startswith('? '):
            paths.append(root_prefix + record[2:])
            continue
        field_count = {'1': 8, '2': 9, 'u': 10}.get(record[0])
        if field_count is None:
            terminal.emit_error(f"Unexpected git status record in {repo_path}: {record!r}")
            return None
        fields = record.split(' ', field_count)
        if len(fields) != field_count + 1:
            terminal.emit_error(f"Incomplete git status record in {repo_path}: {record!r}")
            return None
        path = root_prefix + fields[-1]
        if fields[0] == '2':
            next(records, None)  # The rename source is a separate NUL-delimited record.
        if (fields[0] == '1' and fields[1:3] == ['.M', 'N...']
                and fields[3] in ('100644', '100755')
                and fields[3] == fields[4] == fields[5] and fields[6] == fields[7]):
            success, raw_sha = git_tools.run_git(repo_path, 'hash-object', '--no-filters', '--', path)
            if not success:
                terminal.emit_error(f"Cannot hash local file {path!r} in {repo_path}")
                return None
            if raw_sha == fields[7]:
                continue
        paths.append(path)
    return paths


def get_dirty_age_days(repo_path, paths=None):
    """Age in days of the newest uncommitted change in the working tree.

    Measured from file mtimes rather than commit dates: a default branch that tracks
    origin has a recent last commit even when the local edit sitting on top of it is
    months old, so ``get_branch_age_days`` cannot answer this. Normalization
    artifacts are excluded. Returns ``None`` when no real change can be dated,
    which callers should treat as "do not touch".
    """
    if paths is None:
        paths = get_dirty_paths(repo_path)
    if not paths:
        return None

    newest = None
    for path in paths:
        try:
            mtime = (Path(repo_path) / path).stat().st_mtime
        except OSError:
            continue
        if newest is None or mtime > newest:
            newest = mtime

    if newest is None:
        return None
    # Compare epoch floats: datetime.now() truncates to microseconds, which rounds an
    # exactly-N-day-old mtime down to N-1.
    return int((time.time() - newest) // 86400)


SYNC_STATE_DIR = Path.home() / '.dev' / 'sync-state'


def _sync_state_paths(name):
    safe = name.replace('/', '__').replace('\\', '__')
    return (
        SYNC_STATE_DIR / f'{safe}.json',
        SYNC_STATE_DIR / f'{safe}.log',
    )


def _load_sync_state(name):
    state_path, _ = _sync_state_paths(name)
    if not state_path.exists():
        return None
    try:
        with open(state_path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


def _save_sync_state(name, state):
    state_path, _ = _sync_state_paths(name)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix('.json.tmp')
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, state_path)


def _clear_sync_state(name):
    state_path, log_path = _sync_state_paths(name)
    for p in (state_path, log_path):
        try:
            p.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def _is_pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if sys.platform == 'win32':
        try:
            result = subprocess.run(
                ['tasklist', '/FI', f'PID eq {pid}', '/NH'],
                capture_output=True, text=True, timeout=5,
            )
            return str(pid) in result.stdout
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def _format_duration(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return f'{seconds}s'
    if seconds < 3600:
        return f'{seconds // 60}m {seconds % 60}s'
    return f'{seconds // 3600}h {(seconds % 3600) // 60}m'


def _spawn_background_sync(name, ops, label):
    """Spawn a detached background process running a list of ops; record state.

    Each op is a dict ``{'argv': [...], 'cwd': '...'}``.
    """
    state_path, log_path = _sync_state_paths(name)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    payload = json.dumps({
        'name': name,
        'ops': ops,
        'state_path': str(state_path),
        'log_path': str(log_path),
    })
    cmd = [sys.executable, str(dev_config.SCRIPT_DIR / 'dev.py'), '__bg_sync__', payload]

    popen_kwargs = {
        'stdin': subprocess.DEVNULL,
        'stdout': subprocess.DEVNULL,
        'stderr': subprocess.DEVNULL,
        'close_fds': True,
    }
    if sys.platform == 'win32':
        popen_kwargs['creationflags'] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        popen_kwargs['start_new_session'] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)  # pylint: disable=consider-using-with

    _save_sync_state(name, {
        'pid': proc.pid,
        'name': name,
        'label': label,
        'started_at': datetime.now(timezone.utc).isoformat(),
        'status': 'running',
        'log_path': str(log_path),
        'ops': ops,
    })
    return proc.pid


def cmd_bg_sync(args):
    """Hidden subcommand: run a sequence of ops, log output, write status.

    Invoked only via ``_spawn_background_sync`` in a detached child process.
    """
    payload = json.loads(args.payload)
    name = payload['name']
    ops = payload['ops']
    state_path = Path(payload['state_path'])
    log_path = Path(payload['log_path'])

    log_path.parent.mkdir(parents=True, exist_ok=True)
    final_status = 'succeeded'
    final_exit = 0
    try:
        with open(log_path, 'w', encoding='utf-8') as log:
            for op in ops:
                argv = list(op['argv'])
                cwd = op.get('cwd') or None
                log.write(f"$ (cd {cwd}) {' '.join(argv)}\n")
                log.flush()
                # Resolve cmd via shell on Windows so .bat/.cmd shims work
                use_shell = sys.platform == 'win32'
                result = subprocess.run(
                    argv, stdout=log, stderr=subprocess.STDOUT,
                    cwd=cwd, shell=use_shell,
                )
                if result.returncode != 0:
                    final_status = 'failed'
                    final_exit = result.returncode
                    break
    except Exception as exc:
        final_status = 'failed'
        final_exit = -1
        try:
            with open(log_path, 'a', encoding='utf-8') as log:
                log.write(f"\n[bg-sync] exception: {exc}\n")
        except Exception:
            pass

    state = {}
    if state_path.exists():
        try:
            with open(state_path, 'r', encoding='utf-8') as f:
                state = json.load(f)
        except Exception:
            state = {}
    state.update({
        'name': name,
        'status': final_status,
        'exit_code': final_exit,
        'finished_at': datetime.now(timezone.utc).isoformat(),
        'log_path': str(log_path),
    })
    try:
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump(state, f, indent=2)
    except Exception:
        pass
    return 0


def _report_background_sync_status(name):
    """Check a repo's background sync state, print status, clean up if done.

    Returns True if a background job is still running (caller should skip
    further work on this repo).
    """
    state = _load_sync_state(name)
    if not state:
        return False

    status = state.get('status', 'running')
    log_path = state.get('log_path', '')

    if status == 'running':
        pid = state.get('pid')
        if _is_pid_alive(pid):
            duration = ''
            try:
                started = datetime.fromisoformat(state['started_at'])
                duration = ' (' + _format_duration(
                    (datetime.now(timezone.utc) - started).total_seconds()
                ) + ')'
            except Exception:
                pass
            label = state.get('label', 'sync')
            print(
                f"{terminal.Colors.CYAN}[BG-RUN]{terminal.Colors.NC} {name}: {label} still running"
                f"{duration} (PID {pid}, log: {log_path})"
            )
            return True
        print(
            f"{terminal.Colors.RED}[BG-X]{terminal.Colors.NC} {name}: background job died unexpectedly "
            f"(PID {pid}, log: {log_path})"
        )
        _clear_sync_state(name)
        return False

    if status == 'succeeded':
        print(f"{terminal.Colors.GREEN}[BG-OK]{terminal.Colors.NC} {name}: {state.get('label', 'sync')} completed in "
              "background")
    else:
        exit_code = state.get('exit_code', '?')
        print(f"{terminal.Colors.RED}[BG-X]{terminal.Colors.NC} {name}: background job failed "
              f"(exit {exit_code}, log: {log_path})")
    _clear_sync_state(name)
    return False


def _clear_pinned_index_bits(repo_path):
    """Clear ``skip-worktree`` / ``assume-unchanged`` bits, returning the cleared paths.

    Those bits make git refuse a branch switch ("Entry '<path>' not uptodate. Cannot
    merge.") because it will not overwrite a file it was told to ignore. The pin is
    local index state, not content, so clearing it destroys nothing: the file's own
    changes become visible to git again and are stashed by the caller.
    """
    success, listing = git_tools.run_git(repo_path, 'ls-files', '-v')
    if not success or not listing:
        return []

    skip_worktree, assume_unchanged = [], []
    for line in listing.splitlines():
        if len(line) < 3 or line[1] != ' ':
            continue
        tag, path = line[0], line[2:].strip()
        if tag == 'S':
            skip_worktree.append(path)
        elif tag.islower():  # lowercase tags mark assume-unchanged
            assume_unchanged.append(path)

    cleared = []
    # One flag per invocation: git accepts `--no-skip-worktree --no-assume-unchanged`
    # together and exits 0, but only the last flag takes effect, silently leaving the
    # other bit set.
    for flag, paths in (('--no-skip-worktree', skip_worktree),
                        ('--no-assume-unchanged', assume_unchanged)):
        if not paths:
            continue
        result = subprocess.run(
            ['git', '-C', str(repo_path), 'update-index', flag, '--', *paths],
            capture_output=True, text=True, check=False,
        )
        if result.returncode == 0:
            cleared.extend(paths)
    return cleared


def _stash_before_switch(repo_path, branch):
    """Stash uncommitted work so a forced checkout stays recoverable.

    Returns the stash label if something was stashed, otherwise None.
    """
    if not git_tools.run_git(repo_path, 'status', '--porcelain')[1]:
        return None
    label = f'dev-sync {branch} {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}'
    result = subprocess.run(
        ['git', '-C', str(repo_path), 'stash', 'push', '--include-untracked', '-m', label],
        capture_output=True, text=True, check=False,
    )
    return label if result.returncode == 0 else None


def check_stale_branch(repo_path, name, slow_sync=False, sync_command=None, default_branch=None,
                       assume_yes=False):
    current = get_current_branch(repo_path)
    if not current or current == 'HEAD':
        return

    default = get_default_branch(repo_path, default_branch)
    if current.startswith('mirror/') and current != default:
        return

    age_days = get_branch_age_days(repo_path)
    if age_days < STALE_DAYS:
        return

    if not default or current == default:
        return

    print(f"{terminal.Colors.YELLOW}[WARN]{terminal.Colors.NC} {name}: branch '{current}' is {age_days} days old")
    if not terminal.confirm(f"  Switch to '{default}'? [Y/n] ", default_yes=True, assume_yes=assume_yes):
        return

    # The switch below is a forced checkout + hard reset, so clear anything that
    # blocks it and park the working tree in a stash first. Both steps are
    # recoverable; without them the switch either fails outright on a pinned file
    # or silently discards uncommitted work.
    unpinned = _clear_pinned_index_bits(repo_path)
    if unpinned:
        print(f"  {terminal.Colors.YELLOW}unpinned{terminal.Colors.NC} {len(unpinned)} file(s) "
              f"(skip-worktree/assume-unchanged): {', '.join(unpinned)}")
    stashed = _stash_before_switch(repo_path, current)
    if stashed:
        print(f"  {terminal.Colors.YELLOW}stashed{terminal.Colors.NC} local changes as \"{stashed}\" "
              f"(recover with git stash list)")

    repo_path_str = str(repo_path)
    ops = [
        {'argv': ['git', '-C', repo_path_str, 'fetch', 'origin'], 'cwd': None},
        {'argv': ['git', '-C', repo_path_str, 'checkout', '-f', default], 'cwd': None},
        {'argv': ['git', '-C', repo_path_str, 'reset', '--hard', f'origin/{default}'], 'cwd': None},
    ]
    label = f'switching {current} -> {default}'
    if sync_command:
        hook_cwd = str(Path(repo_path).parent)
        ops.append({'argv': shlex.split(sync_command), 'cwd': hook_cwd})
        label += f' + {sync_command}'

    if slow_sync:
        pid = _spawn_background_sync(name, ops, label=label)
        _, log_path = _sync_state_paths(name)
        print(
            f"{terminal.Colors.CYAN}[BG]{terminal.Colors.NC} {name} {label} "
            f"in background (PID {pid}, log: {log_path})"
        )
        return

    use_shell = sys.platform == 'win32'
    for op in ops:
        result = subprocess.run(op['argv'], cwd=op.get('cwd'), check=False, shell=use_shell)
        if result.returncode != 0:
            terminal.emit_error(f"{name}: switch to {default} failed at "
                                f"`{' '.join(op['argv'])}`; still on {current}")
            return
    terminal.emit_ok(f"Switched to {default}")


def _sync_repo_latest(repo_path, default_branch=None):
    """Fetch origin and bring the local default branch up to origin's HEAD.

    Work is never destroyed without a recovery path. On a clean default branch the
    repo is hard-reset to ``origin/<default>``. On a default branch with uncommitted
    changes, the changes are left alone until they are ``STALE_DAYS`` old, after which
    they are stashed (recoverable via ``git stash list``) and the branch is reset. On a
    feature branch the current branch and working tree are untouched and only the local
    default ref is fast-forwarded. ``default_branch`` is the repo's configured
    ``defaultBranch``, if any. Returns ``(status, default_branch)`` where status is
    one of: ``updated`` (advanced to origin), ``current`` (already up to date),
    ``reset`` (stale changes stashed, branch reset to origin), ``dirty`` (recent
    uncommitted changes, left as-is), ``dirty-unknown`` (age unavailable),
    ``stash-failed`` or ``stash-incomplete`` (local work could not be cleared),
    ``diverged`` (local default has commits origin doesn't, left as-is), or ``failed``.
    Byte-identical normalization artifacts do not block an update.
    """
    repo_path_str = str(repo_path)

    def _git(*argv, timeout=None):
        return subprocess.run(
            ['git', '-C', repo_path_str, *argv],
            capture_output=True, text=True, timeout=timeout,
        )

    try:
        if _git('fetch', '--prune', 'origin').returncode != 0:
            return 'failed', None
    except Exception:
        return 'failed', None

    default = get_default_branch(repo_path, default_branch)
    if not default:
        return 'failed', None

    ok_remote, remote_sha = git_tools.run_git(repo_path, 'rev-parse', f'origin/{default}')
    if not ok_remote:
        return 'failed', default
    ok_local, local_sha = git_tools.run_git(repo_path, 'rev-parse', default)

    current = get_current_branch(repo_path)
    if current == default:
        dirty_paths = get_dirty_paths(repo_path)
        if dirty_paths is None:
            return 'failed', default
        if dirty_paths:
            # Recent work is left alone; only changes abandoned for STALE_DAYS are
            # cleared, and they are stashed first so the reset stays recoverable.
            age = get_dirty_age_days(repo_path, dirty_paths)
            if age is None:
                return 'dirty-unknown', default
            if age < STALE_DAYS:
                return 'dirty', default
            label = f'dev-sync {default} {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}'
            if _git('stash', 'push', '--include-untracked', '-m', label).returncode != 0:
                return 'stash-failed', default
            remaining = get_dirty_paths(repo_path)
            if remaining is None:
                return 'failed', default
            if remaining:
                # A stash can contain real work even if some files remain dirty.
                return 'stash-incomplete', default
            if ok_local and local_sha == remote_sha:
                return 'reset', default
            if _git('reset', '--hard', f'origin/{default}').returncode == 0:
                return 'reset', default
            return 'failed', default
        if ok_local and local_sha == remote_sha:
            return 'current', default
        if _git('reset', '--hard', f'origin/{default}').returncode == 0:
            return 'updated', default
        return 'failed', default

    # On a feature branch or detached HEAD: fast-forward the local default ref only,
    # without checkout, so the current branch and working tree are untouched.
    if ok_local and local_sha == remote_sha:
        return 'current', default
    # A refspec fetch fast-forwards refs/heads/<default>; git refuses a non
    # fast-forward, so a diverged local default is preserved rather than rewritten.
    if _git('fetch', 'origin', f'{default}:{default}').returncode == 0:
        return 'updated', default
    return 'diverged', default


def compute_repo_name(repo_path, base_path=None):
    """Compute repo name, using parent/name format for gclient enlistments."""
    repo_path = Path(os.path.abspath(str(repo_path)))

    parent = repo_path.parent
    if base_path and parent == Path(os.path.abspath(str(base_path))):
        return repo_path.name
    if (parent / '.gclient').exists():
        return f"{parent.name}/{repo_path.name}"

    if base_path:
        base_path = Path(os.path.abspath(str(base_path)))
        try:
            rel_path = repo_path.relative_to(base_path)
            parts = rel_path.parts
            if len(parts) >= 2:
                intermediate = base_path / parts[0]
                if (intermediate / '.gclient').exists():
                    return '/'.join(parts[:2])
        except ValueError:
            pass

    return repo_path.name


def cmd_repo_add(args):
    """Add a Git repository to tracking."""
    target_path = Path(args.path).resolve()
    display_path = Path(os.path.abspath(args.path))

    if not target_path.exists():
        terminal.emit_error(f"Path does not exist: {target_path}")
        return 1

    git_dir = target_path / '.git'
    if not target_path.is_dir() or not git_dir.exists():
        terminal.emit_error(f"Not a Git repository: {display_path}")
        return 1

    config = dev_config.load_config()
    remote_url = git_tools.get_remote_url(target_path, normalize=True, host_aliases=config.get('githubHostAliases', {}))
    if not remote_url:
        terminal.emit_warn("No 'origin' remote found")

    base_path = dev_config.get_base_path()
    repo_name = compute_repo_name(display_path, base_path)
    entry = next((dict(repo) for repo in config['repos'] if repo['path'] == repo_name), {})
    config['repos'] = [r for r in config['repos'] if r['path'] != repo_name]

    entry.update(path=repo_name, remoteUrl=remote_url)
    linked = display_path != target_path
    if linked and os.name == 'nt':
        # Resolving a Windows path also expands 8.3 names, which are not links.
        try:
            linked = any(path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                         for path in (display_path, *display_path.parents))
        except OSError as error:
            terminal.emit_warn(f"Could not verify whether {display_path} is a link: {error}. Recording the resolved "
                               "path.")
    if linked:
        try:
            relative = target_path.relative_to(Path.home().resolve())
        except ValueError:
            entry['pathLinksTo'] = str(target_path)
        else:
            entry['pathLinksTo'] = '~' if relative == Path('.') else f'$HOME/{relative.as_posix()}'
    if getattr(args, 'slow_sync', False):
        entry['slowSync'] = True
    if getattr(args, 'sync_command', None):
        entry['syncCommand'] = args.sync_command
    if getattr(args, 'default_branch', None):
        entry['defaultBranch'] = args.default_branch
    config['repos'].append(entry)

    dev_config.save_config(config)
    print(f"{terminal.Colors.GREEN}Added repository: {repo_name}{terminal.Colors.NC}")
    print(f"  Remote: {terminal.Colors.CYAN}{remote_url}{terminal.Colors.NC}")
    print(f"  Path: {display_path}")
    if entry.get('defaultBranch'):
        print(f"  {terminal.Colors.CYAN}Default branch: {entry['defaultBranch']} "
              f"(synced instead of origin/HEAD){terminal.Colors.NC}")
    if entry.get('slowSync'):
        print(f"  {terminal.Colors.CYAN}Slow sync: enabled (pull operations run in background){terminal.Colors.NC}")
    if entry.get('syncCommand'):
        print(f"  {terminal.Colors.CYAN}Sync hook: enabled "
              f"(runs `{entry['syncCommand']}` after branch switch){terminal.Colors.NC}")
    return 0


def cmd_repo_remove(args):
    """Remove a repository from tracking without deleting its checkout."""
    config = dev_config.load_config()
    name = args.name.replace('\\', '/')
    if name.startswith('./'):
        name = name[2:]

    original_count = len(config['repos'])
    config['repos'] = [r for r in config['repos'] if r['path'] != name]

    if len(config['repos']) < original_count:
        dev_config.save_config(config)
        print(f"{terminal.Colors.GREEN}Removed repository: {name}{terminal.Colors.NC}")
        return 0

    terminal.emit_error(f"'{name}' is not tracked")
    return 1


def cmd_repo_list(args):
    """List all tracked repositories."""
    config = dev_config.load_config()
    print(f"{terminal.Colors.BLUE}Tracked Repositories:{terminal.Colors.NC}")

    if not config['repos']:
        print(f"{terminal.Colors.YELLOW}[WARN]{terminal.Colors.NC} No repositories tracked yet.")
        print("Use 'dev repo add <path>' to add a repository.")
        return 0

    base_path = Path(dev_config.get_base_path())
    for repo in sorted(config['repos'], key=lambda r: r['path']):
        repo_path = base_path / repo['path'].replace('/', os.sep)
        link_to = repo.get('pathLinksTo')
        if link_to:
            repo_path = Path(expand_config_path(link_to))
        _, url = git_tools.run_git(repo_path, 'remote', 'get-url', 'origin')
        url = url or repo.get('remoteUrl', 'N/A')
        print(f"  {repo['path']}  {terminal.Colors.CYAN}{url}{terminal.Colors.NC}")

    print(f"Total: {terminal.Colors.GREEN}{len(config['repos'])}{terminal.Colors.NC} repositories")

    return 0


def _build_commit_message(repo_path=None):
    """Build a descriptive commit message from staged changes."""
    repo_path = repo_path or dev_config.SCRIPT_DIR
    _, status = git_tools.run_git(repo_path, 'diff', '--cached', '--name-status')
    if not status:
        return 'Auto-sync'

    added, modified, deleted = [], [], []
    for line in status.strip().split('\n'):
        if not line:
            continue
        parts = line.split('\t', 1)
        if len(parts) != 2:
            continue
        status_char, filepath = parts[0], parts[1]
        p = Path(filepath)
        # Show parent_dir/filename for disambiguation
        if len(p.parts) >= 2:
            short = f"{p.parts[-2]}/{p.name}"
        else:
            short = p.name
        if status_char.startswith('A'):
            added.append(short)
        elif status_char.startswith('M'):
            modified.append(short)
        elif status_char.startswith('D'):
            deleted.append(short)

    lines = []
    if added:
        lines.append(f"A: {', '.join(added)}")
    if modified:
        lines.append(f"M: {', '.join(modified)}")
    if deleted:
        lines.append(f"D: {', '.join(deleted)}")

    if not lines:
        return 'Auto-sync'

    msg = ' | '.join(lines)
    if len(msg) > 200:
        total = len(added) + len(modified) + len(deleted)
        msg = f'{total} files ({len(added)} added, {len(modified)} modified, {len(deleted)} deleted)'
    return msg


def _commit_pending(repo_path):
    """Stage and commit every pending rcfiles change; False after reporting a failure."""
    success, output = git_tools.run_git(repo_path, 'add', '-A')
    if not success:
        terminal.emit_error(f"Cannot stage rcfiles: {output}")
        return False
    success, status = git_tools.run_git(repo_path, 'status', '--porcelain')
    if not success:
        terminal.emit_error(f"Cannot inspect rcfiles: {status}")
        return False
    if status:
        success, output = git_tools.run_git(repo_path, 'commit', '-m', _build_commit_message(repo_path))
        if not success:
            terminal.emit_error(f"Cannot commit rcfiles: {output}")
            return False
    return True


def sync_rcfiles_push(pulled=False):
    """Commit any pending changes and push to remote."""
    repo_path = _sync_repo_dir()
    if not _commit_pending(repo_path):
        return False

    upstream = _sync_upstream(repo_path)
    success, ahead_behind = git_tools.run_git(repo_path, 'rev-list', '--left-right', '--count', f'HEAD...{upstream}')
    if not success:
        terminal.emit_error(f"Cannot compare rcfiles with {upstream}: {ahead_behind}")
        return False
    try:
        ahead, _ = ahead_behind.split()
        ahead = int(ahead)
    except ValueError:
        terminal.emit_error(f"Invalid revision counts: {ahead_behind}")
        return False

    if ahead > 0:
        success, output = git_tools.run_git(repo_path, 'push')
        if success:
            log_range = f'{upstream}~{ahead}..{upstream}'
            _, log = git_tools.run_git(repo_path, 'log', log_range, '--oneline')
            terminal.emit_ok(f"rcfiles pushed ({ahead} commits)")
            for line in log.strip().splitlines():
                print(f"     {line}")
        else:
            terminal.emit_error(f"Failed to push rcfiles: {output}")
            return False
    else:
        if not pulled:
            terminal.emit_ok("rcfiles up to date")
    return True


def _sync_submodules(base_path):
    """Update published, clean submodules; let the parent sync commit their pointers."""
    if not (base_path / '.gitmodules').exists():
        return True
    success, paths = git_tools.run_git(base_path, 'config', '--file', '.gitmodules',
                                       '--get-regexp', r'^submodule\..*\.path$')
    if not success:
        terminal.emit_error(f"Cannot read submodule paths: {paths}")
        return False
    for line in paths.splitlines():
        child = base_path / line.split(None, 1)[1]
        if not (child / '.git').exists():
            continue
        success, status = git_tools.run_git(child, 'status', '--porcelain')
        if not success or status:
            terminal.emit_error(f"Submodule {child} has local changes or cannot be inspected; "
                                f"commit and push it separately before syncing. {status}")
            return False
        success, unpublished = git_tools.run_git(child, 'rev-list', 'HEAD', '--not', '--remotes')
        if not success or unpublished:
            terminal.emit_error(f"Submodule {child} has unpublished commits or cannot be inspected; "
                                f"push it before syncing. {unpublished}")
            return False
    success, output = git_tools.run_git(base_path, 'submodule', 'update', '--init', '--recursive',
                                        '--remote', '--merge')
    if not success:
        terminal.emit_error(f"Submodule update failed: {output}")
        return False
    for line in paths.splitlines():
        child = base_path / line.split(None, 1)[1]
        success, unpublished = git_tools.run_git(child, 'rev-list', 'HEAD', '--not', '--remotes')
        if not success or unpublished:
            terminal.emit_error(f"Submodule {child} needs its merge committed and pushed before "
                                f"the parent can sync. {unpublished}")
            return False
    terminal.emit_ok("Submodules updated")
    return True


def _ensure_link(link_path, repo_path):
    """Create a link from link_path -> repo_path if needed.

    Uses a symlink; on Windows, where symlinks require elevation, falls back
    to a directory junction (equivalent here and needs no privilege).
    """
    if link_path == repo_path:
        return
    if terminal.is_dir_link(link_path):
        if link_path.resolve() == repo_path.resolve():
            return
        try:
            link_path.unlink()
        except (OSError, PermissionError):
            link_path.rmdir()
    elif link_path.exists():
        return
    link_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        link_path.symlink_to(repo_path, target_is_directory=True)
    except OSError:
        if os.name != 'nt':
            raise
        result = subprocess.run(
            ['cmd', '/c', 'mklink', '/J', str(link_path), str(repo_path)],
            capture_output=True, text=True
        )
        if result.returncode != 0:
            raise


def _tool_source():
    """The bootstrap tool's code as it is now, the dev.py entry and the dev_cli package, so an update to either one
    restarts on the new code."""
    paths = [dev_config.SCRIPT_DIR / 'dev.py', *sorted((dev_config.SCRIPT_DIR / 'dev_cli').rglob('*.py'))]
    return b''.join(path.relative_to(dev_config.SCRIPT_DIR).as_posix().encode() + b'\0' + path.read_bytes()
                    for path in paths)


def _self_update(repo_path):
    """Update the parent and its submodules, then restart with the updated tool."""
    success, old_hash = git_tools.run_git(repo_path, 'rev-parse', 'HEAD')
    if not success:
        terminal.emit_error(f"Cannot inspect bootstrap repository: {old_hash}")
        return False
    success, branch = git_tools.run_git(repo_path, 'symbolic-ref', '--quiet', '--short', 'HEAD')
    if not success:
        terminal.emit_error("Bootstrap repository has a detached HEAD; switch to a branch before syncing.")
        return False
    try:
        old_source = _tool_source()
    except OSError as exc:
        terminal.emit_error(f"Cannot read the bootstrap tool: {exc}")
        return False
    _, remote = git_tools.run_git(repo_path, 'config', '--get', f'branch.{branch}.remote')
    success, output = git_tools.run_git(repo_path, 'fetch', remote or 'origin')
    if not success:
        terminal.emit_error(f"Cannot fetch bootstrap repository: {output}")
        return False
    if not _sync_submodules(repo_path):
        return False
    if not _commit_pending(repo_path):
        return False

    _, pre_fetch_hash = git_tools.run_git(repo_path, 'rev-parse', 'HEAD')

    upstream = _sync_upstream(repo_path)
    success, ahead_behind = git_tools.run_git(repo_path, 'rev-list', '--left-right', '--count', f'HEAD...{upstream}')
    if not success:
        terminal.emit_error(f"Cannot compare rcfiles with {upstream}: {ahead_behind}")
        return False
    try:
        _, behind = ahead_behind.split()
        behind = int(behind)
    except ValueError:
        terminal.emit_error(f"Invalid revision counts: {ahead_behind}")
        return False

    if behind > 0:
        success, output = git_tools.run_git(repo_path, 'rebase', upstream)
        if not success:
            git_tools.run_git(repo_path, 'rebase', '--abort')
            terminal.emit_error(f"Rebase conflict in rcfiles. Please resolve manually. {output}")
            return False

    if behind > 0 and not _sync_submodules(repo_path):
        return False
    success, new_hash = git_tools.run_git(repo_path, 'rev-parse', 'HEAD')
    if not success:
        terminal.emit_error(f"Cannot inspect bootstrap repository after update: {new_hash}")
        return False

    if old_hash != new_hash or old_source != _tool_source():
        if pre_fetch_hash != new_hash:
            os.environ['_DEV_PULLED_RCFILES'] = ''
            _, log = git_tools.run_git(repo_path, 'log', '--oneline', f'{pre_fetch_hash}..{new_hash}')
            if log:
                os.environ['_DEV_PULLED_RCFILES'] = log
        runtime_path = dev_config.SCRIPT_DIR / 'runtime.py'
        command = ([sys.executable, '-I', str(runtime_path), '--dev'] if runtime_path.is_file()
                   else [sys.executable, str(dev_config.SCRIPT_DIR / 'dev.py')])
        environment = os.environ.copy()
        environment['_DEV_BOOTSTRAP_UPDATED'] = json.dumps([str(repo_path.resolve()), new_hash])
        try:
            result = subprocess.run(command + sys.argv[1:], env=environment)
        except OSError as exc:
            terminal.emit_error(f"Cannot restart the updated bootstrap tool: {exc}")
            return False
        sys.exit(result.returncode)
    return True


def _sync_tooling():
    """Fast-forward the sync repository to its upstream and check out its pinned submodules, or refuse and say why.
    Never commits, pushes, stashes, switches branches, prompts, or touches another repository."""
    try:
        repo = _sync_repo_dir()
    except RuntimeError as exc:
        terminal.emit_error(f'Tooling not synced: {exc}')
        return 1

    def refuse(reason):
        terminal.emit_error(f'Tooling not synced: {reason}')
        return 1

    if not git_tools.run_git(repo, 'symbolic-ref', '--quiet', '--short', 'HEAD')[0]:
        return refuse(f'{repo} has a detached HEAD')
    success, status = git_tools.run_git(repo, 'status', '--porcelain', '--ignore-submodules=all')
    if not success or status:
        return refuse(f'{repo} has local changes: {status}')
    success, paths = git_tools.run_git(repo, 'config', '--file', '.gitmodules', '--get-regexp',
                                       r'^submodule\..*\.path$')
    children = [repo / line.split(None, 1)[1] for line in paths.splitlines()] if success else []
    for child in (child for child in children if (child / '.git').exists()):
        success, status = git_tools.run_git(child, 'status', '--porcelain')
        if not success or status:
            return refuse(f'{child} has local changes: {status}')
        success, unpublished = git_tools.run_git(child, 'rev-list', 'HEAD', '--not', '--remotes')
        if not success or unpublished:
            return refuse(f'{child} has unpublished commits: {unpublished}')
    success, output = git_tools.run_git(repo, 'fetch', '--quiet', 'origin')
    if not success:
        return refuse(f'cannot fetch {repo}: {output}')
    upstream = _sync_upstream(repo)
    success, counts = git_tools.run_git(repo, 'rev-list', '--left-right', '--count', f'HEAD...{upstream}')
    if not success:
        return refuse(f'cannot compare {repo} with {upstream}: {counts}')
    ahead, behind = (int(count) for count in counts.split())
    if ahead:
        return refuse(f'{repo} has {ahead} commit(s) not on {upstream}')
    heads = {path: git_tools.run_git(path, 'rev-parse', '--short', 'HEAD')[1] for path in (repo, *children)}
    if behind:
        success, output = git_tools.run_git(repo, 'merge', '--ff-only', '--quiet', upstream)
        if not success:
            return refuse(f'cannot fast-forward {repo}: {output}')
    success, output = git_tools.run_git(repo, 'submodule', 'update', '--init', '--recursive')
    if not success:
        return refuse(f'cannot check out the pinned submodules: {output}')
    moved = [f'{path.name} {old}..{new}' for path, old in heads.items()
             if (new := git_tools.run_git(path, 'rev-parse', '--short', 'HEAD')[1]) != old]
    terminal.emit_ok(f"Tooling {'updated: ' + ', '.join(moved) if moved else 'up to date'} ({repo.name} at "
                     f"{git_tools.run_git(repo, 'rev-parse', '--short', 'HEAD')[1]})")
    return 0


def cmd_repo_sync(args):
    """Update the sync repository, its submodules, and tracked repositories."""
    if getattr(args, 'tooling', False):
        return _sync_tooling()
    assume_yes = getattr(args, 'force', False)
    config = dev_config.load_config()
    bootstrap_path = _bootstrap_repo_path(config)
    if bootstrap_path is False:
        return 1
    continuation = os.environ.pop('_DEV_BOOTSTRAP_UPDATED', None)
    if bootstrap_path:
        success, head = git_tools.run_git(bootstrap_path, 'rev-parse', 'HEAD')
        already_updated = success and continuation == json.dumps([str(bootstrap_path.resolve()), head])
        if not already_updated and _self_update(bootstrap_path) is False:
            return 1
    config = dev_config.load_config()
    base_path = Path(dev_config.get_base_path(config))
    bootstrap_path = _bootstrap_repo_path(config)
    if bootstrap_path is False:
        return 1

    pulled_log = os.environ.pop('_DEV_PULLED_RCFILES', None)
    if bootstrap_path:
        print(f"{terminal.Colors.BLUE}Syncing bootstrap repository: {bootstrap_path}{terminal.Colors.NC}")
        if pulled_log:
            terminal.emit_ok("Bootstrap repository updated from remote:")
            for line in pulled_log.strip().splitlines():
                print(f"     {terminal.Colors.YELLOW}{line}{terminal.Colors.NC}")
        if sync_rcfiles_push(pulled=bool(pulled_log)) is False:
            return 1
        print()

    print(f"{terminal.Colors.BLUE}Syncing repositories to: {base_path}{terminal.Colors.NC}")

    if not config['repos']:
        print(f"{terminal.Colors.YELLOW}[WARN]{terminal.Colors.NC} No repositories to sync.")
        return 0

    base_path.mkdir(parents=True, exist_ok=True)

    synced = skipped = failed = 0
    config_changed = False

    for repo in sorted(config['repos'], key=lambda r: r['path']):
        name = repo['path']
        url = repo.get('remoteUrl', '')
        link_to = repo.get('pathLinksTo')
        slow_sync = bool(repo.get('slowSync'))
        sync_command = repo.get('syncCommand')
        default_branch = repo.get('defaultBranch')
        # Handle nested paths like team/src
        link_path = base_path / name.replace('/', os.sep)

        if link_to:
            repo_path = Path(expand_config_path(link_to))
        else:
            repo_path = link_path

        # Check if this repo is skipped on this machine
        devconfig = os.getenv('DEVCONFIG', '')
        skip_list = repo.get('skipOn', [])
        if devconfig and devconfig in skip_list:
            print(f"{terminal.Colors.GREEN}[SKIP]{terminal.Colors.NC} {name}")
            skipped += 1
            continue

        if bootstrap_path and repo_path.resolve() == bootstrap_path.resolve():
            if link_to is not None:
                _ensure_link(link_path, repo_path)
            terminal.emit_ok(f"{name} (updated during bootstrap)")
            synced += 1
            continue

        if _report_background_sync_status(name):
            skipped += 1
            continue

        if repo_path.exists() and not (repo_path / '.git').exists():
            if not repo_path.is_dir() or any(repo_path.iterdir()):
                terminal.emit_error(f"Cannot clone {name}: {repo_path} is not an empty directory or a Git checkout")
                failed += 1
                continue

        if (repo_path / '.git').exists():
            if link_to is not None:
                _ensure_link(link_path, repo_path)
            actual_url = git_tools.get_remote_url(repo_path)
            fixed_remote = False
            if (url and actual_url and ado_client.parse_ado_remote(url)
                    and _normalize_url_for_comparison(actual_url) != _normalize_url_for_comparison(url)):
                subprocess.run(
                    ['git', '-C', str(repo_path), 'remote', 'set-url', 'origin', url],
                    capture_output=True, text=True
                )
                fixed_remote = True
            suffix = f" {terminal.Colors.YELLOW}(fixed remote URL){terminal.Colors.NC}" if fixed_remote else ''

            # Slow-sync repos (huge multi-repo checkouts) are never fetched
            # inline; their background sync / stale-branch prompt handles updates.
            if slow_sync:
                print(f"{terminal.Colors.GREEN}[OK]{terminal.Colors.NC} {name}{suffix}")
                check_stale_branch(repo_path, name, slow_sync=slow_sync, sync_command=sync_command,
                                   default_branch=default_branch, assume_yes=assume_yes)
                skipped += 1
                continue

            status, default = _sync_repo_latest(repo_path, default_branch)
            if status == 'updated':
                print(f"{terminal.Colors.GREEN}[OK]{terminal.Colors.NC} {name} "
                      f"{terminal.Colors.YELLOW}(synced to origin/{default}){terminal.Colors.NC}{suffix}")
                synced += 1
            elif status == 'current':
                print(f"{terminal.Colors.GREEN}[OK]{terminal.Colors.NC} {name}{suffix}")
                synced += 1
            elif status == 'reset':
                print(f"{terminal.Colors.GREEN}[OK]{terminal.Colors.NC} {name} "
                      f"{terminal.Colors.YELLOW}(stale local changes stashed; reset to origin/{default})"
                      f"{terminal.Colors.NC}{suffix}")
                synced += 1
            elif status == 'dirty':
                print(f"{terminal.Colors.YELLOW}[WARN]{terminal.Colors.NC} {name} "
                      f"{terminal.Colors.YELLOW}(uncommitted changes newer than {STALE_DAYS}d; "
                      f"default not reset){terminal.Colors.NC}{suffix}")
                skipped += 1
            elif status in ('dirty-unknown', 'stash-failed', 'stash-incomplete'):
                reason = {
                    'dirty-unknown': 'uncommitted change age unknown',
                    'stash-failed': 'could not stash local changes',
                    'stash-incomplete': 'local changes remain after stashing; stash preserved',
                }[status]
                print(f"{terminal.Colors.YELLOW}[WARN]{terminal.Colors.NC} {name} "
                      f"{terminal.Colors.YELLOW}({reason}; default not reset){terminal.Colors.NC}{suffix}")
                skipped += 1
            elif status == 'diverged':
                print(f"{terminal.Colors.YELLOW}[WARN]{terminal.Colors.NC} {name} "
                      f"{terminal.Colors.YELLOW}(local {default} diverged from origin; not updated)"
                      f"{terminal.Colors.NC}{suffix}")
                skipped += 1
            else:  # failed
                print(f"{terminal.Colors.RED}[X]{terminal.Colors.NC} {name} "
                      f"{terminal.Colors.YELLOW}(fetch/update failed){terminal.Colors.NC}{suffix}")
                failed += 1

            check_stale_branch(repo_path, name, slow_sync=slow_sync, sync_command=sync_command,
                               default_branch=default_branch, assume_yes=assume_yes)
            continue

        if not url:
            terminal.emit_error(f"Cannot clone {name} (no remote URL)")
            failed += 1
            continue

        # Prompt user before cloning a new repo
        if not terminal.confirm(f"{terminal.Colors.YELLOW}[NEW]{terminal.Colors.NC} {name} is not set up. Clone it? "
                                "[y/N] ",
                                default_yes=False, assume_yes=assume_yes):
            if devconfig:
                repo.setdefault('skipOn', []).append(devconfig)
                config_changed = True
            print(f"{terminal.Colors.GREEN}[SKIP]{terminal.Colors.NC} {name}")
            skipped += 1
            continue

        repo_path.parent.mkdir(parents=True, exist_ok=True)

        print(f"{terminal.Colors.BLUE}[DOWN] Cloning {name}...{terminal.Colors.NC}")
        clone_argv = ['git', 'clone']
        if default_branch:
            clone_argv += ['--branch', default_branch]
        clone_argv += [url, str(repo_path)]
        result = subprocess.run(clone_argv)
        if result.returncode == 0:
            _ensure_link(link_path, repo_path)
            print(f"{terminal.Colors.GREEN}[OK] Cloned {name}{terminal.Colors.NC}")
            synced += 1
        else:
            print(f"{terminal.Colors.RED}[X]{terminal.Colors.NC} Failed to clone {name}")
            failed += 1

    if config_changed:
        dev_config.save_config(config)

    try:
        cli.update_plugins(config)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        terminal.emit_error(f"AI profile plugin update failed: {error}")
        failed += 1

    print()
    synced_str = f"{terminal.Colors.GREEN}{synced}{terminal.Colors.NC}" if synced > 0 else str(synced)
    skipped_str = f"{terminal.Colors.CYAN}{skipped}{terminal.Colors.NC}" if skipped > 0 else str(skipped)
    failed_str = f"{terminal.Colors.RED}{failed}{terminal.Colors.NC}" if failed > 0 else str(failed)
    print(f"Synced: {synced_str} | Skipped: {skipped_str} | Failed: {failed_str}")

    return 1 if failed else 0


def cmd_repo_status(args):
    """Show which repos exist on this machine."""
    config = dev_config.load_config()
    base_path = Path(dev_config.get_base_path())

    print(f"{terminal.Colors.BLUE}Repository Status (base: {base_path}){terminal.Colors.NC}")

    present = missing = 0
    for repo in sorted(config['repos'], key=lambda r: r['path']):
        # Handle nested paths like team/src
        target_path = base_path / repo['path'].replace('/', os.sep)
        if target_path.exists():
            print(f"{terminal.Colors.GREEN}[OK]{terminal.Colors.NC} {repo['path']}")
            present += 1
        else:
            print(f"{terminal.Colors.RED}[X]{terminal.Colors.NC} {repo['path']} "
                  f"{terminal.Colors.YELLOW}(missing){terminal.Colors.NC}")
            missing += 1

    print(f"Present: {terminal.Colors.GREEN}{present}{terminal.Colors.NC} | Missing: "
          f"{terminal.Colors.RED}{missing}{terminal.Colors.NC}")

    return 0


def cmd_repo_root(args):
    """Print the workspace root for the current machine."""
    config = dev_config.load_config()
    base_path = dev_config.get_base_path(config)
    print(base_path)
    return 0


def _fetch_ado_prs_for_branches(ado_info, branch_names, creator_prefix=None):
    """Fetch ADO PRs for a list of branch names. Returns {branch_name: [pr_dict, ...]} for branches with PRs and
    {branch_name: None} for branches whose lookup failed, or None without a token.

    If creator_prefix is given, only PRs whose creator uniqueName starts with it are included.
    """

    org, project, repo = ado_info
    if not ado_client.get_ado_token():
        return None

    result = {}
    for branch_name in branch_names:
        ref = f'refs/heads/{branch_name}'
        url = (f'{ado_client.project_url(org, project)}/_apis/git/repositories/{ado_client.quoted(repo)}'
               f'/pullrequests?searchCriteria.sourceRefName={ref}'
               f'&searchCriteria.status=all&api-version={ado_client.ADO_API_VERSION}')
        data = ado_client.ado_get_json(url, timeout=10)
        if not isinstance(data, dict):
            result[branch_name] = None
            continue
        prs = data.get('value', [])
        if creator_prefix:
            prs = [pr for pr in prs
                   if pr.get('createdBy', {}).get('uniqueName', '')
                   .lower().startswith(creator_prefix.lower())]
        if prs:
            result[branch_name] = [
                {'id': pr['pullRequestId'], 'title': pr.get('title', ''),
                 'status': pr.get('status', '')}
                for pr in prs
            ]
    return result


def _delete_ado_branch(ado_info, branch_name, repo_path):
    """Delete a remote branch via the ADO refs API. Returns (ok, error_msg)."""

    org, project, repo = ado_info
    if not ado_client.get_ado_token():
        return False, 'no ADO token'

    result = subprocess.run(
        ['git', '-C', str(repo_path), 'rev-parse', f'origin/{branch_name}'],
        capture_output=True, text=True
    )
    if result.returncode != 0:
        return False, 'could not resolve branch ref'
    old_object_id = result.stdout.strip()

    url = (f'{ado_client.project_url(org, project)}/_apis/git/repositories/{ado_client.quoted(repo)}'
           f'/refs?api-version={ado_client.ADO_API_VERSION}')
    body = [{
        'name': f'refs/heads/{branch_name}',
        'oldObjectId': old_object_id,
        'newObjectId': '0000000000000000000000000000000000000000'
    }]
    try:
        data = ado_client.ado_request('POST', url, body, timeout=10)
    except ado_client.AdoError as error:
        return False, f'HTTP {error.code}' if error.code else str(error)
    except OSError as error:
        return False, str(getattr(error, 'reason', error))
    results = data.get('value', []) if isinstance(data, dict) else []
    if results and results[0].get('success', False):
        return True, ''
    status = results[0].get('updateStatus', 'unknown') if results else 'empty response'
    return False, status


def _abandon_ado_pr(ado_info, pr_id):
    """Abandon an active ADO pull request. Returns True on success."""

    org, project, repo = ado_info
    url = (f'{ado_client.project_url(org, project)}/_apis/git/repositories/{ado_client.quoted(repo)}'
           f'/pullrequests/{pr_id}?api-version={ado_client.ADO_API_VERSION}')
    try:
        ado_client.ado_request('PATCH', url, {'status': 'abandoned'}, timeout=10)
        return True
    except (OSError, ValueError):
        return False


SKIP_BRANCH_PREFIXES = ('official/', 'int/', 'main', 'master', 'develop')


def _should_skip_branch(name):
    """Return True for branches that should never be listed for cleanup."""
    for prefix in SKIP_BRANCH_PREFIXES:
        if name == prefix or name.startswith(prefix):
            return True
    return False


def _scan_old_branches_ado(ado_info, creator, cutoff):
    """Scan an ADO repo for old branches owned by creator. Returns list of (branch_ref, commit_date, age_days)."""

    org, project, repo = ado_info

    # stats/branches returns commit dates inline — single API call
    url = (f'{ado_client.project_url(org, project)}/_apis/git/repositories/{ado_client.quoted(repo)}'
           f'/stats/branches?api-version={ado_client.ADO_API_VERSION}')
    data = ado_client.ado_get_json(url, timeout=30)
    if data is None:
        return []

    # Also get refs to check creator (stats API doesn't include pusher)
    refs_url = (f'{ado_client.project_url(org, project)}/_apis/git/repositories/{ado_client.quoted(repo)}'
                f'/refs?filter=heads/&api-version={ado_client.ADO_API_VERSION}')
    refs_data = ado_client.ado_get_json(refs_url, timeout=30)
    if refs_data is None:
        return []
    creator_branches = set()
    for ref in refs_data.get('value', []):
        ref_creator = ref.get('creator', {}).get('uniqueName', '')
        if creator in ref_creator:
            creator_branches.add(ref['name'].replace('refs/heads/', ''))

    old_branches = []
    for branch_stat in data.get('value', []):
        name = branch_stat.get('name', '')
        if name not in creator_branches:
            continue
        if branch_stat.get('isBaseVersion', False):
            continue
        if _should_skip_branch(name):
            continue
        commit = branch_stat.get('commit', {})
        date_str = commit.get('committer', {}).get('date', '')
        if not date_str:
            continue
        try:
            commit_date = datetime.fromisoformat(date_str.replace('Z', '+00:00'))
            if commit_date < cutoff:
                age_days = (datetime.now(timezone.utc) - commit_date).days
                old_branches.append((f'origin/{name}', commit_date, age_days))
        except ValueError:
            continue
    return old_branches


def _scan_old_branches_git(repo_path, prefix, author_email, cutoff):
    """Scan a git repo for old branches by prefix + author. Returns list of (branch, commit_date, age_days)."""
    # Get the default branch to exclude it
    head_result = subprocess.run(
        ['git', '-C', str(repo_path), 'symbolic-ref', 'refs/remotes/origin/HEAD'],
        capture_output=True, text=True
    )
    default_ref = head_result.stdout.strip() if head_result.returncode == 0 else ''

    result = subprocess.run(
        ['git', '-C', str(repo_path), 'branch', '-r', '--list', f'*{prefix}*'],
        capture_output=True, text=True
    )
    if result.returncode != 0:
        return []

    branches = []
    for b in result.stdout.strip().split('\n'):
        b = b.strip()
        if not b or 'HEAD' in b:
            continue
        branch_name = b.replace('remotes/origin/', '').replace('origin/', '')
        if _should_skip_branch(branch_name):
            continue
        if default_ref and b.replace('remotes/', 'refs/remotes/') == default_ref:
            continue
        branches.append(b)
    old_branches = []
    for branch in branches:
        result = subprocess.run(
            ['git', '-C', str(repo_path), 'log', '-1', '--format=%cI%n%ae', branch],
            capture_output=True, text=True
        )
        if result.returncode != 0:
            continue
        lines = result.stdout.strip().split('\n')
        if len(lines) < 2:
            continue
        date_str, email = lines[0], lines[1]
        if author_email and author_email not in email:
            continue
        try:
            commit_date = datetime.fromisoformat(date_str.replace('Z', '+00:00'))
            if commit_date < cutoff:
                age_days = (datetime.now(timezone.utc) - commit_date).days
                old_branches.append((branch, commit_date, age_days))
        except ValueError:
            continue
    return old_branches


def _print_old_branches(repo_path, old_branches, creator_prefix=None):
    """Print old branches with linked PR info for a single repo."""
    remote_url = git_tools.get_remote_url(repo_path)
    ado_info = ado_client.parse_ado_remote(remote_url) if remote_url else None
    pr_map = {}
    org, project = None, None
    if ado_info:
        branch_names = [b.replace('remotes/origin/', '').replace('origin/', '')
                        for b, _, _ in old_branches]
        fetched = _fetch_ado_prs_for_branches(ado_info, branch_names, creator_prefix)
        if fetched:
            pr_map = fetched
        org, project = ado_info[0], ado_info[1]

    for branch, commit_date, age_days in old_branches:
        display_name = branch.replace('remotes/origin/', 'origin/')
        branch_name = branch.replace('remotes/origin/', '').replace('origin/', '')
        print(f"  {display_name}")
        print(f"    Last commit: {commit_date.strftime('%Y-%m-%d')} ({age_days} days ago)")
        if branch_name in pr_map and pr_map[branch_name] is None:
            print(f"    {terminal.Colors.YELLOW}PR lookup failed{terminal.Colors.NC}")
        elif branch_name in pr_map:
            for pr in pr_map[branch_name]:
                status_color = terminal.Colors.GREEN if pr['status'] == 'completed' else (
                    terminal.Colors.YELLOW if pr['status'] == 'active' else (
                    terminal.Colors.GREY if pr['status'] == 'abandoned' else terminal.Colors.NC))
                pr_url = (f'{ado_client.project_url(org, project)}/_git/{ado_client.quoted(ado_info[2])}'
                          f'/pullrequest/{pr["id"]}')
                print(f"    PR !{pr['id']} [{status_color}{pr['status']}{terminal.Colors.NC}] {pr['title']}")
                print(f"       {pr_url}")


def cmd_repo_old(args):
    """List or delete old branches you pushed."""

    try:
        identity = dev_config.load_config().get('identity', {})
    except (OSError, json.JSONDecodeError):
        identity = {}

    git_email = _git_config_value('user.email')
    default_alias = (identity.get('username') or os.getenv('USERNAME')
                     or os.getenv('USER') or getpass.getuser())
    prefix = args.prefix or identity.get('branchPrefix') or f'user/{default_alias}/'
    creator_email = identity.get('creatorEmail') or git_email
    if not creator_email:
        terminal.emit_error("No creator email configured. Set identity.creatorEmail in "
                            f"{dev_config.OVERRIDE_CONFIG_FILE}, "
                            "or run: git config --global user.email you@example.com")
        return 1
    creator_alias = prefix.strip('/').split('/')[-1] if '/' in prefix else None
    days = args.days or 30
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)

    repo_path = args.path
    if repo_path:
        repo_path = Path(repo_path).resolve()
    else:
        repo_path = Path(os.getcwd()).resolve()

    # If the path is a git repo, scan just that repo
    if (repo_path / '.git').exists():
        repo_paths = [repo_path]
    else:
        # Scan all tracked repos
        try:
            config = dev_config.load_config()
            base = dev_config.get_base_path(config)
            repo_paths = []
            for repo in config.get('repos', []):
                rp = Path(base) / repo['path']
                if (rp / '.git').exists():
                    repo_paths.append(rp)
        except Exception:
            print(f"{terminal.Colors.RED}Error: {repo_path} is not a git repository and could not load tracked repos"
                  f"{terminal.Colors.NC}")
            return 1
        if not repo_paths:
            print(f"{terminal.Colors.RED}Error: No tracked git repositories found{terminal.Colors.NC}")
            return 1

    print(f"{terminal.Colors.BLUE}Scanning for branches older than {days} days (owned by "
          f"{creator_email})...{terminal.Colors.NC}")
    print(f"Cutoff date: {cutoff.strftime('%Y-%m-%d')}")

    all_old = []  # (repo_path, branch, commit_date, age_days)
    scanned_remotes = set()
    for rp in repo_paths:
        remote_url = git_tools.get_remote_url(rp)
        ado_info = ado_client.parse_ado_remote(remote_url) if remote_url else None
        remote_key = ado_info[2] if ado_info else (remote_url or str(rp))
        if remote_key in scanned_remotes:
            continue
        scanned_remotes.add(remote_key)
        if ado_info:
            old = _scan_old_branches_ado(ado_info, creator_email, cutoff)
        else:
            old = _scan_old_branches_git(rp, prefix, creator_email, cutoff)
        if old:
            old.sort(key=lambda x: x[1])
            print(f"\n{terminal.Colors.CYAN}{rp.name}{terminal.Colors.NC} ({len(old)} branches)")
            _print_old_branches(rp, old, creator_alias)
            for entry in old:
                all_old.append((rp, *entry))

    if not all_old:
        print(f"\n{terminal.Colors.GREEN}No branches older than {days} days found{terminal.Colors.NC}")
        return 0

    total = len(all_old)
    print(f"\n{terminal.Colors.YELLOW}Found {total} old branch(es) total{terminal.Colors.NC}")

    if not args.delete:
        print(f"\n{terminal.Colors.CYAN}To delete these branches, run:{terminal.Colors.NC}")
        print("  dev repo old --delete")
        return 0

    # Delete mode — build per-repo ADO info and PR map
    ado_info_map = {}
    pr_map = {}
    for rp, branch, _commit_date, _age_days in all_old:
        if rp not in ado_info_map:
            remote_url = git_tools.get_remote_url(rp)
            ado_info_map[rp] = ado_client.parse_ado_remote(remote_url) if remote_url else None
        ado_info = ado_info_map[rp]
        if ado_info:
            branch_name = branch.replace('remotes/origin/', '').replace('origin/', '')
            fetched = _fetch_ado_prs_for_branches(ado_info, [branch_name], creator_alias)
            if fetched is None or (branch_name in fetched and fetched[branch_name] is None):
                terminal.emit_error(f"Could not look up PRs for origin/{branch_name} ({rp.name}); nothing was deleted. "
                                    "Retry when ADO is reachable.")
                return 1
            if branch_name in fetched:
                pr_map[(rp, branch)] = fetched[branch_name]

    active_pr_count = sum(
        1 for prs in pr_map.values() for pr in prs if pr['status'] == 'active')

    print(f"\n{terminal.Colors.RED}WARNING: This will delete {total} remote branch(es)"
          f" and abandon {active_pr_count} active PR(s)!{terminal.Colors.NC}")
    response = input("Type 'yes' to confirm: ")
    if response.lower() != 'yes':
        print("Aborted.")
        return 0

    deleted = 0
    failed = 0
    abandoned = 0
    for rp, branch, _commit_date, _age_days in all_old:
        remote_branch = branch.replace('remotes/origin/', '').replace('origin/', '')
        print(f"Deleting origin/{remote_branch} ({rp.name})...", end=' ')

        ado_info = ado_info_map.get(rp)
        if ado_info:
            ok, err = _delete_ado_branch(ado_info, remote_branch, rp)
        else:
            result = subprocess.run(
                ['git', '-C', str(rp), 'push', 'origin', '--delete', remote_branch],
                capture_output=True, text=True
            )
            ok = result.returncode == 0
            err = result.stderr.strip() if not ok else ''

        if not ok:
            print(f"{terminal.Colors.RED}FAILED{terminal.Colors.NC}")
            if err:
                print(f"    {err}")
            failed += 1
            continue

        print(f"{terminal.Colors.GREEN}OK{terminal.Colors.NC}")
        deleted += 1
        if (rp, branch) not in pr_map:
            continue
        prs = pr_map[(rp, branch)]
        active_prs = [pr for pr in prs if pr['status'] == 'active']
        for pr in active_prs:
            print(f"  Abandoning PR !{pr['id']}...", end=' ')
            if _abandon_ado_pr(ado_info, pr['id']):
                print(f"{terminal.Colors.GREEN}OK{terminal.Colors.NC}")
                abandoned += 1
            else:
                print(f"{terminal.Colors.RED}FAILED{terminal.Colors.NC}")

    print(f"Deleted: {terminal.Colors.GREEN}{deleted}{terminal.Colors.NC} | "
          f"Abandoned PRs: {terminal.Colors.GREEN}{abandoned}{terminal.Colors.NC} | "
          f"Failed: {terminal.Colors.RED}{failed}{terminal.Colors.NC}")

    return 0 if failed == 0 else 1


def _publish_git(root, *command):
    return subprocess.run(['git', '-C', str(root), *command], stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, encoding='utf-8', errors='replace', check=False)


def _check_pinned_config(root, _base):
    """Load dev_config.json with the dev_cli that HEAD pins, since the two go live together."""
    import tempfile  # pylint: disable=import-outside-toplevel
    pin = _publish_git(root, 'rev-parse', 'HEAD:dev_cli').stdout.strip()
    _publish_git(dev_config.SCRIPT_DIR, 'fetch', '-q', 'origin')
    # Worktrees share objects, so a readable pin may still be unpushed; other machines need it on origin/main.
    if _publish_git(dev_config.SCRIPT_DIR, 'merge-base', '--is-ancestor', pin, 'origin/main').returncode:
        terminal.emit_error(f"dev_cli {pin[:12]} is not on its origin/main; push dev_cli first")
        return 1
    archive = subprocess.run(['git', '-C', str(dev_config.SCRIPT_DIR), 'archive', pin], capture_output=True,
                             check=False)
    if archive.returncode:
        terminal.emit_error(f"Cannot read the pinned dev_cli {pin[:12]}: "
                            f"{archive.stderr.decode(errors='replace').strip()}")
        return 1
    with tempfile.TemporaryDirectory() as pinned:
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as files:
            files.extractall(pinned, filter='data')
        # A pin from before the dev_cli package keeps its loader at the root.
        packaged = (Path(pinned) / 'dev_cli' / 'core' / 'config.py').is_file()
        loader = 'dev_cli.core.config' if packaged else 'configuration'
        ai_module = 'dev_cli.ai.cli' if (Path(pinned) / 'dev_cli' / 'ai' / 'cli.py').is_file() else 'ai'
        result = subprocess.run(
            [sys.executable, '-c', 'import importlib, sys; from pathlib import Path; '
             'importlib.import_module(sys.argv[3]).provider_name(importlib.import_module(sys.argv[2]).load_config('
             'Path("dev_config.json"), Path(sys.argv[1])))', str(root / 'dev_config.json'), loader, ai_module],
            cwd=pinned, capture_output=True, text=True, check=False)
    if result.returncode:
        terminal.emit_error(f"dev_config.json fails with the dev_cli it pins ({pin[:12]}): "
                            f"{(result.stderr.strip().splitlines() or ['no output'])[-1]}")
    return result.returncode


MARKDOWN_CONFIGS = ('.markdownlint.json', '.markdownlint.jsonc', '.markdownlint.yaml', '.markdownlint.yml')


def _lint_findings(command, config, folder, names):
    """markdownlint's finding lines for `names` (paths relative to `folder`), by name; None when it can't run."""
    if not names:
        return {}
    result = subprocess.run([*command, *config, *names], cwd=str(folder), capture_output=True, text=True,
                            encoding='utf-8', errors='replace', check=False)
    if result.returncode not in (0, 1):
        return None
    found = {name: [] for name in names}
    for line in (result.stdout + result.stderr).splitlines():
        match = re.match(r'(.+?):\d+(?::\d+)? ', line)
        if match and match[1] in found:
            found[match[1]].append(line)
    return found


def _check_markdown(root, base):
    """Markdown the commits change has no more lint findings than at origin"""
    import tempfile  # pylint: disable=import-outside-toplevel
    fields = _publish_git(root, 'diff', '-z', '--name-status', '-M', '--diff-filter=d', f'{base}..HEAD', '--',
                          '*.md').stdout.split('\0')
    origins, index = {}, 0  # each changed file's path at origin, its old one when it was renamed
    while index < len(fields) - 1 and fields[index]:
        renamed = fields[index][0] in 'RC'
        origins[fields[index + 1 + renamed]] = fields[index + 1]
        index += 2 + renamed
    if not origins:
        return 0
    command = terminal.markdownlint_command()
    configured = (dev_config.load_config().get('markdown') or {}).get('lintConfig')
    config = Path(expand_config_path(configured)) if configured else next(
        (root / name for name in MARKDOWN_CONFIGS if (root / name).is_file()), None)
    if command is None:
        terminal.emit_error("Markdown lint can't run: no installed markdownlint and none cached for npm offline use "
                            "(`dev init` online caches it)")
        return 2
    if config and not config.is_file():
        terminal.emit_error(f"Markdown lint can't run: its config {config} does not exist")
        return 2
    names = list(origins)
    with tempfile.TemporaryDirectory() as folder:
        for name, origin in origins.items():
            shown = subprocess.run(['git', '-C', str(root), 'show', f'{base}:{origin}'], capture_output=True,
                                   check=False)
            if shown.returncode == 0:
                copy = Path(folder) / name
                copy.parent.mkdir(parents=True, exist_ok=True)
                copy.write_bytes(shown.stdout)
        flags = ['--config', str(config)] if config else []
        now = _lint_findings(command, flags, root, names)
        was = _lint_findings(command, flags, folder, [name for name in names if (Path(folder) / name).is_file()])
    if now is None or was is None:
        terminal.emit_error("Markdown lint can't run: markdownlint failed, so nothing was linted")
        return 2
    worse = [name for name in names if len(now[name]) > len(was.get(name, []))]
    if not worse:
        return 0
    for name in worse:
        print('\n'.join(now[name]), file=sys.stderr)
    terminal.emit_error('New Markdown lint findings: ' + '; '.join(
        f'{name} has {len(now[name])}, {len(was.get(name, []))} at origin' for name in worse))
    return 1


def _check_private(root, base):
    """The private configuration's own checks.py passes"""
    return subprocess.run([sys.executable, 'checks.py', base], cwd=str(root), check=False).returncode


def _publish_identity(root):
    """The `Name <email>` that `publishIdentities` in dev_config.json sets for this repository, by the end of its
    origin URL (`owner/name`); None when it sets none."""
    origin = _publish_git(root, 'remote', 'get-url', 'origin').stdout.strip().replace('\\', '/')
    origin = re.sub(r'(\.git)?/*$', '', origin).casefold()
    identities = dev_config.load_config().get('publishIdentities') or {}
    return next((identity for repository, identity in identities.items()
                 if origin.endswith(('/' + repository.casefold(), ':' + repository.casefold()))), None)


def _check_identity(root, base):
    """Every commit is authored and committed by the repository's publish identity"""
    identity = _publish_identity(root)
    match = isinstance(identity, str) and re.fullmatch(r'([^<>]+) <([^<>]+)>', identity)
    if not match:
        terminal.emit_error(f"publishIdentities sets {identity!r} for this repository, not 'Name <email>'")
        return 2
    if not base:
        terminal.emit_error("Can't check the commits' identity: no base revision")
        return 2
    log = _publish_git(root, 'log', '--format=%h%x00%an <%ae>%x00%cn <%ce>', f'{base}..HEAD')
    if log.returncode:
        terminal.emit_error(f"Can't check the commits' identity: git log failed: {log.stderr.strip()}")
        return 2
    wrong = [fields for fields in (line.split('\0') for line in log.stdout.splitlines())
             if fields[1:] != [identity] * 2]
    for sha, author, committer in wrong:
        print(f'{sha} author {author}, committer {committer}', file=sys.stderr)
    if wrong:
        name, email = match.groups()
        terminal.emit_error(f'Commits here must be authored and committed as {identity}. Set it in this repository '
                            f'with `git config user.name "{name}"` and `git config user.email {email}`, then '
                            f're-author them with `git rebase --exec "git commit --amend --no-edit --reset-author" '
                            f'{base[:12]}`')
    return 1 if wrong else 0


def _publish_checks(root, checks):
    """What must pass before a push.

    A repository with a `publishIdentities` entry first has every commit carry that identity. Markdown the commits
    change never gains lint findings. A private configuration checkout (dev_config.json beside a dev_cli submodule)
    always loads its configuration with the pinned dev_cli, then runs its own checks.py, when it has one, with the
    base revision. Then come --check commands, else a dev_cli checkout's own `dev test`.
    """
    required = [_check_identity, _check_markdown] if _publish_identity(root) else [_check_markdown]
    if (root / 'dev_config.json').is_file() and \
            _publish_git(root, 'ls-tree', 'HEAD', 'dev_cli').stdout.startswith('160000 '):
        required.append(_check_pinned_config)
        if (root / 'checks.py').is_file():
            required.append(_check_private)
    if checks:
        return required + checks
    if (root / 'dev.py').is_file() and any((root / runner).is_file()
                                          for runner in ('dev_cli/dev/test.py', 'parallel_tests.py')):
        wsl = ['--wsl'] if terminal.get_os_type() == 'windows' else []
        return required + [[sys.executable, 'dev.py', 'test'] + wsl]
    return required


def _rebase_onto(root, target):
    fetch = _publish_git(root, 'fetch', 'origin', target)
    if fetch.returncode:
        terminal.emit_error(f"Not published: git fetch origin {target} failed: {fetch.stderr.strip()}")
        return False
    rebase = _publish_git(root, 'rebase', f'origin/{target}')
    if rebase.returncode:
        _publish_git(root, 'rebase', '--abort')
        terminal.emit_error(f"Not published: rebasing onto origin/{target} conflicted, so it was aborted:\n"
                            f"{(rebase.stdout + rebase.stderr).strip()}")
        return False
    return True


def _run_publish_checks(root, checks, base):
    for check in checks:
        if callable(check):
            label = check.__doc__.splitlines()[0]
            print(f"{terminal.Colors.BLUE}Check: {label}{terminal.Colors.NC}", flush=True)
            status = check(root, base)
        else:
            label = check if isinstance(check, str) else subprocess.list2cmdline(check)
            print(f"{terminal.Colors.BLUE}Check: {label}{terminal.Colors.NC}", flush=True)
            status = subprocess.run(check, cwd=str(root), shell=isinstance(check, str), check=False).returncode
        if status:
            terminal.emit_error(f"Not published: check exited {status}: {label}")
            return False
    return True


def cmd_repo_publish(args):
    """Rebase the current commits onto origin/<target>, run the checks, then push; retry once if the push races."""
    found = _publish_git(Path(args.path or '.'), 'rev-parse', '--show-toplevel')
    if found.returncode:
        terminal.emit_error(f"Not a Git repository: {args.path or os.getcwd()}")
        return 1
    root = Path(found.stdout.strip())
    if _publish_git(root, 'status', '--porcelain', '--untracked-files=no',
                    '--ignore-submodules').stdout.strip():
        terminal.emit_error("Not published: commit or stash the tracked changes first")
        return 1
    target = args.target
    checks = _publish_checks(root, args.check)
    if checks == [_check_markdown]:
        print(f"{terminal.Colors.YELLOW}[!]{terminal.Colors.NC} No checks for this repository besides Markdown lint; "
              "pass --check to "
              "add one", flush=True)
    for attempt in (1, 2):
        if not _rebase_onto(root, target):
            return 1
        base = _publish_git(root, 'rev-parse', f'origin/{target}').stdout.strip()
        head = _publish_git(root, 'rev-parse', 'HEAD').stdout.strip()
        if base == head:
            print(f"Nothing to publish: HEAD is origin/{target}")
            return 0
        if not _run_publish_checks(root, checks, base):
            return 1
        push = _publish_git(root, 'push', 'origin', f'HEAD:refs/heads/{target}')
        if push.returncode == 0:
            break
        output = (push.stdout + push.stderr).strip()
        if attempt == 2 or not re.search(r'\[rejected\].*\((fetch first|non-fast-forward)\)', output):
            terminal.emit_error(f"Not published: git push to origin/{target} failed:\n{output}")
            return 1
        print(f"{terminal.Colors.YELLOW}[!]{terminal.Colors.NC} origin/{target} moved during the checks; "
              "rebasing and checking again",
              flush=True)
    remote = _publish_git(root, 'ls-remote', 'origin', f'refs/heads/{target}').stdout.split()
    if not remote or remote[0] != head:
        terminal.emit_error(f"Pushed, but origin/{target} is {remote[0][:12] if remote else 'unreadable'}, not "
                            f"{head[:12]}")
        return 1
    print(f"{terminal.Colors.GREEN}[OK]{terminal.Colors.NC} Published to origin/{target}:")
    print(_publish_git(root, 'log', '--oneline', f'{base}..{head}').stdout.rstrip())
    return 0


def register(subparsers):
    """Add `dev repo` and its commands; returns its parser, for `run`'s help."""
    repo_parser = subparsers.add_parser('repo', help='Manage tracked repositories')
    repo_sub = repo_parser.add_subparsers(dest='repo_command')

    add_p = repo_sub.add_parser('add', help='Add a Git repository to tracking')
    add_p.add_argument('path', help='Path to a Git repository')
    add_p.add_argument('--slow-sync', action='store_true',
                       help='Mark repo for background sync (pull/switch ops run detached)')
    add_p.add_argument('--sync-command', metavar='CMD',
                       help="Command to run after a branch switch, e.g. 'gclient sync -Df' "
                            "(runs with the repo's parent directory as cwd)")
    add_p.add_argument('--default-branch', metavar='BRANCH',
                       help="Branch to sync instead of origin/HEAD (e.g. 'mirror/main')")

    remove_p = repo_sub.add_parser('remove', help='Remove a repository from tracking')
    remove_p.add_argument('name', help='Name of the repository')

    repo_sub.add_parser('list', help='List all tracked repositories')
    sync_p = repo_sub.add_parser(
        'sync', help='Clone and update tracked repositories; can commit and push the bootstrap repository',
        description='Clone missing repositories and bring each tracked repository\'s default branch up to origin. '
                    'With `bootstrap` set, sync first updates that repository and its submodules, and commits and '
                    f'pushes its pending changes. Uncommitted changes older than {STALE_DAYS} days on a default branch '
                    'are stashed (see `git stash list`) before the reset. Use --tooling to update only this tool, '
                    'without committing or pushing.')
    sync_p.add_argument('-f', '--force', action='store_true',
                        help="Answer 'y' to every prompt (switch stale branches, clone missing repos)")
    sync_p.add_argument('--tooling', action='store_true',
                        help='Only fast-forward this tool\'s repository and its pinned submodules; never commits, '
                             'pushes, stashes, switches branches, prompts, or touches other repositories, and refuses '
                             'local changes or divergence')
    repo_sub.add_parser('status', help='Show repo status on this machine')
    repo_sub.add_parser('root', help='Print workspace root for this machine')

    old_p = repo_sub.add_parser('old', help='List/delete old branches')
    old_p.add_argument('--delete', action='store_true', help='Delete the old branches')
    old_p.add_argument('--prefix', default=None,
                       help="Branch prefix to filter (default: identity.branchPrefix in dev_config.json, "
                            "else 'user/<identity.username or system username>/')")
    old_p.add_argument('--days', type=int, default=30, help='Age threshold in days (default: 30)')
    old_p.add_argument('path', nargs='?', help='Path to git repository (default: current directory)')

    publish_p = repo_sub.add_parser('publish', help='Rebase onto origin, run the checks, and push to the target branch')
    publish_p.add_argument('path', nargs='?', help='Repository path (default: current directory)')
    publish_p.add_argument('--target', default='main', help='Branch to publish to (default: main)')
    publish_p.add_argument('--check', action='append', metavar='CMD',
                           help="Command that must exit 0 first, run in the repository root; repeatable "
                                "(default for a dev_cli checkout: its own 'dev test', with --wsl on Windows)")
    return repo_parser


def register_background(subparsers):
    """Add the hidden `__bg_sync__` command that `_spawn_background_sync` runs in a detached child."""
    bg_p = subparsers.add_parser('__bg_sync__', help=argparse.SUPPRESS)
    bg_p.add_argument('payload', help='JSON payload')


def run(args, parser):
    """Run `dev repo <command>`, or the hidden `__bg_sync__` re-entry; `parser` is `register`'s, for its help."""
    if args.command == '__bg_sync__':
        return cmd_bg_sync(args)
    commands = {
        'add': cmd_repo_add,
        'remove': cmd_repo_remove,
        'list': cmd_repo_list,
        'sync': cmd_repo_sync,
        'status': cmd_repo_status,
        'old': cmd_repo_old,
        'publish': cmd_repo_publish,
        'root': cmd_repo_root,
    }
    if args.repo_command in commands:
        return commands[args.repo_command](args)
    parser.print_help()
    return 0

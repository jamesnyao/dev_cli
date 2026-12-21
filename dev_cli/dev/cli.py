"""
Dev CLI - Cross-platform development workflow tool. The checkout's dev.py runs it and registers it as `dev`.
"""

import argparse
import base64
import fnmatch
import getpass
import hashlib
import html
import http.client
import io
import json
import ntpath
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import textwrap
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import date, datetime, timezone
from contextlib import contextmanager, redirect_stdout
from functools import partial
from pathlib import Path

import ai
import team_commands
import team_dispatch
from dev_cli.core import checkouts, runtime, terminal
from dev_cli.core import config as configuration
from dev_cli.core import user as team_user
from dev_cli.core.config import expand_config_path, load_jsonc
from dev_cli.dev import md
from dev_cli.dev import python as python_cmd
from dev_cli.dev import repo as dev_repo

# Ensure stdout/stderr can print unicode (e.g. arrows, checkmarks) on Windows
# consoles where the default codec is cp1252.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, 'reconfigure'):
        try:
            _stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass

__version__ = '2.0.0'


# Colors (ANSI escape codes). The enabled state is resolved once at startup from
# NO_COLOR/FORCE_COLOR, the host console, and whether stdout is a TTY, and can be
# forced off at runtime via `--no-color`.
class Colors:
    RED = YELLOW = GREEN = BLUE = CYAN = PURPLE = GREY = NC = ''
    _PALETTE = {
        'RED': '\033[0;31m',
        'YELLOW': '\033[1;33m',
        'GREEN': '\033[0;32m',
        'BLUE': '\033[0;34m',
        'CYAN': '\033[0;36m',
        'PURPLE': '\033[0;35m',
        'GREY': '\033[0;90m',
        'NC': '\033[0m',
    }

    @classmethod
    def configure(cls, enabled):
        """Enable or disable ANSI color output across every helper."""
        for name, code in cls._PALETTE.items():
            setattr(cls, name, code if enabled else '')


def _color_default_enabled():
    """Decide whether ANSI colors are on by default for this process."""
    if os.environ.get('NO_COLOR') is not None:
        return False
    if os.environ.get('FORCE_COLOR'):
        return True
    # Legacy Windows consoles (cmd.exe / PowerShell 5) lack VT processing unless
    # running under Windows Terminal.
    if sys.platform == 'win32' and 'WT_SESSION' not in os.environ:
        return False
    # Suppress escape codes when stdout is redirected or piped.
    return bool(getattr(sys.stdout, 'isatty', lambda: False)())


Colors.configure(_color_default_enabled())


def _emit(tag, color, msg, stream):
    """Print a `[TAG] message` status line with a colored marker."""
    print(f"{color}[{tag}]{Colors.NC} {msg}", file=stream)


def emit_ok(msg):
    """Report a successful step to stdout ([OK])."""
    _emit('OK', Colors.GREEN, msg, sys.stdout)


def emit_info(msg):
    """Report neutral progress to stdout ([INFO])."""
    _emit('INFO', Colors.BLUE, msg, sys.stdout)


def emit_skip(msg):
    """Report a skipped step to stdout ([SKIP])."""
    _emit('SKIP', Colors.GREY, msg, sys.stdout)


def emit_warn(msg):
    """Report a non-fatal warning to stderr ([WARN])."""
    _emit('WARN', Colors.YELLOW, msg, sys.stderr)


def emit_error(msg):
    """Report a failure to stderr ([X])."""
    _emit('X', Colors.RED, msg, sys.stderr)


def confirm(prompt, default_yes=True, assume_yes=False):
    """Ask a yes/no question and return the answer.

    ``assume_yes`` answers 'y' without prompting (``--force``); the prompt is
    still echoed so the transcript shows what was auto-answered. An empty answer
    takes ``default_yes``; a closed stdin is always a no.
    """
    if assume_yes:
        print(f"{prompt}y")
        return True
    try:
        response = input(prompt).strip().lower()
    except EOFError:
        return False
    if not response:
        return default_yes
    return response == 'y'


SCRIPT_DIR = Path(__file__).resolve().parents[2]  # the checkout: dev_cli/dev/cli.py

# dev.py is a public, work-agnostic tool: SAMPLE_CONFIG_FILE ships inside it
# with placeholder values so the tool is usable (and demonstrates its own
# schema) out of the box. Real, private values live in OVERRIDE_CONFIG_FILE,
# one level up -- e.g. a private parent repo that has dev_cli as a git
# submodule -- and win on top of the sample when both define the same key.
SAMPLE_CONFIG_FILE = SCRIPT_DIR / 'dev_config.json'


def _resolve_override_config_file():
    return configuration.resolve_override_config_file(SCRIPT_DIR)

OVERRIDE_CONFIG_FILE = _resolve_override_config_file()
CONFIG_DIR = OVERRIDE_CONFIG_FILE.parent
DEV_TEMP_DIR = Path.home().resolve() / '.dev_temp'
ADO_PAT_FILE = DEV_TEMP_DIR / 'ado_pat.txt'
ADO_TOKEN_CACHE_FILE = DEV_TEMP_DIR / 'ado_token_cache.json'
ADO_TOKEN_CACHE_SECONDS = 2400  # 40 minute fallback when JWT exp can't be parsed
ADO_TOKEN_EXPIRY_BUFFER = 60  # Treat token as expired this many seconds before its real exp
ADO_API_VERSION = '7.1'
ADO_STACK_API_VERSION = '7.2-preview.1'
ADO_STACK_PR_API_VERSION = '7.2-preview.2'
CLAUDE_CONFIG_FILE = Path.home() / '.claude.json'

def get_os_type():
    system = platform.system().lower()
    if system == 'darwin':
        return 'darwin'
    elif system == 'windows':
        return 'windows'
    return 'linux'

def load_config():
    config = configuration.load_config(SAMPLE_CONFIG_FILE, OVERRIDE_CONFIG_FILE)
    team_user.configure(config)
    return config

def save_config(config):
    """Write real values to OVERRIDE_CONFIG_FILE. SAMPLE_CONFIG_FILE (inside
    dev_cli) is a static, public example and is never written by dev.py."""
    OVERRIDE_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    for repo in config.get('repos', []):
        if 'skipOn' in repo:
            repo['skipOn'] = sorted(repo['skipOn'])
    config['repos'] = sorted(config.get('repos', []), key=lambda r: r.get('path', r.get('name', '')))
    with open(OVERRIDE_CONFIG_FILE, 'w', encoding='utf-8', newline='\n') as f:
        json.dump(config, f, indent=2, sort_keys=True)

class WorkspaceRootError(ValueError):
    """No `workspaceRoots` entry for DEVCONFIG: a setup error that `main` reports in one line, not a traceback."""


def get_base_path(config=None):
    if config is None:
        config = load_config()
    devconfig = os.getenv('DEVCONFIG', '')
    roots = config.get('workspaceRoots', {})
    if devconfig and devconfig in roots:
        return expand_config_path(roots[devconfig])
    raise WorkspaceRootError(
        f'No workspaceRoot found for DEVCONFIG={devconfig!r}. Check {OVERRIDE_CONFIG_FILE} workspaceRoots.')

def trust_claude_workspace(base_path):
    """Mark the workspace root trusted in ~/.claude.json so Claude Code
    doesn't prompt for it (or any repo underneath it) on this machine."""
    if not CLAUDE_CONFIG_FILE.exists():
        return
    key = str(Path(base_path))
    try:
        with open(CLAUDE_CONFIG_FILE, 'r', encoding='utf-8') as f:
            claude_config = json.load(f)
    except (json.JSONDecodeError, OSError):
        return
    project = claude_config.setdefault('projects', {}).setdefault(key, {})
    if project.get('hasTrustDialogAccepted'):
        return
    project['hasTrustDialogAccepted'] = True
    with open(CLAUDE_CONFIG_FILE, 'w', encoding='utf-8') as f:
        json.dump(claude_config, f, indent=2)

def run_git(repo_path, *args):
    try:
        # Keep MSYS helpers from changing console modes through inherited input.
        result = subprocess.run(
            ['git', '-C', str(repo_path)] + list(args),
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30
        )
        output = result.stdout if result.returncode == 0 else result.stderr or result.stdout
        return result.returncode == 0, output.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)


def normalize_github_url(url, host_aliases=None):
    """Convert GitHub URLs to SSH format with correct host alias.

    host_aliases maps a GitHub org/user to a git SSH host alias (e.g. from
    an ssh config Host entry), for multi-account setups. Defaults to none.
    """
    host_aliases = host_aliases or {}
    https_match = re.match(r'https://github\.com/([^/]+)/(.+?)(?:\.git)?$', url)
    if https_match:
        org, repo = https_match.groups()
        host = host_aliases.get(org, 'github.com')
        return f'git@{host}:{org}/{repo}.git'
    ssh_match = re.match(r'git@github\.com:([^/]+)/(.+?)(?:\.git)?$', url)
    if ssh_match:
        org, repo = ssh_match.groups()
        host = host_aliases.get(org, 'github.com')
        return f'git@{host}:{org}/{repo}.git'
    return url

def _strip_url_credentials(url):
    """Strip embedded credentials from a URL for comparison."""
    return re.sub(r'https://[^@]+@', 'https://', url)


def get_remote_url(repo_path, normalize=False, host_aliases=None):
    success, url = run_git(repo_path, 'remote', 'get-url', 'origin')
    if success and normalize:
        return normalize_github_url(url, host_aliases)
    return url if success else ''


# ============ REPO COMMANDS ============


def _is_dir_link(path):
    """True if path is a symlink or (on Windows) a directory junction."""
    if path.is_symlink():
        return True
    if os.name == 'nt':
        try:
            attrs = os.lstat(path).st_file_attributes
            return bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        except (OSError, AttributeError):
            return False
    return False


# =============================================================================
# Init Command
# =============================================================================

BASHRC_SOURCE_LINE = (
    '_dev_cli_root="${DEV_CLI_ROOT:-$HOME/.dev_cli}"\n'
    '[[ -f "$_dev_cli_root/shell/bash.sh" ]] || _dev_cli_root="$HOME/dev_cli"\n'
    '[ -f "$_dev_cli_root/shell/bash.sh" ] && source "$_dev_cli_root/shell/bash.sh"')
ZSHRC_SOURCE_LINE = (
    '_dev_cli_root="${DEV_CLI_ROOT:-$HOME/.dev_cli}"\n'
    '[[ -f "$_dev_cli_root/shell/zsh.sh" ]] || _dev_cli_root="$HOME/dev_cli"\n'
    '[[ -f "$_dev_cli_root/shell/zsh.sh" ]] && source "$_dev_cli_root/shell/zsh.sh"')
PSRC_SOURCE_LINE = (
    '$DevCliRoot = if ($env:DEV_CLI_ROOT) { $env:DEV_CLI_ROOT } else { "$HOME\\.dev_cli" }\n'
    'if (-not (Test-Path -LiteralPath "$DevCliRoot\\shell\\profile.ps1")) { '
    '$DevCliRoot = "$HOME\\dev_cli" }\n'
    '. "$DevCliRoot\\shell\\profile.ps1"\n'
    'Remove-Variable DevCliRoot')
PSRC_CONTENT = '. "$HOME\\.psrc.ps1"\n'
LEGACY_PROFILE_SOURCES = {
    BASHRC_SOURCE_LINE: [
        '_dev_rc_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"\n'
        '[ -f "$_dev_rc_root/dev_cli/shell/bash.sh" ] && '
        'source "$_dev_rc_root/dev_cli/shell/bash.sh"\n'
        'unset _dev_rc_root',
        '[ -f "$HOME/dev_cli/shell/bash.sh" ] && source "$HOME/dev_cli/shell/bash.sh"',
    ],
    ZSHRC_SOURCE_LINE: [
        '_dev_rc_root="${${(%):-%N}:A:h}"\n'
        '[[ -f "$_dev_rc_root/dev_cli/shell/zsh.sh" ]] && '
        'source "$_dev_rc_root/dev_cli/shell/zsh.sh"\n'
        'unset _dev_rc_root',
        '[[ -f "$HOME/dev_cli/shell/zsh.sh" ]] && source "$HOME/dev_cli/shell/zsh.sh"',
    ],
    PSRC_SOURCE_LINE: [
        '. "$PSScriptRoot\\dev_cli\\shell\\profile.ps1"',
        '. "$HOME\\dev_cli\\shell\\profile.ps1"',
    ],
}


def _ensure_profile_source(path, source):
    """Replace the managed legacy redirect or append it without touching user content."""
    content = path.read_text(encoding='utf-8') if path.exists() else ''
    if source.strip() in content:
        return
    if source == PSRC_SOURCE_LINE and any(
            line.strip() == '. "$DevCliRoot\\shell\\profile.ps1"'
            for line in content.splitlines()):
        return
    for legacy in LEGACY_PROFILE_SOURCES.get(source, ()):
        if legacy.strip() in content:
            content = content.replace(legacy.strip(), source.strip())
            path.write_text(content, encoding='utf-8')
            return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a', encoding='utf-8', newline='\n') as profile:
        profile.write(f"\n{source.strip()}\n" if content else f"{source.strip()}\n")


def _init_tool_link():
    """Expose the selected primary tool at one stable, hidden home entry point."""
    link = Path.home() / '.dev_cli'
    target = checkouts.resolve_context(SCRIPT_DIR).primary_root
    if _is_dir_link(link):
        if link.resolve() == target.resolve():
            emit_ok(f"dev tool link -> {target}")
            return 0
        if not link.exists():
            try:
                link.unlink()
            except OSError:
                link.rmdir()
        else:
            if link.resolve() != (Path.home() / 'dev_cli').resolve():
                emit_error(f"{link} already links to {link.resolve()}; expected {target}.")
                return 1
            try:
                link.unlink()
            except OSError:
                link.rmdir()
    if link.exists():
        emit_error(f"Refusing to replace existing {link}; move it aside, then rerun dev init.")
        return 1
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as error:
        if os.name != 'nt':
            emit_error(f"Could not create {link}: {error}")
            return 1
        result = subprocess.run(
            ['cmd', '/c', 'mklink', '/J', str(link), str(target)],
            capture_output=True, text=True, check=False)
        if result.returncode != 0:
            emit_error(f"Could not create {link}: {result.stderr.strip() or result.stdout.strip()}")
            return 1
    emit_ok(f"dev tool link -> {target}")
    return 0


def _init_windows():
    """Register the redirect for both installed PowerShell editions."""
    shells = [shell for shell in ('pwsh', 'powershell') if shutil.which(shell)]
    if not shells:
        emit_error("PowerShell is required to install the shell profile")
        return 1

    _ensure_profile_source(Path.home() / '.psrc.ps1', PSRC_SOURCE_LINE)
    for shell in shells:
        result = subprocess.run(
            [shell, '-NoProfile', '-Command',
             '[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); '
             '$PROFILE.CurrentUserCurrentHost'],
            capture_output=True, text=True, encoding='utf-8')
        if result.returncode != 0 or not result.stdout.strip():
            emit_error(f"Could not determine {shell} $PROFILE: {result.stderr.strip()}")
            return 1
        profile_path = Path(result.stdout.strip())
        content = profile_path.read_text(encoding='utf-8') if profile_path.exists() else ''
        if '.psrc.ps1' not in content:
            _ensure_profile_source(profile_path, PSRC_CONTENT)
        emit_ok(f"{shell} profile -> .psrc.ps1 ({profile_path})")
    return 0


def _path_with_entry(path_value, entry):
    """Return a Windows PATH value with entry appended, or None if an equivalent entry is present."""
    wanted = ntpath.normcase(ntpath.normpath(entry))
    parts = [part.strip() for part in path_value.split(';') if part.strip()]
    if any(ntpath.normcase(ntpath.normpath(ntpath.expandvars(part))) == wanted for part in parts):
        return None
    return f"{path_value.rstrip(';')};{entry}" if parts else entry


def _init_user_path():
    """Append the tool link to the user PATH for processes that skip shell profiles (agents, apps)."""
    import ctypes  # pylint: disable=import-outside-toplevel
    import winreg  # pylint: disable=import-outside-toplevel,import-error

    link = str(Path.home() / '.dev_cli')
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment', 0,
                            winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as key:
            try:
                current, kind = winreg.QueryValueEx(key, 'Path')
            except FileNotFoundError:
                current, kind = '', winreg.REG_EXPAND_SZ
            updated = _path_with_entry(current, link)
            if updated is None:
                emit_ok(f"user PATH includes {link}")
                return 0
            winreg.SetValueEx(key, 'Path', 0, kind, updated)
    except OSError as error:
        emit_error(f"Could not add {link} to the user PATH: {error}")
        return 1
    # Explorer rereads the environment on this broadcast, so apps it starts from now on get the entry.
    ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, 'Environment', 0x0002, 5000, None)
    emit_ok(f"user PATH includes {link}; restart running apps to pick it up")
    return 0


def _init_unix():
    """Register native bash and zsh setup without changing the user's shell."""
    _init_bash()
    _ensure_profile_source(Path.home() / '.zshrc', ZSHRC_SOURCE_LINE)
    emit_ok("Registered bash and zsh shell profiles")
    return 0


def _init_bash():
    """Register the interactive and login Bash profiles."""
    _ensure_profile_source(Path.home() / '.bashrc', BASHRC_SOURCE_LINE)
    # Login bash reads only the first existing file in this order.
    login_profiles = [Path.home() / name for name in ('.bash_profile', '.bash_login', '.profile')]
    login_profile = next((path for path in login_profiles if path.exists()), login_profiles[0])
    content = login_profile.read_text(encoding='utf-8') if login_profile.exists() else ''
    if '.bashrc' in content:
        return
    _ensure_profile_source(
        login_profile,
        '[ -n "$BASH_VERSION" ] && [ -f "$HOME/.bashrc" ] && . "$HOME/.bashrc"')


def _init_bash_tools():
    """Provision the optional line editor at setup time, never at shell startup."""
    if (Path.home() / '.local' / 'share' / 'blesh' / 'ble.sh').is_file():
        emit_ok("Bash autosuggestions already installed")
        return 0
    if get_os_type() == 'windows':
        bash = terminal._git_bash()  # pylint: disable=protected-access
    else:
        bash = shutil.which('bash')
    if not bash:
        emit_error("Bash was not found; install Bash and rerun dev init.")
        return 1
    try:
        subprocess.run(
            [str(bash), '--noprofile', '--norc', (SCRIPT_DIR / 'setup' / 'install_blesh.sh').as_posix()],
            env=dict(os.environ, HOME=Path.home().as_posix()), check=True, timeout=180)
    except (OSError, subprocess.SubprocessError) as error:
        emit_error(f"Bash autosuggestions setup failed: {error}")
        return 1
    return 0


def _init_jq():
    """Install missing jq with the native package manager and verify it works."""
    system = get_os_type()
    search_path = os.environ.get('PATH', os.defpath)
    if system == 'windows' and os.environ.get('LOCALAPPDATA'):
        links = Path(os.environ['LOCALAPPDATA']) / 'Microsoft' / 'WinGet' / 'Links'
        search_path = os.pathsep.join((search_path, str(links)))
    try:
        jq = shutil.which('jq', path=search_path)
        if not jq:
            commands = {
                'windows': [
                    ['winget', 'install', '--id', 'jqlang.jq', '--exact', '--source', 'winget',
                     '--scope', 'user', '--accept-package-agreements', '--accept-source-agreements',
                     '--disable-interactivity']],
                'darwin': [['brew', 'install', 'jq']],
                'linux': [['apt-get', 'install', '-y', 'jq'], ['dnf', 'install', '-y', 'jq']],
            }
            command = next((candidate for candidate in commands[system]
                            if shutil.which(candidate[0])), None)
            if command is None:
                emit_error("Install jq with your OS package manager, then rerun dev init.")
                return 1
            prefix = ['sudo'] if system == 'linux' and os.geteuid() != 0 else []  # pylint: disable=no-member
            if command[0] == 'apt-get':
                subprocess.run([*prefix, 'apt-get', 'update'], check=True, timeout=300)
            subprocess.run([*prefix, *command], check=True, timeout=300)
            jq = shutil.which('jq', path=search_path)
            if not jq:
                emit_error("jq is not available after installation; open a new terminal and rerun dev init.")
                return 1
        version = subprocess.run(
            [jq, '--version'], check=True, capture_output=True, text=True, timeout=10).stdout.strip()
        if not version.startswith('jq-'):
            emit_error("jq --version returned unexpected output.")
            return 1
        query = subprocess.run(
            [jq, '-e', '.value == 42'], input='{"value":42}\n',
            check=True, capture_output=True, text=True, timeout=10)
        if query.stdout.strip() != 'true':
            emit_error("jq JSON verification returned unexpected output.")
            return 1
    except (OSError, subprocess.SubprocessError) as error:
        emit_error(f"jq setup failed: {error}")
        return 1
    emit_ok(f"{version} verified ({jq})")
    return 0


def _init_config():
    """Create the private override config from the sample, prompting for a
    username when one isn't already configured and the terminal is interactive."""
    if OVERRIDE_CONFIG_FILE.is_file():
        emit_ok(f"{OVERRIDE_CONFIG_FILE} already exists")
        return 0
    if not SAMPLE_CONFIG_FILE.is_file():
        emit_error(f"Sample config not found: {SAMPLE_CONFIG_FILE}")
        return 1

    config = load_jsonc(SAMPLE_CONFIG_FILE)
    if not config.get('identity', {}).get('username') and sys.stdin.isatty():
        try:
            answer = input(
                "Username for branch names/PRs (blank = auto-detect from OS): ").strip()
        except EOFError:
            answer = ''
        if answer:
            config.setdefault('identity', {})['username'] = answer

    save_config(config)
    emit_ok(f"Created {OVERRIDE_CONFIG_FILE}")
    return 0


def _env_path():
    """Path to the private environment file for this platform."""
    name = {
        'windows': 'env_windows.ps1',
        'darwin': 'env_mac.sh',
        'linux': 'env_linux.sh',
    }[get_os_type()]
    return checkouts.resolve_context(SCRIPT_DIR).private_root / 'dev_env' / name


def _init_env_stub(env_path=None):
    """Create the custom hook, sourced last and never overwritten."""
    env_path = env_path or _env_path()
    if env_path.suffix == '.ps1':
        stub = (
            "# Custom environment setup, sourced last by dev_cli/shell/profile.ps1.\n"
            "# Safe to edit; dev init never overwrites an existing file here.\n"
            "# Example: $env:PATH = \"C:\\my\\tool\\bin;$env:PATH\"\n")
    else:
        stub = (
            "# Custom environment setup, sourced last by dev_cli's bash/zsh profiles.\n"
            "# Safe to edit; dev init never overwrites an existing file here.\n"
            "# Example: export PATH=\"$HOME/my-tool/bin:$PATH\"\n")

    if env_path.is_file():
        emit_ok(f"{env_path} already exists")
        return 0
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text(stub, encoding='utf-8')
    emit_ok(f"Created {env_path}")
    return 0


def _init_ai():
    """Prompt for an AI provider and persist changes before invoking its setup."""
    config = load_config()
    try:
        provider = ai.provider_name(config)
        if sys.stdin.isatty():
            choices = ', '.join(ai.PROVIDERS)
            try:
                answer = input(
                    f"AI provider ({choices}; claude setup not implemented) [{provider}]: ").strip()
            except EOFError:
                answer = ''
            provider = answer or provider
        selected = {**config, 'ai': {**config.get('ai', {}), 'provider': provider}}
        ai.provider_name(selected)
    except ValueError as error:
        emit_error(f"AI provider selection failed: {error}")
        return 1

    if selected != config:
        override = load_jsonc(OVERRIDE_CONFIG_FILE) if OVERRIDE_CONFIG_FILE.is_file() else {}
        override['ai'] = {**override.get('ai', {}), 'provider': provider}
        save_config(override)
    return ai.setup_ai(selected, sys.modules[__name__])


def cmd_init(args):
    """Bootstrap shared development tools, profiles, and last-running hooks."""
    python = runtime.ensure_python()
    rc = _init_tool_link()
    if rc != 0:
        return rc
    rc = _init_config()
    if rc != 0:
        return rc
    rc = _init_jq()
    if rc != 0:
        return rc
    system = get_os_type()
    config = load_config()
    rc = _init_windows() if system == 'windows' else _init_unix()
    if rc != 0:
        return rc
    if system == 'windows':
        rc = _init_user_path()
        if rc != 0:
            return rc
        rc = terminal.setup_windows_terminal(config, sys.modules[__name__])
        if rc != 0:
            return rc
        if config.get('defaultShell', 'system') == 'bash':
            _init_bash()
            rc = _init_env_stub(_env_path().with_name('env_windows.sh'))
            if rc != 0:
                return rc
    rc = _init_env_stub()
    if rc != 0:
        return rc
    if system != 'windows' or config.get('defaultShell', 'system') == 'bash':
        rc = _init_bash_tools()
        if rc != 0:
            return rc
    rc = _init_ai()
    if rc != 0:
        return rc
    _init_markdownlint()
    emit_ok(f"Default Python: {python}")
    hooks = [str(_env_path())]
    if system == 'windows' and config.get('defaultShell', 'system') == 'bash':
        hooks.append(str(_env_path().with_name('env_windows.sh')))
    print(f"Customize {' or '.join(hooks)}; it runs LAST, after dev_cli sets PATH.")
    print(f"Edit {OVERRIDE_CONFIG_FILE} for Python version, machines, and repositories.")
    print("Open a new terminal to use dev, python, and python3.")
    return 0


def _working_tree_tar(root):
    """Tar the checkout as tests see it: tracked files with git's modes, plus untracked unignored files."""
    def git_paths(*arguments):
        listing = subprocess.run(['git', '-C', str(root), 'ls-files', '-z', *arguments],
                                 capture_output=True, check=True).stdout
        return [entry.decode('utf-8') for entry in listing.split(b'\0') if entry]

    modes = {}
    for entry in git_paths('-s'):
        info, path = entry.split('\t', 1)
        modes[path] = int(info.split()[0], 8) & 0o777
    for path in git_paths('-o', '--exclude-standard'):
        modes.setdefault(path, 0o644)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w') as archive:
        for path, mode in sorted(modes.items()):
            source = root / path
            if source.is_file():
                member = archive.gettarinfo(str(source), arcname=path)
                member.mode = mode
                with source.open('rb') as content:
                    archive.addfile(member, content)
    return buffer.getvalue()


def _test_wsl():
    """Run the unit suite in WSL against a throwaway copy of this checkout's working tree."""
    if get_os_type() != 'windows' or not shutil.which('wsl'):
        emit_error("dev test --wsl needs Windows with WSL installed")
        return 1
    print(f"\n{Colors.BLUE}Running tests in WSL...{Colors.NC}", flush=True)
    script = ('dir=$(mktemp -d) && trap \'rm -rf "$dir"\' EXIT && cd "$dir" && tar -x && '
              'python3 -u -m unittest discover -p "test_*.py" -b')
    return subprocess.run(['wsl', '-e', 'bash', '-c', script],
                          input=_working_tree_tar(SCRIPT_DIR), check=False).returncode


MARKDOWNLINT_OFFLINE = ['exec', '--offline', '--yes', '--package=markdownlint-cli', '--', 'markdownlint']


def _native_tool(name):
    """Find ``name`` on PATH, ignoring Windows binaries seen through WSL interop (they misread Linux paths)."""
    path = shutil.which(name)
    if path and get_os_type() != 'windows' and re.match(r'/mnt/[a-z]/', path):
        return None
    return path


def _markdownlint_command():
    """Return an installed or npm-cached markdownlint that runs offline, or None."""
    installed = _native_tool('markdownlint')
    npm = _native_tool('npm')
    candidates = ([[installed]] if installed else []) + ([[npm, *MARKDOWNLINT_OFFLINE]] if npm else [])
    for command in candidates:
        try:
            probe = subprocess.run([*command, '--version'], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            continue
        if probe.returncode == 0:
            return command
    return None


def _init_markdownlint():
    """Cache markdownlint for offline `dev md lint`; it is optional, so failures only warn."""
    if _markdownlint_command():
        emit_ok("Markdown lint available offline")
        return
    npm = _native_tool('npm')
    if not npm:
        emit_warn("npm not found; dev md lint is unavailable until markdownlint or Node.js is installed")
        return
    try:
        subprocess.run([npm, 'exec', '--yes', '--package=markdownlint-cli', '--', 'markdownlint', '--version'],
                       check=True, capture_output=True, timeout=300)
    except (OSError, subprocess.SubprocessError) as error:
        emit_warn(f"Could not cache markdownlint-cli from npm: {error}")
        return
    if _markdownlint_command():
        emit_ok("Markdown lint cached for offline use")
    else:
        emit_warn("markdownlint-cli was fetched but does not run offline")


def cmd_test(args):
    """Run the full unit suite and lint the production Python modules."""
    if not (SCRIPT_DIR / 'tests').is_dir():
        emit_error("tests/ not found")
        return 1

    print(f"{Colors.BLUE}Running tests...{Colors.NC}", flush=True)
    if args.serial:
        result = subprocess.run(
            [sys.executable, '-u', '-m', 'unittest', 'discover', '-p', 'test_*.py', '-b'],
            cwd=str(SCRIPT_DIR))
        test_status = result.returncode
    else:
        from dev_cli.dev import test as runner  # pylint: disable=import-outside-toplevel
        test_status = runner.run(SCRIPT_DIR)
    if args.wsl:
        wsl_status = _test_wsl()
        test_status = test_status or wsl_status

    print(f"\n{Colors.BLUE}Running pylint...{Colors.NC}", flush=True)
    lint = subprocess.run(
        [sys.executable, '-u', '-m', 'pylint', 'dev_cli',
         *sorted(path.name for path in SCRIPT_DIR.glob('*.py') if not path.name.startswith('test_'))],
        cwd=str(SCRIPT_DIR))
    names_status = _check_public_names(SCRIPT_DIR)
    return test_status or lint.returncode or names_status


def _public_name_findings(root, names):
    """`path:line: name` for each roster name in tracked files, the branch name, or unpublished commit messages."""
    def git(*command):
        result = subprocess.run(['git', '-C', str(root), *command], capture_output=True, text=True,
                                encoding='utf-8', errors='replace', check=False)
        return result.stdout if result.returncode == 0 else None

    findings = []
    for relative in (git('ls-files', '-z') or '').split('\0'):
        try:
            lines = (root / relative).read_text(encoding='utf-8').splitlines() if relative else []
        except (OSError, UnicodeDecodeError):
            continue
        findings += [f'{relative}:{number}: {", ".join(found)}' for number, line in enumerate(lines, 1)
                     if (found := _named_teammates(line, names))]
    for label, text in (('branch', git('rev-parse', '--abbrev-ref', 'HEAD')),
                        ('unpublished commit messages', git('log', '--format=%B', '@{upstream}..HEAD')
                         or git('log', '--format=%B', 'origin/main..HEAD'))):
        if found := _named_teammates(text, names):
            findings.append(f'{label}: {", ".join(found)}')
    return findings


def _check_public_names(root):
    """Fail when dev_cli's public files, branch or unpublished messages name a teammate from the private roster."""
    names = _teammate_names()
    if not names:
        return 0
    print(f"\n{Colors.BLUE}Checking public text for teammate names...{Colors.NC}", flush=True)
    findings = _public_name_findings(Path(root), names)
    for finding in findings:
        emit_error(f'Teammate name in public text: {finding}')
    return 1 if findings else 0


# =============================================================================
# ADO (Azure DevOps) Commands
# =============================================================================

def get_ado_pat():
    """Get the stored ADO PAT, or None if not set"""
    if ADO_PAT_FILE.exists():
        return ADO_PAT_FILE.read_text().strip()
    return None

def cmd_ado_set_pat(args):
    """Set the Azure DevOps PAT."""
    pat = args.pat
    if not pat:
        # Prompt for PAT if not provided
        try:
            pat = getpass.getpass("Enter your Azure DevOps PAT: ").strip()
        except EOFError:
            emit_error("No PAT provided")
            return 1

    if not pat:
        emit_error("PAT cannot be empty")
        return 1

    ADO_PAT_FILE.parent.mkdir(parents=True, exist_ok=True)
    ADO_PAT_FILE.write_text(pat)
    if sys.platform != 'win32':
        os.chmod(ADO_PAT_FILE, 0o600)

    emit_ok(f"ADO PAT saved to {ADO_PAT_FILE}")
    print(f"     {Colors.YELLOW}Note: Keep this file secure and do not commit it.{Colors.NC}")
    return 0

def cmd_ado_show_pat(args):
    """Show if ADO PAT is configured."""
    pat = get_ado_pat()
    if pat:
        masked = pat[:4] + '*' * (len(pat) - 8) + pat[-4:] if len(pat) > 8 else '****'
        emit_ok(f"ADO PAT is configured: {masked}")
        print(f"     Stored at: {ADO_PAT_FILE}")
    else:
        print(f"{Colors.YELLOW}ADO PAT is not configured{Colors.NC}")
        print("     Run: dev ado set-pat")
    return 0

def cmd_ado_clear_pat(args):
    """Clear the stored ADO PAT."""
    if ADO_PAT_FILE.exists():
        ADO_PAT_FILE.unlink()
        emit_ok("ADO PAT cleared")
    else:
        print(f"{Colors.YELLOW}No ADO PAT was configured{Colors.NC}")
    return 0

def _ado_host_from_url(url):
    """Return the ADO host from a git remote URL, or None if not an ADO host."""
    if not url:
        return None
    url = _strip_url_credentials(url)
    m = re.match(r'https://([^/]+)/', url)
    if not m:
        return None
    host = m.group(1).lower()
    if host == 'dev.azure.com' or host.endswith('.visualstudio.com'):
        return host
    return None


def _ado_credential_helper_value():
    """Return the git credential.helper value that invokes `dev ado
    credential-helper`.

    Uses an absolute interpreter + dev.py path rather than relying on `dev`
    being on PATH: tools that invoke git internally (notably multi-repo
    checkout managers like gclient) run git with a sanitized PATH that does
    NOT include dev_cli, so a bare `!dev ...` helper would silently fail
    and git would fall back to prompting for a username. We also prefer the
    stable home-linked copy (~/.dev_cli/dev.py) over the currently-running
    script so the helper hits a fast local file instead of a slow
    Windows-mounted path (/mnt/c/...) when invoked from WSL.
    """
    home_copy = Path.home() / '.dev_cli' / 'dev.py'
    legacy_home_copy = Path.home() / 'dev_cli' / 'dev.py'
    dev_py = next(
        (path for path in (home_copy, legacy_home_copy) if path.exists()),
        checkouts.resolve_context(SCRIPT_DIR).primary_root / 'dev.py')
    py = shlex.quote(sys.executable or 'python3')
    script = shlex.quote(str(dev_py))
    return f'!{py} {script} ado credential-helper'


def _heal_ado_auth(repo_path):
    """Install a global, host-scoped git credential helper that supplies a fresh
    ADO bearer token on demand. Unlike a static http.extraheader, this re-fetches
    the token via `dev ado token` on every auth challenge, so it AUTO-HEALS when
    the token expires (as long as `az login` is still valid). Tools that invoke
    git internally (e.g. gclient sync, other repo-management wrappers) reuse
    it transparently.

    Returns the host that was healed, or None if the repo has no ADO remote.
    """
    host = _ado_host_from_url(get_remote_url(repo_path))
    if not host:
        return None
    base = f'https://{host}'
    quiet = {'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL}
    # Remove any stale static header we may have set previously: a forced
    # extraheader always wins over the credential helper and would send an
    # expired token, defeating auto-heal.
    subprocess.run(['git', 'config', '--global', '--unset-all',
                    f'http.{base}/.extraheader'], **quiet)
    # Reset the helper list for this host. The leading empty entry drops any
    # inherited global helper (e.g. `store`) so an ephemeral token is never
    # cached to ~/.git-credentials and served stale later.
    subprocess.run(['git', 'config', '--global', '--unset-all',
                    f'credential.{base}.helper'], **quiet)
    subprocess.run(['git', 'config', '--global', '--add',
                    f'credential.{base}.helper', ''], **quiet)
    subprocess.run(['git', 'config', '--global', '--add',
                    f'credential.{base}.helper', _ado_credential_helper_value()],
                   **quiet)
    return host


def cmd_ado_git(args):
    """Run a git command with ADO bearer token authentication."""
    git_args = args.git_args
    if git_args and git_args[0] == '--':
        git_args = git_args[1:]
    if not git_args:
        print("Usage: dev ado git <git-command> [args...]")
        print("Example: dev ado git pull")
        return 1

    token = get_ado_token()
    if not token:
        emit_error("Failed to get ADO token. Run: az login")
        return 1

    host = _heal_ado_auth(Path(os.getcwd()).resolve())
    if host:
        emit_ok(f"Installed auto-refreshing ADO auth for {host}; "
                "other tools' git invocations will reuse it and re-heal on expiry")

    result = subprocess.run(
        ['git', '-c', f'http.extraheader=Authorization: Bearer {token}'] + git_args)
    return result.returncode


def cmd_ado_credential_helper(args):
    """git credential helper: supply a fresh ADO bearer token on demand.

    Invoked by git (configured via `dev ado git`) as `... credential-helper get`.
    Only `get` produces output; `store`/`erase` are no-ops. Outputs nothing but
    the credential protocol fields so git can parse it cleanly.
    """
    # Drain git's protocol input on stdin so it doesn't see a broken pipe.
    try:
        sys.stdin.read()
    except Exception:
        pass
    if getattr(args, 'op', 'get') != 'get':
        return 0
    token = get_ado_token()
    if not token:
        return 1
    sys.stdout.write(f"username=ado\npassword={token}\n")
    return 0


def _decode_jwt_exp(token):
    """Return the JWT `exp` claim (epoch seconds) for the given token, or None.

    `az account get-access-token` returns tokens from its own cache, so a freshly
    fetched token may already be partway through (or past) its lifetime. The JWT
    itself carries the real expiry — trust that instead of a wall-clock heuristic.
    """
    if not token or not isinstance(token, str):
        return None
    parts = token.split('.')
    if len(parts) < 2:
        return None
    payload = parts[1]
    padding = '=' * (-len(payload) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload + padding)
        claims = json.loads(decoded)
    except (ValueError, json.JSONDecodeError):
        return None
    exp = claims.get('exp')
    if isinstance(exp, (int, float)):
        return float(exp)
    return None


def _get_cached_ado_token():
    """Return cached token if still valid, else None."""
    if not ADO_TOKEN_CACHE_FILE.exists():
        return None
    try:
        cache = json.loads(ADO_TOKEN_CACHE_FILE.read_text())
        expires = cache.get('expires', 0)
        token = cache.get('token')
        now = datetime.now(timezone.utc).timestamp()
        if now >= expires:
            return None
        jwt_exp = _decode_jwt_exp(token)
        if jwt_exp is not None and now >= jwt_exp - ADO_TOKEN_EXPIRY_BUFFER:
            return None
        return token
    except (json.JSONDecodeError, KeyError):
        pass
    return None


def _cache_ado_token(token):
    """Cache a token with expiry derived from its JWT `exp` claim when possible."""
    jwt_exp = _decode_jwt_exp(token)
    if jwt_exp is not None:
        expires = jwt_exp - ADO_TOKEN_EXPIRY_BUFFER
    else:
        expires = datetime.now(timezone.utc).timestamp() + ADO_TOKEN_CACHE_SECONDS
    cache = {
        'token': token,
        'expires': expires,
    }
    ADO_TOKEN_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    ADO_TOKEN_CACHE_FILE.write_text(json.dumps(cache))


def get_ado_token():
    """Get an ADO access token, using cache if available."""
    cached = _get_cached_ado_token()
    if cached:
        return cached

    az_cmd = shutil.which('az') or 'az'
    result = subprocess.run(
        [az_cmd, 'account', 'get-access-token',
         '--resource', '499b84ac-1321-427f-aa17-267ca6975798',
         '--query', 'accessToken', '-o', 'tsv'],
        capture_output=True, text=True
    )
    if result.returncode != 0:
        return None
    token = result.stdout.strip()
    if token:
        _cache_ado_token(token)
    return token


def cmd_ado_token(args):
    """Get an ADO access token (cached)."""
    token = get_ado_token()
    if not token:
        emit_error("Failed to get ADO token. Run: az login")
        return 1
    print(token)
    return 0


def _parse_ado_remote(url):
    """Parse org, project, repo from an ADO git remote URL.

    Supports:
      https://dev.azure.com/{org}/{project}/_git/{repo}
      https://{user}@dev.azure.com/{org}/{project}/_git/{repo}
      https://{org}.visualstudio.com/DefaultCollection/{project}/_git/{repo}
      https://{org}.visualstudio.com/{project}/_git/{repo}
      git@ssh.dev.azure.com:v3/{org}/{project}/{repo}
    Returns (org, project, repo) or None.
    """
    url = re.sub(r'\.git$', '', url)
    m = re.match(r'https://(?:[^@]+@)?dev\.azure\.com/([^/]+)/([^/]+)/_git/(.+)', url)
    if m:
        return m.group(1), m.group(2), m.group(3)
    m = re.match(r'https://([^.]+)\.visualstudio\.com/(?:DefaultCollection/)?([^/]+)/_git/(.+)', url)
    if m:
        return m.group(1), m.group(2), m.group(3)
    m = re.match(r'git@ssh\.dev\.azure\.com:v3/([^/]+)/([^/]+)/(.+)', url)
    if m:
        return m.group(1), m.group(2), m.group(3)
    return None


class AdoError(ValueError):
    """No ADO token was available, or ADO rejected a request; `code` is the HTTP status when there is one."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def _ado_request(method, url, body=None, timeout=30, *, text=False, content_type='application/json'):
    """Send one authenticated ADO request; return JSON (None when empty), or UTF-8 plain text with `text=True`.

    Raises AdoError without a token or when ADO rejects the request, with ADO's detail. A network error, a timeout,
    or a response cut short or not JSON raises OSError: a write may have taken effect before its response was lost,
    so callers must not assume it did not.
    """
    token = get_ado_token()
    if not token:
        raise AdoError('no ADO token; run az login')
    headers = {'Authorization': f'Bearer {token}'}
    if text:
        headers['Accept'] = 'text/plain'
    data = None
    if body is not None:
        data = json.dumps(body).encode('utf-8')
        headers['Content-Type'] = content_type
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if text and response.headers.get('Content-Type', '').split(';', 1)[0].strip().lower() != 'text/plain':
                raise OSError(f'ADO {method} response is not plain text')
            payload = response.read()
    except urllib.error.HTTPError as error:
        try:
            detail = error.read().decode('utf-8', 'replace')
        except (OSError, http.client.HTTPException):
            detail = ''
        raise AdoError(f'ADO {method} failed ({error.code}): {detail}', error.code) from None
    except http.client.HTTPException as error:
        raise OSError(f'ADO {method} response was cut short: {error!r}') from error
    if text:
        try:
            return payload.decode('utf-8-sig')
        except UnicodeError as error:
            raise OSError(f'ADO {method} text response is not UTF-8') from error
    if not payload.strip():
        return None
    try:
        return json.loads(payload)
    except ValueError as error:
        raise OSError(f'ADO {method} response is not JSON') from error


def _ado_get_json(url, timeout=30):
    """GET JSON from an ADO REST endpoint. Returns the parsed body, or None on any failure (no token, rejection,
    network error or timeout, or a body that is not JSON), which callers treat as "unavailable".
    """
    try:
        return _ado_request('GET', url, timeout=timeout)
    except (OSError, ValueError):
        return None


def _ado_item_ref(ref):
    for prefix, kind in (('refs/heads/', 'branch'), ('refs/tags/', 'tag')):
        if ref.startswith(prefix) and ref[len(prefix):].strip():
            return kind, ref[len(prefix):]
    if ref.startswith('refs/') or not ref.strip():
        raise ValueError('--ref must name a branch, refs/tags/<tag>, or a full commit SHA')
    return ('commit' if re.fullmatch(r'[0-9a-fA-F]{40}', ref) else 'branch'), ref


def cmd_ado_file(args):
    """Read text or item metadata from an Azure Repos repository without a checkout."""
    from dev_cli.dev import pipeline as pipelines  # pylint: disable=import-outside-toplevel
    try:
        if not args.repository.strip() or not args.path.strip():
            raise ValueError('Repository and item path must not be empty')
        path = '/' + args.path.strip('/')
        params = {'path': path, '$format': 'json', 'api-version': ADO_API_VERSION}
        if not args.json:
            params.update(includeContent='true', includeContentMetadata='true')
        kind, version = _ado_item_ref(args.ref) if args.ref is not None else (None, None)
        if kind:
            params.update({'versionDescriptor.version': version, 'versionDescriptor.versionType': kind})
        org, project = pipelines.project(args, sys.modules[__name__])
        root = '/'.join(urllib.parse.quote(part, safe='') for part in (org, project))
        repo = urllib.parse.quote(args.repository, safe='')
        item = _ado_request('GET', f'https://dev.azure.com/{root}/_apis/git/repositories/{repo}/items?'
                            f'{urllib.parse.urlencode(params)}')
        if (not isinstance(item, dict) or item.get('path') != path
                or not isinstance(item.get('commitId'), str) or not item['commitId']):
            raise ValueError('Invalid Git Item response for the requested path')
        if kind == 'commit' and item['commitId'].casefold() != version.casefold():
            raise ValueError('The returned Git Item did not match the requested commit')
        if args.json:
            print(json.dumps(item, indent=2))
            return 0
        if item.get('isFolder') or item.get('gitObjectType') == 'tree':
            raise ValueError('Item is a directory; use --json for its metadata')
        metadata = item.get('contentMetadata') or {}
        if not isinstance(metadata, dict):
            raise ValueError('Invalid Git Item content metadata')
        if metadata.get('isBinary'):
            raise ValueError('Item is binary; use --json for its metadata')
        content = item.get('content')
        if not isinstance(content, str):
            raise ValueError('Git Item response has no text content')
        sys.stdout.write(content.replace('\r\n', '\n'))
    except (OSError, ValueError) as error:
        emit_error(f'Cannot read ADO item {args.repository}:{args.path}: {error}')
        return 1
    return 0


def _work_item_text(fields):
    """A work item's written text as plain text: its Description, and for a Bug also Repro Steps, where Bugs usually
    carry it."""
    parts = [fields.get('System.Description')]
    if fields.get('System.WorkItemType') == 'Bug':
        parts.append(fields.get('Microsoft.VSTS.TCM.ReproSteps'))
    return ' '.join(html.unescape(re.sub(r'<[^>]+>', ' ', ' '.join(filter(None, parts)))).split())


def _work_item_row(org, project, item):
    """The fields people read from a work item, plus the PR IDs linked through its native artifact links."""
    fields = item.get('fields') or {}
    prs = []
    for relation in item.get('relations') or []:
        url = urllib.parse.unquote(relation.get('url') or '')
        if relation.get('rel') == 'ArtifactLink' and url.startswith('vstfs:///Git/PullRequestId/'):
            prs.append(int(url.rsplit('/', 1)[-1]))
    return {
        'id': item['id'],
        'type': fields.get('System.WorkItemType'),
        'state': fields.get('System.State'),
        'reason': fields.get('System.Reason'),
        'title': fields.get('System.Title'),
        'assignedTo': (fields.get('System.AssignedTo') or {}).get('displayName'),
        'iteration': fields.get('System.IterationPath'),
        'area': fields.get('System.AreaPath'),
        'parent': fields.get('System.Parent'),
        'prs': sorted(prs),
        'text': _work_item_text(fields),
        'url': f'https://dev.azure.com/{urllib.parse.quote(org)}/{urllib.parse.quote(project)}/_workitems/edit/'
               f'{item["id"]}',
    }


def _read_work_items(org, project, ids):
    """Read work items with their relations; raise naming any ID that is missing or not readable."""
    rows = {}
    base = f'https://dev.azure.com/{urllib.parse.quote(org)}/{urllib.parse.quote(project)}/_apis/wit/workitems'
    for start in range(0, len(ids), 200):
        chunk = ids[start:start + 200]
        query = urllib.parse.urlencode({'ids': ','.join(map(str, chunk)), '$expand': 'relations',
                                        'errorPolicy': 'omit', 'api-version': ADO_API_VERSION})
        data = _ado_request('GET', f'{base}?{query}')
        if not isinstance(data, dict) or not isinstance(data.get('value'), list):
            raise ValueError('Invalid work item response')
        for item in data['value']:
            if isinstance(item, dict) and item.get('id') in chunk:
                rows[item['id']] = _work_item_row(org, project, item)
    missing = [work_item_id for work_item_id in ids if work_item_id not in rows]
    return [rows[work_item_id] for work_item_id in ids if work_item_id in rows], missing


def _work_item_id(value):
    """argparse type for an ADO work item ID; one invalid ID would make ADO reject the whole batch."""
    try:
        number = int(value)
    except ValueError:
        number = 0
    if not 1 <= number <= 2**31 - 1:
        raise argparse.ArgumentTypeError(f'invalid work item ID: {value}')
    return number


def fix_squad_reader(config):
    """A `work_path -> (fix-squad PR IDs, unknown-origin PR IDs)` reader for the configured `workBoard`, or None
    without one; a malformed `workExcludePRs` or a failed read raises when it is called."""
    board = config.get('workBoard')
    if board is None:
        return None

    def read(work_path):
        import work_join  # pylint: disable=import-outside-toplevel
        org, _, project = board.partition('/')
        return work_join.fix_squad(work_path, org, project, _WorkReads(org, project, config.get('workBoardArea')),
                                   work_join.excluded_prs(config.get('workExcludePRs', [])))
    return read


class _WorkReads:
    """ADO reads for `dev work check --live`'s join; each raises OSError or ValueError instead of partial data."""

    def __init__(self, org, project, area):
        self.org, self.project, self.area = org, project, area
        self.base = f'https://dev.azure.com/{urllib.parse.quote(org)}/{urllib.parse.quote(project)}/_apis'

    def items(self, ids):
        rows, _ = _read_work_items(self.org, self.project, list(ids)) if ids else ([], [])
        return {row['id']: row for row in rows}

    def iterations(self):
        """(iteration path, start, finish) for every dated leaf, from the project's iteration tree."""
        tree = _ado_request('GET', f'{self.base}/wit/classificationnodes/Iterations'
                            f'?$depth=10&api-version={ADO_API_VERSION}')
        if not isinstance(tree, dict) or not tree.get('name'):
            raise ValueError('Invalid iteration tree')
        leaves, pending = [], [(tree, tree['name'])]
        while pending:
            node, path = pending.pop()
            children = node.get('children') or []
            pending.extend((child, f"{path}\\{child['name']}") for child in children)
            dates = node.get('attributes') or {}
            if not children and dates.get('startDate') and dates.get('finishDate'):
                leaves.append((path, date.fromisoformat(dates['startDate'][:10]),
                               date.fromisoformat(dates['finishDate'][:10])))
        return leaves

    def cohort(self):
        """Proposed, Committed and Started Deliverables assigned to the user under the configured area."""
        if not self.area:
            raise ValueError('workBoardArea is not configured')
        area = self.area.replace("'", "''")
        result = _ado_request('POST', f'{self.base}/wit/wiql?api-version={ADO_API_VERSION}', {'query': (
            "SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
            "AND [System.WorkItemType] = 'Deliverable' AND [System.AssignedTo] = @Me "
            f"AND [System.State] IN ('Proposed', 'Committed', 'Started') AND [System.AreaPath] UNDER '{area}'")})
        if not isinstance(result, dict) or not isinstance(result.get('workItems'), list):
            raise ValueError('Invalid WIQL response')
        return [item['id'] for item in result['workItems']]

    def authored_prs(self):
        """The user's active PRs (drafts included) with their linked work item IDs."""
        prs = []
        for _, entry in _discover_authored_prs(self.org, self.project):
            pr = _fetch_pr(self.org, self.project, urllib.parse.quote(entry['repository'], safe=''), entry['id'],
                           include_work_items=True)
            if not isinstance(pr, dict) or pr.get('pullRequestId') != entry['id']:
                raise OSError(f"could not read PR {entry['id']}")
            prs.append({'id': entry['id'], 'repository': entry['repository'], 'draft': entry['draft'],
                        'workItems': [int(ref['id']) for ref in pr.get('workItemRefs') or []],
                        'base': pr.get('basePullRequestId')})
        return prs


def cmd_ado_wi(args):
    """Show work items by ID, or the items a flat WIQL query returns, as text or JSON."""
    if args.wi_command == 'update':
        return cmd_ado_wi_update(args)
    from dev_cli.dev import pipeline as pipelines  # pylint: disable=import-outside-toplevel
    try:
        org, project = pipelines.project(args, sys.modules[__name__])
        if args.wi_command == 'query':
            if not 1 <= args.top <= 1000:
                raise ValueError('--top must be between 1 and 1000')
            base = f'https://dev.azure.com/{urllib.parse.quote(org)}/{urllib.parse.quote(project)}/_apis/wit'
            result = _ado_request('POST', f'{base}/wiql?$top={args.top}&api-version={ADO_API_VERSION}',
                                  {'query': args.wiql})
            if not isinstance(result, dict) or result.get('queryResultType') != 'workItem':
                raise ValueError('Only flat WIQL queries (FROM WorkItems) are supported')
            ids = [item['id'] for item in result.get('workItems') or []]
        else:
            ids = list(dict.fromkeys(args.ids))
        rows, missing = _read_work_items(org, project, ids) if ids else ([], [])
    except (OSError, ValueError) as error:
        emit_error(f'Cannot read work items: {error}')
        return 1
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        for row in rows:
            print(f"{row['id']} {row['type']} [{row['state']}] {row['title']}")
            print(f"  {row['assignedTo'] or 'unassigned'} | {row['iteration']} | {row['url']}")
            if row['prs']:
                print(f"  PRs: {', '.join(map(str, row['prs']))}")
        if not rows and not missing:
            print('No work items.')
    if missing:
        emit_error(f"Not found or not readable: {', '.join(map(str, missing))}")
        return 1
    return 0


WI_MARKDOWN_FIELDS = {'description': 'System.Description', 'repro': 'Microsoft.VSTS.TCM.ReproSteps'}
WI_FIELDS_API = '7.1-preview.3'  # the first version that reads and writes multilineFieldsFormat


def _wi_text_file(path, flag):
    try:
        text = sys.stdin.read() if path == '-' else Path(path).read_text(encoding='utf-8-sig')
    except (OSError, UnicodeError) as error:
        raise ValueError(f'cannot read {flag} {path}: {error}') from error
    if not text.strip():
        raise ValueError(f'{flag} {path} is empty')
    return text


def _wi_update_plan(item, args, texts):
    """The JSON Patch for an update, and the fields it expects to read back. Refuses (ValueError) to switch a field
    that already holds HTML to Markdown without --yes, since ADO can't switch a field back."""
    fields, formats = item.get('fields') or {}, item.get('multilineFieldsFormat') or {}
    ops = [{'op': 'test', 'path': '/rev', 'value': item['rev']}]
    expected = {}
    for flag, text in texts.items():
        field = WI_MARKDOWN_FIELDS[flag]
        current = fields.get(field) or ''
        if current.strip() and (formats.get(field) or 'html').lower() != 'markdown' and not args.yes:
            preview = ' '.join(re.sub(r'<[^>]+>', ' ', current).split())[:300]
            raise ValueError(f'{field} holds HTML that would switch to Markdown for good: "{preview}". '
                             'Pass --yes to convert it')
        ops += [{'op': 'add', 'path': f'/fields/{field}', 'value': text},
                {'op': 'add', 'path': f'/multilineFieldsFormat/{field}', 'value': 'Markdown'}]
        expected[field] = text
    for value, field in ((args.state, 'System.State'), (args.reason, 'System.Reason'),
                         (args.resolved_reason, 'Microsoft.VSTS.Common.ResolvedReason')):
        if value is not None:
            ops.append({'op': 'add', 'path': f'/fields/{field}', 'value': value})
            expected[field] = value
    return ops, expected


def _wi_mismatches(item, expected, markdown):
    """Fields the readback doesn't show as written. Text compares with line endings normalized and HTML entities
    decoded, since ADO stores a Markdown `&` as `&amp;`."""
    fields, formats = item.get('fields') or {}, item.get('multilineFieldsFormat') or {}

    def normal(text):
        return html.unescape(text.replace('\r\n', '\n')).strip()

    wrong = [field for field, value in expected.items() if normal(fields.get(field) or '') != normal(value)]
    return wrong + [f'{field} format' for field in markdown if (formats.get(field) or '').lower() != 'markdown']


def cmd_ado_wi_update(args):
    """Update a work item's Markdown fields, state and reasons, or add a Markdown comment, then read it back."""
    from dev_cli.dev import pipeline as pipelines  # pylint: disable=import-outside-toplevel
    texts = {flag: path for flag, path in (('description', args.description_file), ('repro', args.repro_file)) if path}
    if not texts and args.comment is None and all(value is None for value in (
            args.state, args.reason, args.resolved_reason)):
        emit_error('Nothing to update: give --description-file, --repro-file, --state, --reason, --resolved-reason '
                   'or --comment')
        return 1
    if list(texts.values()).count('-') > 1:
        emit_error('Only one of --description-file and --repro-file can read stdin')
        return 1
    if args.comment is not None and not args.comment.strip():
        emit_error('--comment is empty')
        return 1
    try:
        org, project = pipelines.project(args, sys.modules[__name__])
        texts = {flag: _wi_text_file(path, f'--{flag}-file') for flag, path in texts.items()}
        if _refuse_teammate_names(*texts.values(), args.comment):
            return 1
        base = f'https://dev.azure.com/{urllib.parse.quote(org)}/{urllib.parse.quote(project)}/_apis/wit/workitems/'
        url = f'{base}{args.id}?api-version={WI_FIELDS_API}'
        item = _ado_request('GET', url)
        if not isinstance(item, dict) or item.get('id') != args.id or 'rev' not in item:
            raise ValueError(f'could not read work item {args.id}')
        ops, expected = _wi_update_plan(item, args, texts)
        if len(ops) > 1:
            _ado_request('PATCH', url, ops, content_type='application/json-patch+json')
        comment = None
        if args.comment is not None:
            comment = _ado_request('POST', f'{base}{args.id}/comments?format=markdown&api-version=7.1-preview.4',
                                   {'text': args.comment})
            if not isinstance(comment, dict) or not comment.get('id'):
                raise OSError('ADO did not return the new comment')
        readback = _ado_request('GET', url)
        if not isinstance(readback, dict):
            raise OSError(f'could not read work item {args.id} back')
    except AdoError as error:
        emit_error(f'Work item {args.id} not updated: {error}')
        return 1
    except (OSError, ValueError) as error:
        emit_error(f'Work item {args.id}: {error}')
        return 1
    wrong = _wi_mismatches(readback, expected, [WI_MARKDOWN_FIELDS[flag] for flag in texts])
    if wrong:
        emit_error(f"Work item {args.id} reads back differently for: {', '.join(wrong)}")
        return 1
    fields = readback.get('fields') or {}
    print(f"Updated {args.id} {fields.get('System.WorkItemType')} [{fields.get('System.State')}] "
          f"{fields.get('System.Title')} (rev {readback.get('rev')})")
    if comment:
        print(f"  Comment {comment['id']} added")
    print(f"  https://dev.azure.com/{urllib.parse.quote(org)}/{urllib.parse.quote(project)}/_workitems/edit/{args.id}")
    return 0


def _fetch_pr(org, project, repo, pr_id, api_version=ADO_API_VERSION, include_work_items=False):
    """Fetch PR details from ADO REST API. Returns the PR dict or None."""
    base = f'https://dev.azure.com/{org}/{project}/_apis/git/repositories'
    refs = '&includeWorkItemRefs=true' if include_work_items else ''
    return _ado_get_json(f'{base}/{repo}/pullrequests/{pr_id}?api-version={api_version}{refs}')


def _fetch_pr_threads(org, project, repo, pr_id):
    """Fetch PR comment threads from ADO REST API. Returns list of threads or None."""
    base = f'https://dev.azure.com/{org}/{project}/_apis/git/repositories'
    data = _ado_get_json(f'{base}/{repo}/pullrequests/{pr_id}/threads?api-version={ADO_API_VERSION}')
    if (not isinstance(data, dict) or not isinstance(data.get('value'), list)
            or not all(isinstance(thread, dict) for thread in data['value'])):
        return None
    return data['value']


def _ado_list_pages(url, params, id_key, *, short_page_is_last=False):
    """Read an offset-paginated ADO list, rejecting overlapping pages."""
    page_size = 100
    records, seen = [], set()
    while True:
        query = urllib.parse.urlencode({
            **params, '$top': page_size, '$skip': len(records),
        })
        data = _ado_request('GET', f'{url}?{query}')
        if not isinstance(data, dict) or not isinstance(data.get('value'), list):
            raise ValueError(f'Invalid Azure DevOps list at offset {len(records)}')
        page = data['value']
        if not page:
            return records
        for record in page:
            key = record.get(id_key) if isinstance(record, dict) else None
            if not isinstance(key, (int, str)) or isinstance(key, bool) or not key:
                raise ValueError(f'Invalid {id_key} at offset {len(records)}')
            if key in seen:
                raise ValueError(f'Repeated {id_key} at offset {len(records)}; pagination did not advance safely')
            seen.add(key)
            records.append(record)
        if short_page_is_last and len(page) < page_size:
            return records


def _fetch_pr_policy_evaluations(org, project_id, pr_id):
    """Read all applicable policy evaluations, following pagination."""
    # Fetching beyond a short evaluation page can return the last evaluation again.
    return _ado_list_pages(f'https://dev.azure.com/{urllib.parse.quote(org, safe="")}/'
                           f'{urllib.parse.quote(project_id, safe="")}/_apis/policy/evaluations', {
                               'artifactId': f'vstfs:///CodeReview/CodeReviewId/{project_id}/{pr_id}',
                               'api-version': f'{ADO_API_VERSION}-preview.1',
                           }, 'evaluationId', short_page_is_last=True)


def _pr_policy_exclusions():
    pr_config = load_config().get('pr', {})
    if not isinstance(pr_config, dict):
        raise ValueError("pr configuration must be an object")
    exclude = pr_config.get('policyExclude', [])
    if (not isinstance(exclude, list)
            or not all(isinstance(item, str) and item.strip() for item in exclude)):
        raise ValueError("pr.policyExclude must be a list of nonempty name patterns")
    return exclude


def _pr_policy_names(record):
    """An evaluation's policy names in the order exclusions match them: display name (or genre/status name), status
    name, and policy type name; empty when absent."""
    config = record.get('configuration')
    if not isinstance(config, dict):
        raise ValueError('Missing or invalid PR policy configuration')
    settings = config.get('settings') or {}
    kind = config.get('type') or {}
    if not isinstance(settings, dict) or not isinstance(kind, dict):
        raise ValueError('Invalid PR policy settings or type')
    genre, status_name = settings.get('statusGenre') or '', settings.get('statusName') or ''
    display, type_name = settings.get('displayName') or '', kind.get('displayName') or ''
    if not all(isinstance(value, str) for value in (genre, status_name, display, type_name)):
        raise ValueError('Invalid PR policy name')
    return [display or '/'.join(filter(None, (genre, status_name))), status_name, type_name]


def _pr_policy_included(record, exclude):
    """Apply the same enabled-policy and name filters in PR status reports."""
    config = record.get('configuration')
    if not isinstance(config, dict):
        raise ValueError('Missing or invalid PR policy configuration')
    if config.get('isEnabled') is False or config.get('isDeleted'):
        return False
    return not any(fnmatch.fnmatchcase(value.casefold(), pattern.casefold())
                   for value in _pr_policy_names(record) if value for pattern in exclude)


def _pr_policy_entry(org, project, record):
    """One included evaluation for `dev pr policy --json`: name, status, whether it blocks, its build definition and
    run, and for a build policy whether its pass expired, whether a newer target merge exists (ADO still accepts
    that pass), and whether it needs a run. `blocksCompletion` is whether this evaluation stops ADO completing the
    PR: a blocking policy that isn't approved (or not applicable), or whose pass expired."""
    import pr_policies  # pylint: disable=import-outside-toplevel
    status = record.get('status')
    if not isinstance(status, str) or not status.strip():
        raise ValueError('Missing policy status')
    context = record.get('context') or {}
    build_id = context.get('buildId')
    definition_id = (record['configuration'].get('settings') or {}).get('buildDefinitionId')
    blocking = record['configuration'].get('isBlocking') is True
    expired = pr_policies.expired(record) if definition_id else None
    return {'name': next((name for name in _pr_policy_names(record) if name), None), 'status': status,
            'blocking': blocking,
            'url': f'https://dev.azure.com/{org}/{project}/_build/results?buildId={build_id}' if build_id else None,
            'definitionId': definition_id, 'buildId': build_id,
            'expired': expired, 'notCurrent': context.get('buildIsNotCurrent') is True if definition_id else None,
            'needsRun': pr_policies.needs_run(record) if definition_id else None,
            'blocksCompletion': blocking and (status not in ('approved', 'notApplicable') or expired is True)}


def _pr_policy_run_url(org, project, record, exclude):
    """Return an outstanding policy's Azure Pipelines run link, if it has a run."""
    if record.get('status') not in ('queued', 'running', 'rejected', 'broken'):
        return None
    build_id = (record.get('context') or {}).get('buildId')
    if not build_id or not _pr_policy_included(record, exclude):
        return None
    return f'https://dev.azure.com/{org}/{project}/_build/results?buildId={build_id}'


def _authenticated_ado_user(org_url):
    response = _ado_request('GET', f'{org_url}/_apis/connectionData?connectOptions=0&lastChangeId=-1&lastChangeId64=-1')
    user = response.get('authenticatedUser') if isinstance(response, dict) else None
    creator = user.get('id') if isinstance(user, dict) else None
    if not isinstance(creator, str) or not creator.strip() or creator == '00000000-0000-0000-0000-000000000000':
        raise ValueError('Could not identify the authenticated Azure DevOps user')
    return creator


def _pr_list_entry(project_url, record, creator):
    pr_id = record['pullRequestId']
    try:
        repo = record['repository']['name']
        project_id = record['repository']['project']['id']
        title, draft = record['title'], record['isDraft']
        source, target = record['sourceRefName'], record['targetRefName']
        author = record['createdBy']['id']
    except (KeyError, TypeError) as error:
        raise ValueError(f'Incomplete metadata for PR {pr_id}') from error
    if (not isinstance(pr_id, int) or pr_id < 1 or not isinstance(draft, bool)
            or not all(isinstance(value, str) and value.strip()
                       for value in (repo, project_id, title, source, target, author))):
        raise ValueError(f'Invalid metadata for PR {pr_id}')
    if record.get('status') != 'active' or creator.casefold() != author.casefold():
        raise ValueError(f'PR {pr_id} did not match the active-author query')
    return project_id, {
        'id': pr_id, 'repository': repo, 'title': title, 'draft': draft,
        'source': source, 'target': target,
        'url': f'{project_url}/_git/{urllib.parse.quote(repo, safe="")}/pullrequest/{pr_id}',
    }


def _pr_policy_summary(org, project_id, pr_id, exclude):
    counts = Counter()
    for record in _fetch_pr_policy_evaluations(org, project_id, pr_id):
        if _pr_policy_included(record, exclude):
            status = record.get('status')
            if not isinstance(status, str) or not status.strip():
                raise ValueError('Missing policy status')
            if status != 'notApplicable':
                counts[status] += 1
    return dict(sorted(counts.items()))


def _discover_authored_prs(org, project):
    org_url = f'https://dev.azure.com/{urllib.parse.quote(org, safe="")}'
    project_url = f'{org_url}/{urllib.parse.quote(project, safe="")}'
    creator = _authenticated_ado_user(org_url)
    records = _ado_list_pages(f'{project_url}/_apis/git/pullrequests', {
        'searchCriteria.creatorId': creator, 'searchCriteria.status': 'active', 'api-version': ADO_API_VERSION,
    }, 'pullRequestId')
    return [_pr_list_entry(project_url, record, creator) for record in records]


def cmd_pr_list(args):
    """List all active PRs by the authenticated user in one Azure DevOps project."""
    from dev_cli.dev import pipeline as pipelines  # pylint: disable=import-outside-toplevel
    try:
        org, project = pipelines.project(args, sys.modules[__name__])
        exclude = _pr_policy_exclusions()
        entries = _discover_authored_prs(org, project)
    except (OSError, ValueError) as error:
        emit_error(f'Incomplete PR discovery: {error}')
        return 1

    result = 0
    for project_id, entry in entries:
        try:
            entry['policies'] = _pr_policy_summary(org, project_id, entry['id'], exclude)
        except (OSError, ValueError) as error:
            emit_error(f"PR {entry['id']} policy summary unavailable: {error}")
            entry['policies'] = None
            result = 1
    if args.json:
        print(json.dumps([entry for _, entry in entries], indent=2))
    elif not entries:
        print('No active PRs authored by the authenticated user.')
    else:
        for _, entry in entries:
            state = 'draft' if entry['draft'] else 'active'
            policies = entry['policies']
            summary = 'unavailable' if policies is None else (
                ', '.join(f'{status}={count}' for status, count in policies.items()) or 'no evaluations')
            print(f"{entry['repository']} PR {entry['id']} [{state}] {entry['title']} - "
                  f"{entry['url']} | policies: {summary}")
    return result


def _pr_policy_queue_hold():
    """`pr.policyQueueHold`: build definition IDs or names that `--queue` runs only when selected exactly."""
    hold = (load_config().get('pr') or {}).get('policyQueueHold', [])
    if not isinstance(hold, list) or not all(
            (isinstance(item, int) and not isinstance(item, bool)) or (isinstance(item, str) and item.strip())
            for item in hold):
        raise ValueError("pr.policyQueueHold must be a list of build definition IDs or names")
    return {str(item).casefold() for item in hold}


def _pr_policy_queue_limits():
    """`pr.policyQueueLimit`: build definition ID to the most runs of it that may be active before `--queue` holds it,
    since every run past that slows them all (an exact selector doesn't override it)."""
    limits = (load_config().get('pr') or {}).get('policyQueueLimit', {})
    if not isinstance(limits, dict) or not all(
            str(key).isdigit() and isinstance(value, int) and not isinstance(value, bool) and value > 0
            for key, value in limits.items()):
        raise ValueError("pr.policyQueueLimit must map build definition IDs to a positive number of active runs")
    return {str(key): value for key, value in limits.items()}


def _active_runs(org, project_id, definition):
    """IDs of the queued and running builds of one definition, across all PRs and branches."""
    base = f'https://dev.azure.com/{urllib.parse.quote(org, safe="")}/{urllib.parse.quote(project_id, safe="")}'
    result = _ado_request('GET', f'{base}/_apis/build/builds?definitions={definition}'
                                 f'&statusFilter=inProgress,notStarted&$top=1000&api-version={ADO_API_VERSION}')
    if not isinstance(result, dict) or not isinstance(result.get('value'), list):
        raise OSError(f'unexpected builds response for definition {definition}')
    return [build.get('id') for build in result['value']]


def _queue_pr_policies(org, project, project_id, records, exclude, selectors):
    """Queue matching build evaluations; return 0, or 1 when any request failed or a capacity count couldn't be
    read."""
    import pr_policies  # pylint: disable=import-outside-toplevel
    hold, limits, active = _pr_policy_queue_hold(), _pr_policy_queue_limits(), {}
    exact = {selector.casefold() for selector in selectors}
    status, queued, held = 0, 0, 0
    for record in records:
        config = record['configuration']
        if (config.get('type') or {}).get('displayName') != 'Build' or not _pr_policy_included(record, exclude):
            continue
        definition = str((config.get('settings') or {}).get('buildDefinitionId', ''))
        # The type name ("Build") is shared by every build policy, so only display and status names select.
        display = [name for name in _pr_policy_names(record)[:2] if name]
        names = [name.casefold() for name in display]
        keys = {definition.casefold(), *names}
        if selectors and not any(selector.casefold() == definition or any(
                fnmatch.fnmatchcase(name, selector.casefold()) for name in names) for selector in selectors):
            continue
        label = f"{display[0] if display else 'Build'} (definition {definition})"
        # A bare --queue runs only blocking builds; optional ones run when a selector picks them.
        if not selectors and not config.get('isBlocking'):
            continue
        # A selector also refreshes a pass that ADO still accepts but that predates the current target.
        refresh = bool(selectors) and record.get('status') == 'approved' and \
            (record.get('context') or {}).get('buildIsNotCurrent') is True
        if not pr_policies.needs_run(record) and not refresh:
            if selectors:
                emit_skip(f"Current, still accepted, or running: {label}")
            continue
        if keys & hold and not keys & exact:
            emit_skip(f"Held: {label}; select it by definition ID to queue it")
            held += 1
            continue
        if definition in limits:
            try:
                active.setdefault(definition, _active_runs(org, project_id, definition))
            except (AdoError, OSError) as error:
                emit_error(f"Held: {label}; could not read active runs: {error}")
                status = 1
                continue
            runs = active[definition]
            if len(runs) >= limits[definition]:
                emit_skip(f"Held: {label}: {len(runs)} of {limits[definition]} concurrent runs active "
                          f"({', '.join(map(str, runs))}); queue again when one finishes")
                held += 1
                continue
        try:
            result = _ado_request('PATCH', f'https://dev.azure.com/{urllib.parse.quote(org, safe="")}/'
                                  f'{urllib.parse.quote(project_id, safe="")}/_apis/policy/evaluations/'
                                  f'{urllib.parse.quote(record["evaluationId"], safe="")}'
                                  f'?api-version={ADO_API_VERSION}-preview.1')
        except AdoError as error:
            emit_error(f"Queue request for {label} was rejected: {error}")
            status = 1
            continue
        except OSError as error:
            emit_error(f"Queue request for {label} failed; it may still have started: {error}")
            status = 1
            continue
        build_id = ((result or {}).get('context') or {}).get('buildId')
        queued += 1
        if definition in active:
            active[definition].append(build_id or 'new')
        print(f"Queued {label}: " + (f'https://dev.azure.com/{org}/{project}/_build/results?buildId={build_id}'
                                     if build_id else (result or {}).get('status', 'requested')))
    if not queued and not status and not held:
        print("No selected build policy needs a run.")
    return status


PR_POLICY_WAIT_SECONDS = 60
# A just-requeued evaluation reads queued before its build starts; past this, a queued policy with no build never ran.
PR_POLICY_START_GRACE_SECONDS = 300


def _wait_pr_policies(org, project, project_id, pr_id, records, exclude, timeout_minutes):
    """Poll until no blocking build policy is queued or running, then print the --json entries. Exit 0 when every
    blocking build policy passed at the current head, 1 when one failed or still needs a run, 2 on timeout. Reviewer
    and other non-build policies are printed but not awaited: they change only when someone acts."""
    started = time.monotonic()
    deadline = started + timeout_minutes * 60
    while True:
        entries = [_pr_policy_entry(org, project, record) for record in records if _pr_policy_included(record, exclude)]
        builds = [entry for entry in entries if entry['blocking'] and entry['definitionId']]
        now = time.monotonic()
        pending = [entry['name'] for entry in builds if entry['status'] == 'running' or (
            entry['status'] == 'queued' and (entry['buildId'] or now - started < PR_POLICY_START_GRACE_SECONDS))]
        remaining = deadline - now
        if not pending or remaining <= 0:
            break
        time.sleep(min(PR_POLICY_WAIT_SECONDS, remaining))
        records = _fetch_pr_policy_evaluations(org, project_id, pr_id)
    print(json.dumps(entries, indent=2))
    if pending:
        emit_error(f"Timed out after {timeout_minutes} min; still pending: {', '.join(pending)}")
        return 2
    failed = [entry['name'] for entry in builds if entry['status'] != 'approved' or entry['needsRun']]
    if failed:
        emit_error(f"Blocking build policies failed or need a run: {', '.join(failed)}")
        return 1
    return 0


def _pr_presence(org, project_id, pr_id, head, records=None):
    """Why the PR still needs its author's Proof of Presence for `head` (`pr_policies.presence_needed`), or None. It
    reads the policy evaluations unfiltered, since `pr.policyExclude` may hide this human gate from readiness views;
    an unreadable read is needed, not passed."""
    import pr_policies  # pylint: disable=import-outside-toplevel
    if records is None:
        try:
            records = _fetch_pr_policy_evaluations(org, project_id, pr_id)
        except (OSError, ValueError) as error:
            return f"couldn't read its policies: {error}"
    if not isinstance(records, list):
        return "couldn't read its policies"
    return pr_policies.presence_needed(records, head)


def _pr_page(org, project, repo, pr_id):
    return (f'https://dev.azure.com/{urllib.parse.quote(org)}/{urllib.parse.quote(project)}/_git/'
            f'{urllib.parse.quote(repo, safe="")}/pullrequest/{pr_id}')


def cmd_pr_policy(args):
    """Print links to pending or failed PR policy runs, or with --json every included evaluation.

    ``--queue [SELECTOR ...]`` queues included build policies that need a run, selected by build definition ID or
    name glob; ``pr.policyQueueHold`` entries run only when a selector names them exactly. ``--wait`` blocks until the
    blocking build policies finish, then prints the --json entries. A blocking Proof of Presence policy shows even when
    ``pr.policyExclude`` names it: only the author can clear it, and a line says so when it hasn't passed for the head.
    """
    wait = getattr(args, 'wait', False)
    if getattr(args, 'queue', None) is not None and (args.json or wait):
        emit_error("--queue is a separate mode from --json and --wait")
        return 1
    if getattr(args, 'timeout', None) is not None and (not wait or args.timeout <= 0):
        emit_error("--timeout needs --wait and a positive number of minutes")
        return 1
    target = _require_pr(args)
    if not target:
        return 1
    org, project, repo, pr_id = target
    pr = getattr(args, 'resolved_pr', None) or _fetch_pr(org, project, repo, pr_id)
    project_id = (((pr or {}).get('repository') or {}).get('project') or {}).get('id')
    if not project_id:
        emit_error(f"Failed to fetch project details for PR !{pr_id}")
        return 1
    try:
        import pr_policies  # pylint: disable=import-outside-toplevel
        exclude = _pr_policy_exclusions()
        records = _fetch_pr_policy_evaluations(org, project_id, pr_id)
        if getattr(args, 'queue', None) is not None:
            return _queue_pr_policies(org, project, project_id, records, exclude, args.queue)
        if wait:
            return _wait_pr_policies(org, project, project_id, pr_id, records, exclude, args.timeout or 120)
        if args.json:
            output = json.dumps([_pr_policy_entry(org, project, record) for record in records
                                 if _pr_policy_included(record, exclude) or pr_policies.is_presence(record)], indent=2)
        else:
            lines = list(dict.fromkeys(filter(None, (
                _pr_policy_run_url(org, project, record, exclude) for record in records))))
            head = ((pr or {}).get('lastMergeSourceCommit') or {}).get('commitId')
            if missing := _pr_presence(org, project_id, pr_id, head, records):
                lines.append(f'Proof of presence needed ({missing}): {_pr_page(org, project, repo, pr_id)}')
            output = '\n'.join(lines)
    except (OSError, ValueError) as error:
        emit_error(f"Cannot read PR policies: {error}")
        return 1
    if output:
        print(output)
    return 0


PR_HISTORY_KINDS = {'IsDraftUpdate', 'AutoCompleteUpdate', 'StatusUpdate', 'ReviewersUpdate'}


def _pr_history(threads):
    """The PR's state changes from its system threads, oldest first: publishing or drafting, auto-complete, status,
    and reviewer changes, each with its time and ADO's own text ("<display name> set auto-complete"). ADO names the
    account, so an action a teammate took through it reads as that account's."""
    history = []
    for thread in threads:
        kind = ((thread.get('properties') or {}).get('CodeReviewThreadType') or {}).get('$value')
        comments = thread.get('comments') or [{}]
        if kind in PR_HISTORY_KINDS and not thread.get('isDeleted'):
            history.append({'time': thread.get('publishedDate'), 'kind': kind,
                            'text': ' '.join(str(comments[0].get('content') or '').split())})
    return sorted(history, key=lambda item: item['time'] or '')


PR_VOTES = {10: 'approved', 5: 'approved with suggestions', 0: 'no vote', -5: 'waiting for author', -10: 'rejected'}


def _pr_show_entry(org, project, pr, labels):
    """The `dev pr show` fields of an ADO pull request and its tag names; ValueError when an identifying field is
    missing."""
    try:
        pr_id, repo = pr['pullRequestId'], pr['repository']['name']
        entry = {'id': pr_id, 'repository': repo, 'title': pr['title'], 'status': pr['status'],
                 'draft': pr['isDraft'], 'source': pr['sourceRefName'], 'target': pr['targetRefName']}
    except (KeyError, TypeError) as error:
        raise ValueError('incomplete PR metadata') from error

    def commit(key):
        return (pr.get(key) or {}).get('commitId')

    entry.update(
        sourceCommit=commit('lastMergeSourceCommit'), targetCommit=commit('lastMergeTargetCommit'),
        mergeCommit=commit('lastMergeCommit'), mergeStatus=pr.get('mergeStatus'),
        author=(pr.get('createdBy') or {}).get('displayName'), created=pr.get('creationDate'),
        closed=pr.get('closedDate'), autoComplete=bool(pr.get('autoCompleteSetBy')),
        labels=sorted(labels),
        reviewers=[{'name': reviewer.get('displayName'), 'required': bool(reviewer.get('isRequired')),
                    'vote': PR_VOTES.get(reviewer.get('vote'), str(reviewer.get('vote')))}
                   for reviewer in pr.get('reviewers') or []],
        workItems=[int(ref['id']) for ref in pr.get('workItemRefs') or []],
        url=f'https://dev.azure.com/{org}/{project}/_git/{urllib.parse.quote(repo, safe="")}/pullrequest/{pr_id}')
    return entry


def _print_pr_show(entry):
    def short(sha):
        return sha[:8] if sha else '?'
    state = 'draft' if entry['draft'] and entry['status'] == 'active' else entry['status']
    merge = f"merge {entry['mergeStatus'] or 'not computed'}"
    if entry['mergeCommit']:
        merge += f" ({short(entry['mergeCommit'])})"
    print(f"PR {entry['id']} [{state}] {entry['title']}")
    print(f"  {entry['repository']}: {entry['source']} @ {short(entry['sourceCommit'])} -> "
          f"{entry['target']} @ {short(entry['targetCommit'])}")
    print(f"  {merge}; auto-complete {'on' if entry['autoComplete'] else 'off'}")
    print(f"  labels: {', '.join(entry['labels']) or '-'}")
    print(f"  work items: {', '.join(str(item) for item in entry['workItems']) or '-'}")
    reviewers = '; '.join(f"{reviewer['name']} ({reviewer['vote']}{', required' if reviewer['required'] else ''})"
                          for reviewer in entry['reviewers'])
    print(f"  reviewers: {reviewers or '-'}")
    if entry.get('history') is None:
        print('  history: unknown (could not read the PR threads)')
    else:
        print(f"  history:{'' if entry['history'] else ' -'}")
        for item in entry['history']:
            print(f"    {(item['time'] or '?')[:16].replace('T', ' ')}Z  {item['text']}")
    print(f"  {entry['url']}")


def pr_link(pr_id):
    """`[PR <id> <title>](<url>)` for one PR, with its repository and URL resolved from ADO; None if it can't be."""
    lookup = argparse.Namespace(id=pr_id, resolved_pr=None)
    ctx = _resolve_pr_context(lookup)
    if not ctx:
        return None
    org, project, repo = ctx[:3]
    url = (f'https://dev.azure.com/{urllib.parse.quote(org)}/{urllib.parse.quote(project)}/_git/'
           f'{urllib.parse.quote(repo, safe="")}/pullrequest/{pr_id}')
    label = re.sub(r'([][])', r'\\\1', f"PR {pr_id} {(lookup.resolved_pr or {}).get('title', '')}".rstrip())
    return f'[{label}]({url})'


def cmd_pr_link(args):
    """Print a Markdown link for each PR, with its repository and URL resolved from ADO, never typed by hand."""
    ids = list(dict.fromkeys([*([args.id] if args.id else []), *(args.ids or [])]))
    if not ids:
        emit_error("Give --id or --ids")
        return 1
    status = 0
    for pr_id in ids:
        link = pr_link(pr_id)
        if link is None:
            status = 1
            continue
        print(link)
    return status


REVIEW_KEYS = {'reviewers': list, 'verdict': str, 'risk': str, 'summary': str, 'change': str, 'why': str,
               'risks': list, 'comments': list}
REVIEW_COMMENT_KEYS = {'label': str, 'file': str, 'line': int, 'text': str}
REVIEW_WIDTH = 100


def _review_input(path):
    """The reviewers' structured review, validated: every section present and nonempty, nothing unknown."""
    try:
        review = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as error:
        raise ValueError(f'cannot read review input {path}: {error}') from error
    if not isinstance(review, dict):
        raise ValueError('review input must be a JSON object')
    unknown, missing = review.keys() - REVIEW_KEYS.keys(), REVIEW_KEYS.keys() - review.keys()
    if unknown or missing:
        raise ValueError(f"review input has unknown {sorted(unknown)} or missing {sorted(missing)} sections")
    for key, kind in REVIEW_KEYS.items():
        value = review[key]
        if not isinstance(value, kind) or (key != 'comments' and not value):
            raise ValueError(f'review section {key} must be a nonempty {kind.__name__}')
        if kind is list and key != 'comments' and not all(isinstance(entry, str) and entry.strip() for entry in value):
            raise ValueError(f'review section {key} must list nonempty strings')
    if review['risk'] not in ('Low', 'Medium', 'High'):
        raise ValueError('review risk must be Low, Medium or High')
    for key in ('summary', 'verdict', 'change'):
        if '\n' in review[key].strip():
            raise ValueError(f'review {key} must be one line: the doc opens with what the PR does, the verdict and '
                             'why, and what must change')
    for number, comment in enumerate(review['comments'], 1):
        if not isinstance(comment, dict) or comment.keys() != REVIEW_COMMENT_KEYS.keys() or not all(
                isinstance(comment[key], kind) and (comment[key] if kind is str else comment[key] > 0)
                for key, kind in REVIEW_COMMENT_KEYS.items()):
            raise ValueError(f'review comment {number} needs a nonempty label, file and text, and a positive line')
    return review


def _wrap(text, indent='', first=None):
    """Paragraphs wrapped for Markdown: blank lines separate paragraphs; `first` prefixes the first line."""
    out = []
    for paragraph in re.split(r'\n\s*\n', text.strip()):
        # A Markdown link's text stays on one line, so wrapping never splits it.
        joined = re.sub(r'\[[^]\n]*\]\([^)\s]*\)', lambda link: link[0].replace(' ', '\0'), ' '.join(paragraph.split()))
        lines = textwrap.wrap(joined, REVIEW_WIDTH, initial_indent=first or indent, subsequent_indent=indent,
                              break_long_words=False, break_on_hyphens=False)
        out.append('\n'.join(lines).replace('\0', ' '))
        first = None
    return f'\n{indent.rstrip()}\n'.join(out)


def _review_markdown(pr_id, link, pr, repo, review):
    def cell(value):
        return value.replace('|', '\\|')

    branches = ' → '.join(f"`{ref.removeprefix('refs/heads/')}`" for ref in (pr['sourceRefName'], pr['targetRefName']))
    lines = [f'# Review: PR {pr_id}', '', link, '', f"- **What it does:** {review['summary'].strip()}",
             f"- **Verdict:** {review['verdict'].strip()}", f"- **What must change:** {review['change'].strip()}",
             '', '| | |', '| --- | --- |',
             f"| Author | {cell((pr.get('createdBy') or {}).get('displayName') or 'unknown')} |",
             f'| Repository | {cell(repo)}, {branches} |',
             f"| Head | `{((pr.get('lastMergeSourceCommit') or {}).get('commitId') or 'unknown')[:10]}` |",
             f"| Reviewers | {cell(', '.join(review['reviewers']))} |", f"| Risk | **{review['risk']}** |",
             '', "## Why it's needed", '', _wrap(review['why']),
             '', '## Risk', '']
    lines += [_wrap(risk, '  ', '- ') for risk in review['risks']]
    lines += ['', '## Proposed comments', '']
    for number, comment in enumerate(review['comments'], 1):
        lines += [f"{number}. {comment['label'].strip()}, `{comment['file'].strip()}:{comment['line']}`:", '',
                  _wrap(comment['text'], '   > '), '']
    if not review['comments']:
        lines += ['None.', '']
    lines.append('Nothing has been posted or voted.')
    return '\n'.join(lines) + '\n'


REVIEW_REF = re.compile(r'(?<![\w/])[\w./-]+\.\w{1,8}:\d+\b')


def _review_warnings(review):
    """Readability misses in a review: a paragraph over 3 wrapped lines, or a file:line reference outside the
    proposed comments."""
    found = []
    parts = [('why', review['why']), *((f'risk {n}', risk) for n, risk in enumerate(review['risks'], 1)),
             *((f'comment {n}', comment['text']) for n, comment in enumerate(review['comments'], 1))]
    for name, text in parts:
        longest = max((len(textwrap.wrap(' '.join(paragraph.split()), REVIEW_WIDTH))
                       for paragraph in re.split(r'\n\s*\n', text.strip())), default=0)
        if longest > 3:
            found.append(f'{name} has a {longest}-line paragraph; keep each to about 3 lines')
    for name in ('summary', 'verdict', 'change', 'why', *(f'risk {n}' for n in range(1, len(review['risks']) + 1))):
        text = review[name] if name in review else review['risks'][int(name.split()[1]) - 1]
        if REVIEW_REF.search(text):
            found.append(f'{name} names {REVIEW_REF.search(text)[0]}; keep file:line references in the proposed '
                         'comments')
    return found


def cmd_pr_review_doc(args):
    """Write a formatted local review of a PR from the reviewers' JSON; nothing is posted to the PR."""
    try:
        review = _review_input(args.input)
    except ValueError as error:
        emit_error(f'Review not written: {error}')
        return 1
    folder = (load_config().get('pr') or {}).get('reviewDir')
    out = Path(args.out) if args.out else Path(expand_config_path(folder)) / f'{args.id}.md' if folder else None
    if out is None:
        emit_error('Review not written: give --out, or set pr.reviewDir in dev_config.json')
        return 1
    lookup = argparse.Namespace(id=args.id, resolved_pr=None)
    ctx = _resolve_pr_context(lookup)
    pr = lookup.resolved_pr
    if not ctx or not isinstance(pr, dict) or not pr.get('sourceRefName') or not pr.get('targetRefName'):
        emit_error(f'Review not written: cannot read PR {args.id}')
        return 1
    org, project, repo = ctx[:3]
    url = (f'https://dev.azure.com/{urllib.parse.quote(org)}/{urllib.parse.quote(project)}/_git/'
           f'{urllib.parse.quote(repo, safe="")}/pullrequest/{args.id}')
    label = re.sub(r'([][])', r'\\\1', f"PR {args.id} {pr.get('title', '')}".rstrip())
    text = _review_markdown(args.id, f'[{label}]({url})', pr, repo, review)
    out.parent.mkdir(parents=True, exist_ok=True)
    draft = out.with_name(f'.{out.stem}.draft.md')
    draft.write_text(text, encoding='utf-8', newline='\n')
    with redirect_stdout(sys.stderr):
        lint = md.cmd_md(argparse.Namespace(paths=[str(draft)], config=None))
    if lint == 1:
        draft.unlink()
        emit_error('Review not written: the generated Markdown fails lint (above)')
        return 1
    draft.replace(out)
    for warning in _review_warnings(review):
        emit_warn(f'Review readability: {warning}')
    if lint:
        emit_warn(f'Wrote {out}, but it was not linted (no offline markdownlint)')
    else:
        print(f'Wrote {out}')
    return 0


def _worktree_pr(url, branch):
    """The PR whose source is `branch` in the ADO repository at `url`: its active one, else its newest, as
    {id, status, source}; None when it has none or `url` isn't an ADO repository. Raises ValueError or OSError when
    ADO can't be read."""
    remote = _parse_ado_remote(url)
    if not remote:
        return None
    org, project, repo = remote
    query = urllib.parse.urlencode({'searchCriteria.sourceRefName': f'refs/heads/{branch}',
                                    'searchCriteria.status': 'all', '$top': 20, 'api-version': ADO_API_VERSION})
    try:
        data = _ado_request('GET', f'https://dev.azure.com/{org}/{project}/_apis/git/repositories/'
                                   f'{urllib.parse.quote(repo, safe="")}/pullrequests?{query}')
    except AdoError as error:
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
    remote = _parse_ado_remote(url)
    if not remote:
        return None
    org, project, repo = remote
    try:
        _ado_request('GET', f'https://dev.azure.com/{org}/{project}/_apis/git/repositories/'
                            f'{urllib.parse.quote(repo, safe="")}/commits/{sha}?api-version={ADO_API_VERSION}')
    except AdoError as error:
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
    import worktrees  # pylint: disable=import-outside-toplevel
    config = load_config()
    base = Path(get_base_path(config))
    root = Path(args.root) if args.root else base / '_wt'
    temp = Path(args.temp) if args.temp else base / 'temp'
    if not root.is_dir():
        emit_error(f'No worktree folder at {root}')
        return 1
    try:
        tracking = _tracking_text(config)
    except (OSError, ValueError) as error:
        emit_warn(f'Tracked work unknown, so nothing is removed for lack of it: {error}')
        tracking = None
    try:
        sessions = [row['path'] for row in app_bridge.list_sessions(app_bridge.github_command()) if row.get('path')]
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        emit_warn(f'App sessions unknown, so nothing is removed for lack of them: {error}')
        sessions = None
    get_ado_token()
    items = worktrees.survey(root, _worktree_pr, tracking, sessions, _worktree_commit)
    entries = worktrees.temp_survey(temp, tracking) if temp.is_dir() else []
    if args.json:
        print(json.dumps({'worktrees': items, 'temp': entries}, indent=1))
    else:
        for item in items:
            print(worktrees.describe(item))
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
            result = worktrees.remove(item)
            print(f"{item['name']}: {result}")
            failed += result.startswith('not removed')
        for item in (item for item in entries if item['verdict'] == 'delete'):
            result = worktrees.delete_temp(item)
            print(f"temp/{item['name']}: {result}")
            failed += result.startswith('not deleted')
    if args.archive:
        folder, rows = base / '_archive' / f'{datetime.now():%Y-%m-%d}', []
        for item, into, name in ([(item, folder, item['name']) for item in items] +
                                 [(item, folder / 'temp', f"temp/{item['name']}") for item in entries]):
            if item['verdict'] != 'archive':
                continue
            result = worktrees.archive(item, into)
            print(f'{name}: {result}')
            failed += result.startswith('not archived')
            if result == 'archived':
                rows.append((name, item.get('branch') or 'none', item['why'],
                             'git worktree move' if item.get('main') else 'plain move'))
        if rows:
            worktrees.record(folder, rows)
            print(f"Recorded {len(rows)} in {folder / 'README.md'}")
    return 1 if failed else 0


def _pr_roll(org, repo, pr):
    """([(PR ID, title)], [(sha, subject)]) a roll PR brings in (`pr_rolls`), or None when `pr` moves no pinned ref
    that `pr.rolls` configures for `repo`. Raises ValueError or OSError when it can't tell."""
    import pr_rolls  # pylint: disable=import-outside-toplevel
    entries = pr_rolls.configured((load_config().get('pr') or {}).get('rolls'), repo)
    if not entries:
        return None
    project = ((pr.get('repository') or {}).get('project') or {}).get('name')
    sides = {'target': (pr.get('lastMergeTargetCommit') or {}).get('commitId'),
             'source': (pr.get('lastMergeSourceCommit') or {}).get('commitId')}
    if not project or not all(sides.values()):
        raise ValueError('the PR has no merge commits to compare yet')
    base = (f'https://dev.azure.com/{org}/{urllib.parse.quote(project)}/_apis/git/repositories/'
            f'{urllib.parse.quote(repo, safe="")}')

    def read_file(path, side):
        query = urllib.parse.urlencode({'path': '/' + path.lstrip('/'), 'versionDescriptor.version': sides[side],
                                        'versionDescriptor.versionType': 'commit', 'includeContent': 'true',
                                        '$format': 'json', 'api-version': ADO_API_VERSION})
        try:
            item = _ado_request('GET', f'{base}/items?{query}')
        except AdoError as error:
            if error.code == 404:
                return None
            raise
        return item.get('content') if isinstance(item, dict) else None

    found = pr_rolls.detect(entries, read_file)
    if not found:
        return None
    entry, old, new = found
    pin_project, pin_repo = (urllib.parse.quote(part, safe='') for part in entry['pins'].split('/', 1))
    pinned = f'https://dev.azure.com/{org}/{pin_project}/_apis/git'
    query = urllib.parse.urlencode({'searchCriteria.itemVersion.version': old, 'searchCriteria.itemVersion.versionType':
                                    'commit', 'searchCriteria.compareVersion.version': new,
                                    'searchCriteria.compareVersion.versionType': 'commit', '$top': 2000,
                                    'api-version': ADO_API_VERSION})
    data = _ado_request('GET', f'{pinned}/repositories/{pin_repo}/commits?{query}')
    if not isinstance(data, dict) or not isinstance(data.get('value'), list):
        raise ValueError('unexpected commits response')

    def title_of(pr_id):
        found = _ado_request('GET', f'{pinned}/pullrequests/{pr_id}?api-version={ADO_API_VERSION}')
        return found.get('title', '?') if isinstance(found, dict) else '?'

    return pr_rolls.brought_in([(commit['commitId'], commit.get('comment', '')) for commit in reversed(data['value'])],
                               title_of)


def _roll_warned(target, description, pr=None):
    """Warn when a roll PR's description doesn't list every PR it brings in, or when it can't tell. `target` is
    (org, project, repo, PR ID); the PR is read only when `pr.rolls` configures its repository."""
    import pr_rolls  # pylint: disable=import-outside-toplevel
    org, project, repo, pr_id = target
    try:
        if not pr_rolls.configured((load_config().get('pr') or {}).get('rolls'), repo):
            return
        pr = pr or _fetch_pr(org, project, urllib.parse.quote(repo, safe=''), pr_id)
        if not isinstance(pr, dict):
            raise ValueError(f'cannot read PR {pr_id}')
        roll = _pr_roll(org, repo, pr)
    except (OSError, ValueError) as error:
        print(f"{Colors.YELLOW}[!]{Colors.NC} Description: could not tell whether this PR is a roll: {error}")
        return
    if roll and (absent := pr_rolls.missing(description, roll[0])):
        print(f"{Colors.YELLOW}[!]{Colors.NC} Description: this roll brings in {len(roll[0])} PRs, and "
              f"{len(absent)} aren't listed in a fenced block (first: {absent[0]}); `dev pr roll --id "
              f"{pr.get('pullRequestId')}` prints the block")


def cmd_pr_roll(args):
    """Print the fenced list of PRs a roll PR brings in, for its description."""
    import pr_rolls  # pylint: disable=import-outside-toplevel
    target = _require_pr(args)
    if not target:
        return 1
    org, project, repo, pr_id = target
    pr = _fetch_pr(org, project, urllib.parse.quote(repo, safe=''), pr_id)
    if not isinstance(pr, dict):
        emit_error(f"Failed to fetch PR !{pr_id}")
        return 1
    try:
        roll = _pr_roll(org, repo, pr)
    except (OSError, ValueError) as error:
        emit_error(f"Cannot read PR !{pr_id}'s roll: {error}")
        return 1
    if roll is None:
        print(f"PR !{pr_id} moves no pinned ref that pr.rolls configures; it is not a roll")
        return 0
    print(pr_rolls.block(*roll))
    return 0


def cmd_pr_show(args):
    """Print one PR's live state: status, draft, refs and revisions, merge, reviewers, labels, work items, and the
    history of who published it, set auto-complete, changed its status, or changed its reviewers."""
    target = _require_pr(args)
    if not target:
        return 1
    org, project, repo, pr_id = target
    base = (f'https://dev.azure.com/{org}/{project}/_apis/git/repositories/{urllib.parse.quote(repo, safe="")}'
            f'/pullrequests/{pr_id}')
    try:
        pr = _ado_request('GET', f'{base}?includeWorkItemRefs=true&api-version={ADO_API_VERSION}')
        if not isinstance(pr, dict) or pr.get('pullRequestId') != int(pr_id):
            raise ValueError('unexpected PR response')
        entry = _pr_show_entry(org, project, pr, _pr_tag_names(f'{base}/labels?api-version={ADO_API_VERSION}'))
    except (OSError, ValueError) as error:
        emit_error(f"Cannot read PR !{pr_id}: {error}")
        return 1
    try:
        threads = _fetch_pr_threads(org, project, urllib.parse.quote(repo, safe=''), pr_id)
    except (OSError, ValueError):
        threads = None
    entry['history'] = None if threads is None else _pr_history(threads)
    if args.json:
        print(json.dumps(entry, indent=2))
    else:
        _print_pr_show(entry)
    return 0


def _pr_tag_names(url):
    data = _ado_get_json(url, timeout=30)
    if not isinstance(data, dict) or not isinstance(data.get('value'), list):
        raise ValueError("Failed to fetch PR tags")
    if not all(isinstance(tag, dict) and isinstance(tag.get('name'), str)
               for tag in data['value']):
        raise ValueError("Invalid PR tag response")
    return {tag['name'] for tag in data['value']}


def _delete_pr_tag(url):
    _ado_request('DELETE', url)


def cmd_pr_tag(args):
    """List tags or add/remove named tags, optionally requiring a current tag."""
    for value in (args.add, args.remove, args.expect):
        if value is not None and not value.strip():
            emit_error("PR tag names must not be blank")
            return 1
    if args.add and args.add == args.remove:
        emit_error("Cannot add and remove the same PR tag")
        return 1
    target = _require_pr(args)
    if not target:
        return 1
    org, project, repo, pr_id = target
    base = (f'https://dev.azure.com/{org}/{project}/_apis/git/repositories/{repo}'
            f'/pullrequests/{pr_id}/labels')
    url = f'{base}?api-version={ADO_API_VERSION}'
    try:
        names = _pr_tag_names(url)
        if args.expect and args.expect not in names:
            raise ValueError(f"Expected PR tag {args.expect!r} is missing; no changes made")
        expected_names = names | ({args.add} if args.add else set())
        if args.add and args.add not in names:
            if not _ado_post_json(url, {'name': args.add}):
                raise ValueError(f"Failed to add PR tag {args.add!r}")
        if args.remove and args.remove in names:
            # Recheck after adding: a user may have stopped the workflow meanwhile.
            if args.expect and _pr_tag_names(url) != expected_names:
                raise ValueError("PR tags changed; stopping")
            label = urllib.parse.quote(args.remove, safe='')
            _delete_pr_tag(f'{base}/{label}?api-version={ADO_API_VERSION}')
        expected_names.discard(args.remove)
        if args.add or args.remove:
            names = _pr_tag_names(url)
            if (args.add and args.add not in names) or (args.remove and args.remove in names):
                raise ValueError("PR tag update could not be verified; re-read tags before retrying")
            if args.expect and names != expected_names:
                raise ValueError("PR tags changed; stopping")
    except (OSError, ValueError) as error:
        emit_error(f"Cannot update/read PR tags: {error}")
        return 1
    if args.json:
        print(json.dumps(sorted(names)))
    else:
        print(f"PR !{pr_id} tags: {', '.join(sorted(names)) or '(none)'}")
    return 0


# Every comment posted via `dev pr comments` is stamped with this marker so it is
# clearly attributable to the automated code-review agent rather than a human.
BOT_COMMENT_PREFIX = 'Code-review-bot:'


def _apply_bot_prefix(content):
    """Prepend BOT_COMMENT_PREFIX to a comment body unless already present."""
    content = (content or '').strip()
    if content.startswith(BOT_COMMENT_PREFIX):
        return content
    return f'{BOT_COMMENT_PREFIX}\n{content}'


def _ado_post_json(url, body, timeout=30):
    """POST a JSON body to an ADO REST endpoint. Returns the parsed response, or None (with an error printed) when
    there is no token or ADO rejects it. Network errors and timeouts propagate, since the POST may have taken effect.
    """
    try:
        return _ado_request('POST', url, body, timeout=timeout)
    except AdoError as error:
        emit_error(str(error))
        return None


def _ado_patch_json(url, body, timeout=30):
    """PATCH a JSON body to an ADO REST endpoint. Returns the parsed response, or None (with an error printed) when
    there is no token or ADO rejects it. Network errors and timeouts propagate, since the PATCH may have taken effect.
    """
    try:
        return _ado_request('PATCH', url, body, timeout=timeout)
    except AdoError as error:
        emit_error(str(error))
        return None


def _post_pr_thread_reply(org, project, repo, pr_id, thread_id, parent_id, content):
    """Reply to an existing PR thread. Returns the created comment or None."""
    base = f'https://dev.azure.com/{org}/{project}/_apis/git/repositories'
    url = f'{base}/{repo}/pullrequests/{pr_id}/threads/{thread_id}/comments?api-version={ADO_API_VERSION}'
    return _ado_post_json(url, {
        'parentCommentId': parent_id,
        'content': content,
        'commentType': 1,
    })


def _post_pr_thread_new(org, project, repo, pr_id, content, file_path=None, line=None):
    """Create a new PR thread. Anchors to file_path/line when given, else PR-level.
    Returns the created thread or None."""
    base = f'https://dev.azure.com/{org}/{project}/_apis/git/repositories'
    url = f'{base}/{repo}/pullrequests/{pr_id}/threads?api-version={ADO_API_VERSION}'
    body = {
        'comments': [{'parentCommentId': 0, 'content': content, 'commentType': 1}],
        'status': 1,
    }
    if file_path:
        if not file_path.startswith('/'):
            file_path = '/' + file_path
        thread_context = {'filePath': file_path}
        if line:
            thread_context['rightFileStart'] = {'line': line, 'offset': 1}
            thread_context['rightFileEnd'] = {'line': line, 'offset': 1}
        body['threadContext'] = thread_context
    return _ado_post_json(url, body)


def _set_pr_thread_status(org, project, repo, pr_id, thread_id, status='fixed'):
    """Set a PR thread's status (e.g. 'fixed', 'closed'). Returns updated thread or None."""
    base = f'https://dev.azure.com/{org}/{project}/_apis/git/repositories'
    url = f'{base}/{repo}/pullrequests/{pr_id}/threads/{thread_id}?api-version={ADO_API_VERSION}'
    return _ado_patch_json(url, {'status': status})


def _find_local_repo_path(org, project, repo):
    """Find the local clone path for an ADO repo from config. Returns path or None."""
    try:
        config = load_config()
        base_path = get_base_path(config)
        for entry in config.get('repos', []):
            parsed = _parse_ado_remote(entry.get('remoteUrl', ''))
            if parsed == (org, project, repo):
                return os.path.join(base_path, entry['path'])
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return None


def _git_out(repo, *cmd_args, env=None, binary=False):
    """A Git command's stdout (stripped text, or raw bytes); a failure raises ValueError with its stderr."""
    result = subprocess.run(['git', '--no-pager', '-C', str(repo), *cmd_args], capture_output=True, env=env,
                            check=False)
    if result.returncode:
        raise ValueError(f"git {' '.join(cmd_args[:2])} failed: {result.stderr.decode('utf-8', 'replace').strip()}")
    return result.stdout if binary else result.stdout.decode('utf-8', 'replace').strip()


def _push_state(repo, branch):
    """The outgoing change if the worktree were pushed to origin's `branch`: the published tip (`base`), HEAD, the
    tree it would commit with everything added (`tree`, untracked files included), whether anything is uncommitted,
    whether it rewrites history (HEAD doesn't contain the published tip), the outgoing commits, and the stat and diff
    from base to tree. A rewrite must be committed first, so its commit can be pinned; otherwise ValueError."""
    _git_out(repo, 'fetch', '--quiet', 'origin', f'+refs/heads/{branch}:refs/remotes/origin/{branch}')
    base = _git_out(repo, 'rev-parse', f'refs/remotes/origin/{branch}^{{commit}}')
    head = _git_out(repo, 'rev-parse', 'HEAD^{commit}')
    rewrite = bool(subprocess.run(['git', '-C', str(repo), 'merge-base', '--is-ancestor', base, head],
                                  capture_output=True, check=False).returncode)
    if rewrite and _git_out(repo, 'status', '--porcelain'):
        raise ValueError(f'HEAD {head[:10]} rewrites the published history; commit the whole rewrite before '
                         'reviewing it')
    import tempfile  # pylint: disable=import-outside-toplevel
    with tempfile.TemporaryDirectory() as folder:
        index = {**os.environ, 'GIT_INDEX_FILE': str(Path(folder) / 'index')}
        _git_out(repo, 'read-tree', 'HEAD', env=index)
        _git_out(repo, 'add', '--all', env=index)
        tree = _git_out(repo, 'write-tree', env=index)
    return {'base': base, 'head': head, 'tree': tree, 'rewrite': rewrite,
            'dirty': bool(_git_out(repo, 'status', '--porcelain')),
            'commits': _git_out(repo, 'log', '--format=%h %s', f'{base}..{head}').splitlines(),
            'stat': _git_out(repo, 'diff', '--stat', base, tree),
            'diff': _git_out(repo, 'diff', '--no-ext-diff', '--binary', base, tree, binary=True).decode(
                'utf-8', 'replace')}


def _push_pin(state):
    """The pin a reviewer approves: `<published tip>..<tree>`, or for a rewrite `<published tip>..<commit>:<tree>`,
    so a fast-forward approval can never authorize replacing published history."""
    if state['rewrite']:
        return f"{state['base']}..{state['head']}:{state['tree']}"
    return f"{state['base']}..{state['tree']}"


def _parse_pin(pin):
    """(base, rewritten commit or None, tree) from a pin, or None when it isn't one."""
    match = re.fullmatch(r'([0-9a-f]{40})\.\.(?:([0-9a-f]{40}):)?([0-9a-f]{40})', pin or '')
    return match.groups() if match else None


def _push_problem(repo, branch, pin):
    """Why HEAD may not be pushed under an approved `pin` (see `_push_pin`), or None."""
    parsed = _parse_pin(pin)
    if not parsed:
        return 'the pin must be the one dev pr push-review printed: <base>..<tree>, or <base>..<commit>:<tree>'
    base, commit, tree = parsed
    try:
        if _git_out(repo, 'status', '--porcelain'):
            return 'the worktree has uncommitted changes; commit exactly the reviewed change first'
        state = _push_state(repo, branch)
    except ValueError as error:
        return str(error)
    if state['base'] != base:
        return f"the published branch moved to {state['base'][:10]} since the review at {base[:10]}; review again"
    if state['tree'] != tree:
        return f"HEAD's tree {state['tree'][:10]} differs from the approved {tree[:10]}; review again"
    if state['rewrite'] and not commit:
        return ('HEAD rewrites the published history, which this fast-forward approval does not cover; review the '
                'rewrite')
    if commit and state['head'] != commit:
        return f"HEAD {state['head'][:10]} is not the approved rewrite {commit[:10]}; review again"
    return None


def _push_command(branch, pin):
    """The git push arguments for an approved pin: a normal push, or for a rewrite pin a push leased on the
    reviewed published tip, so it replaces history only if the branch is still where the review saw it."""
    base, commit, _ = _parse_pin(pin)
    lease = [f'--force-with-lease=refs/heads/{branch}:{base}'] if commit else []
    return ['push', *lease, 'origin', f'HEAD:refs/heads/{branch}']


def _push_target(args):
    """(org, project, repo name, PR, worktree, source branch), after checking the worktree is on the PR's source
    branch and pushes to the PR's repository. Raises ValueError otherwise."""
    lookup = argparse.Namespace(id=args.id, resolved_pr=None)
    ctx = _resolve_pr_context(lookup)
    pr = lookup.resolved_pr
    if not ctx or not isinstance(pr, dict):
        raise ValueError(f'cannot read PR {args.id}')
    org, project, name, branch = ctx[:4]
    repo = Path(args.repo or '.')
    remote = _parse_ado_remote(_git_out(repo, 'remote', 'get-url', 'origin'))
    if not remote or [part.casefold() for part in remote] != [part.casefold() for part in (org, project, name)]:
        raise ValueError(f"{repo} pushes to {'/'.join(remote) if remote else 'an unknown remote'}, not the PR's "
                         f'{org}/{project}/{name}')
    current = _git_out(repo, 'branch', '--show-current')
    if current != branch:
        raise ValueError(f"{repo} is on {current or 'a detached HEAD'}, not the PR's source branch {branch}")
    return org, project, name, pr, repo, branch


REWRITE_NOTE = (' It replaces the published history only through this pin, and only if the branch is still at the '
                'published tip above.')


def _push_review_markdown(pr_id, link, pr, name, state):
    pin = _push_pin(state)
    branches = ' → '.join(f"`{ref.removeprefix('refs/heads/')}`" for ref in (pr['sourceRefName'], pr['targetRefName']))
    pending = (f"{len(state['commits'])} commit(s)" + (', plus uncommitted changes' if state['dirty'] else '')
               if state['commits'] else 'uncommitted changes only')
    commit = (f"commit {state['head'][:10]}" if state['commits'] and not state['dirty']
              else 'commit after review (uncommitted changes)')
    if state['rewrite']:
        commit += ', rewrites history'
        tip = (f"`{state['base'][:10]}`, **rewrites history**: the published commits are replaced by the ones below, "
               'not added to')
    else:
        tip = f"`{state['base'][:10]}`, fast-forwards"
    lines = [f"- [ ] {team_user.name()} approves: push to PR {pr_id}, pin {state['base'][:10]}.."
             f"{state['tree'][:10]}, {commit}",
             '', f'# Push review: PR {pr_id}', '', link, '', '| | |', '| --- | --- |',
             f'| Repository | {name}, {branches} |', f"| State | {'draft' if pr.get('isDraft') else 'published'} |",
             f'| Published tip | {tip} |', f'| Pushes | {pending} |',
             f"| Reviewed tree | `{state['tree'][:10]}` |", '', '## Outgoing commits', '']
    lines += [f'- {commit}' for commit in state['commits']] or ['None yet: commit the whole reviewed change.']
    lines += ['', '## Inventory', '', '```text', state['stat'] or '(no changes)', '```', '', '## Diff', '',
              '````diff', state['diff'].rstrip('\n'), '````', '', '## Approve and push', '', f'Pin: `{pin}`', '',
              'After approval, commit exactly this change if any of it is uncommitted (`git add --all`), then:', '',
              '```text', f'dev pr push --id {pr_id} --pin {pin}', '```', '',
              'The push refuses if the published branch moved, the committed tree differs from this review, or the '
              'worktree is not clean.' + REWRITE_NOTE * state['rewrite']]
    return '\n'.join(lines) + '\n'


def cmd_pr_push_review(args):
    """Write the push-review document for a PR's outgoing change: link, base check, commits, inventory, diff, pin."""
    try:
        org, project, name, pr, repo, branch = _push_target(args)
        state = _push_state(repo, branch)
    except ValueError as error:
        emit_error(f'Push review not written: {error}')
        return 1
    if not state['rewrite'] and state['tree'] == _git_out(repo, 'rev-parse', f"{state['base']}^{{tree}}"):
        emit_skip(f'Nothing to push: the worktree matches the published tip {state["base"][:10]}')
        return 0
    folder = (load_config().get('pr') or {}).get('reviewDir')
    out = Path(args.out) if args.out else Path(expand_config_path(folder)) / f'{args.id}-push.md' if folder else None
    if out is None:
        emit_error('Push review not written: give --out, or set pr.reviewDir in dev_config.json')
        return 1
    url = (f'https://dev.azure.com/{urllib.parse.quote(org)}/{urllib.parse.quote(project)}/_git/'
           f'{urllib.parse.quote(name, safe="")}/pullrequest/{args.id}')
    label = re.sub(r'([][])', r'\\\1', f"PR {args.id} {pr.get('title', '')}".rstrip())
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(_push_review_markdown(args.id, f'[{label}]({url})', pr, name, state), encoding='utf-8',
                   newline='\n')
    emit_ok(f'Wrote {out}')
    print(f'pin {_push_pin(state)}')
    return 0


def cmd_pr_push(args):
    """Push HEAD to the PR's source branch only when it is exactly the approved review, then read the head back."""
    try:
        org, project, name, _, repo, branch = _push_target(args)
    except ValueError as error:
        emit_error(f'Not pushed: {error}')
        return 1
    problem = _push_problem(repo, branch, args.pin)
    if problem:
        emit_error(f'Not pushed: {problem}')
        return 1
    head = _git_out(repo, 'rev-parse', 'HEAD')
    result = subprocess.run(['git', '-C', str(repo), *_push_command(branch, args.pin)],
                            capture_output=True, text=True, check=False)
    if result.returncode:
        emit_error(f'Push failed: {result.stderr.strip()}')
        return 1
    seen = None
    for _ in range(12):
        pr = _fetch_pr(org, project, urllib.parse.quote(name, safe=''), args.id)
        seen = ((pr or {}).get('lastMergeSourceCommit') or {}).get('commitId')
        if seen == head:
            emit_ok(f'Pushed {head[:10]} to {branch}; PR {args.id} reads it back as its head')
            project_id = (((pr or {}).get('repository') or {}).get('project') or {}).get('id')
            if missing := _pr_presence(org, project_id, args.id, head) if project_id else "couldn't read the PR":
                page = _pr_page(org, project, name, args.id)
                emit_warn(f'Pushed; Proof of presence still needed ({missing}): {page}')
            return 0
        time.sleep(5)
    emit_warn(f"Pushed {head[:10]} to {branch}, but PR {args.id} still reads head {(seen or 'unknown')[:10]}")
    return 1


def _read_pr_git(repo_path, *cmd_args):
    """Return the status and stripped stdout of a no-pager Git read for PR commands."""
    result = subprocess.run(
        ['git', '--no-pager', '-C', repo_path] + list(cmd_args),
        capture_output=True, text=True)
    return result.returncode, result.stdout.strip()


def _resolve_pr_context(args):
    """Resolve repo path, branch, ADO remote, and find existing PR.

    If args.id is provided, fetches the PR directly by ID (repo/branch not needed).
    Returns (org, project, repo, branch, pr_id, az_cmd, git) or prints error and
    returns None.
    """
    az_cmd = shutil.which('az') or 'az'

    if getattr(args, 'id', None):
        pr_id = args.id
        token = get_ado_token()
        if not token:
            emit_error("Failed to get ADO token")
            return None

        projects_to_try = []
        try:
            for entry in load_config().get('repos', []):
                parsed = _parse_ado_remote(entry.get('remoteUrl', ''))
                if parsed and parsed[:2] not in projects_to_try:
                    projects_to_try.append(parsed[:2])
        except (OSError, json.JSONDecodeError):
            pass

        for org, project in projects_to_try:
            pr = _ado_get_json(f'https://dev.azure.com/{org}/{project}/_apis/git/pullrequests/'
                               f'{pr_id}?api-version={ADO_API_VERSION}')
            if pr:
                repo = pr['repository']['name']
                branch = pr['sourceRefName'].replace('refs/heads/', '')
                # Stash the fetched PR so callers (e.g. cmd_pr_diff) can reuse it
                # instead of issuing a second identical GET.
                args.resolved_pr = pr
                return org, project, repo, branch, pr_id, az_cmd, None

        emit_error(f"PR !{pr_id} not found in known projects")
        return None

    repo_path = args.repo or '.'
    git = partial(_read_pr_git, repo_path)

    branch = args.branch
    if not branch:
        rc, branch = git('branch', '--show-current')
        if rc != 0 or not branch:
            emit_error("Not on a branch")
            return None

    rc, remote_url = git('remote', 'get-url', 'origin')
    if rc != 0 or not remote_url:
        emit_error("No origin remote found")
        return None

    parsed = _parse_ado_remote(remote_url)
    if not parsed:
        emit_error(f"Could not parse ADO remote: {remote_url}")
        return None
    org, project, repo = parsed

    az_cmd = shutil.which('az') or 'az'

    list_result = subprocess.run(
        [az_cmd, 'repos', 'pr', 'list',
         '--org', f'https://dev.azure.com/{org}',
         '--project', project,
         '--repository', repo,
         '--source-branch', branch,
         '--status', 'active',
         '--output', 'json'],
        capture_output=True, text=True)

    pr_id = None
    if list_result.returncode == 0 and list_result.stdout.strip():
        try:
            prs = json.loads(list_result.stdout)
            if prs:
                pr_id = prs[0].get('pullRequestId', prs[0].get('codeReviewId'))
        except (json.JSONDecodeError, KeyError):
            pass

    return org, project, repo, branch, pr_id, az_cmd, git


def _require_pr(args):
    """The (org, project, repo, pr_id) of the PR a command acts on, or None after reporting why."""
    ctx = _resolve_pr_context(args)
    if not ctx:
        return None
    org, project, repo, _, pr_id, _, _ = ctx
    if not pr_id:
        emit_error("No active PR found for this branch")
        return None
    return org, project, repo, pr_id


def _read_description_source(path):
    """Read a PR description from ``path`` (``-`` means stdin).

    Returns the text on success, or ``None`` after printing an error.
    """
    if path == '-':
        return sys.stdin.read()
    try:
        return Path(path).read_text(encoding='utf-8')
    except OSError as e:
        emit_error(f"Failed to read {path}: {e}")
        return None


def _parse_bool_arg(value):
    """Parse a string into a boolean for argparse flags that accept ``--flag [true|false]``."""
    if isinstance(value, bool):
        return value
    if value is None:
        return True
    lv = str(value).strip().lower()
    if lv in ('true', 't', 'yes', 'y', '1'):
        return True
    if lv in ('false', 'f', 'no', 'n', '0'):
        return False
    raise argparse.ArgumentTypeError(
        f"expected a boolean value (true/false), got: {value!r}")


def _create_stacked_pr(args, ctx, description):
    """Create and verify an ADO PR with an explicit native base PR."""
    org, project, repo, branch, pr_id, _, _ = ctx
    base_id = args.base_pr
    if base_id <= 0:
        emit_error("--base-pr must be a positive PR ID")
        return 1
    parent = _fetch_pr(org, project, repo, base_id, api_version=ADO_STACK_PR_API_VERSION)
    if not isinstance(parent, dict) or parent.get('status') not in ('active', 'completed'):
        emit_error(f"Base PR !{base_id} is unavailable or abandoned in this repository")
        return 1
    target = parent.get('targetRefName')
    if not isinstance(target, str) or not target.startswith('refs/heads/'):
        emit_error(f"Base PR !{base_id} has no valid target branch")
        return 1
    if pr_id:
        existing = _fetch_pr(org, project, repo, pr_id, api_version=ADO_STACK_PR_API_VERSION)
        if (not existing or existing.get('basePullRequestId') != base_id
                or existing.get('targetRefName') != target):
            emit_error(f"PR !{pr_id} already exists without the requested native base !{base_id}; "
                       "existing PRs are not relinked or replaced automatically")
            return 1
        print(f"PR already exists: https://dev.azure.com/{org}/{project}/_git/{repo}/pullrequest/{pr_id}")
        return 0

    title = args.title
    source = branch if branch.startswith('refs/heads/') else f'refs/heads/{branch}'
    is_draft = getattr(args, 'draft', True)
    body = {
        'sourceRefName': source,
        'targetRefName': target,
        'basePullRequestId': base_id,
        'title': title,
        'description': description,
        'isDraft': is_draft,
    }
    url = f'https://dev.azure.com/{org}/{project}/_apis/git/repositories/{repo}/pullrequests'
    created = _ado_post_json(
        f'{url}?supportsIterations=true&api-version={ADO_STACK_PR_API_VERSION}', body)
    if not isinstance(created, dict) or not created.get('pullRequestId'):
        emit_error("Failed to create native stacked PR; inspect existing PRs before retrying")
        return 1
    created_id = created['pullRequestId']
    pr_url = f'https://dev.azure.com/{org}/{project}/_git/{repo}/pullrequest/{created_id}'
    verified = _fetch_pr(org, project, repo, created_id, api_version=ADO_STACK_PR_API_VERSION)
    expected = {
        'basePullRequestId': base_id, 'sourceRefName': source,
        'targetRefName': target, 'isDraft': is_draft,
    }
    if not isinstance(verified, dict) or any(verified.get(key) != value for key, value in expected.items()):
        emit_error(f"Created {pr_url}, but native stack verification failed; inspect it before retrying")
        return 1
    _remember_description(org, project, repo, created_id, description)
    print(f"Created {'draft' if is_draft else 'active'} native stacked PR: {pr_url} (base !{base_id})")
    return 0


def cmd_pr_stack(args):
    """Show the server-native ADO stack containing a pull request."""
    ctx = _resolve_pr_context(args)
    if not ctx:
        return 1
    org, project, repo, _, pr_id, _, _ = ctx
    if not pr_id:
        emit_error("No active PR found; use --id to select a PR")
        return 1
    url = (f'https://dev.azure.com/{org}/{project}/_apis/git/repositories/{repo}'
           f'/pullrequests/{pr_id}/stack?api-version={ADO_STACK_API_VERSION}')
    stack = _ado_get_json(url)
    if (not isinstance(stack, dict) or not isinstance(stack.get('entries'), list)
            or not all(isinstance(entry, dict) and entry.get('pullRequestId') for entry in stack['entries'])
            or (stack['entries'] and not stack.get('stackId'))):
        emit_error(f"Failed to read the native ADO stack for PR !{pr_id}")
        return 1
    if getattr(args, 'json', False):
        print(json.dumps(stack, indent=2))
        return 0
    if not stack['entries']:
        print(f"PR !{pr_id} is not in a native ADO stack")
        return 0
    print(f"ADO PR stack {stack['stackId']}")
    for index, entry in enumerate(stack['entries'], 1):
        entry_id = entry['pullRequestId']
        state = 'draft' if entry.get('isDraft') else entry.get('status', 'unknown')
        print(f"{index}. {entry.get('title', '')} ({state}) - "
              f"https://dev.azure.com/{org}/{project}/_git/{repo}/pullrequest/{entry_id}")
    return 0


def cmd_pr_create(args):
    """Create an ADO pull request from the current branch.

    Creates a draft PR by default. Pass ``--draft false`` to create as active.
    """
    description = ''
    if args.description_file:
        description = _read_description_source(args.description_file)
        if description is None:
            return 1

    ctx = _resolve_pr_context(args)
    if not ctx:
        return 1
    org, project, repo, branch, pr_id, az_cmd, git = ctx
    description = _with_ado_pr_mentions(description, org, project)
    if not args.title:
        _, args.title = git('log', '-1', '--format=%s')
    if _refuse_teammate_names(args.title, description, branch) or _description_refused(description):
        return 1
    _title_warned(args.title)

    if getattr(args, 'base_pr', None) is not None:
        return _create_stacked_pr(args, ctx, description)

    if pr_id:
        pr_url = f'https://dev.azure.com/{org}/{project}/_git/pullrequest/{pr_id}'
        print(f"{Colors.YELLOW}[!]{Colors.NC} PR already exists: !{pr_id} {pr_url}")
        return 0

    rc, default_branch = git('rev-parse', '--abbrev-ref', 'origin/HEAD')
    if rc != 0 or not default_branch:
        default_branch = 'origin/master'
    target = default_branch.replace('origin/', '', 1)

    title = args.title

    is_draft = getattr(args, 'draft', True)
    cmd = [
        az_cmd, 'repos', 'pr', 'create',
        '--org', f'https://dev.azure.com/{org}',
        '--project', project,
        '--repository', repo,
        '--source-branch', branch,
        '--target-branch', target,
        '--title', title,
        '--draft', 'true' if is_draft else 'false',
        '--output', 'table',
    ]
    label = 'draft' if is_draft else 'active'
    print(f"{Colors.CYAN}[>]{Colors.NC} Creating {label} PR: {branch} → {target}")
    with _description_as_file_arg(description) as desc_arg:
        if desc_arg:
            cmd += desc_arg
        returncode = subprocess.run(cmd).returncode
    if returncode == 0:
        created = _resolve_pr_context(args)
        if created and created[4]:
            _remember_description(org, project, repo, created[4], description, title)
    return returncode


def _print_pr_description(org, project, repo, pr_id):
    """Fetch and print the current PR description."""
    pr = _fetch_pr(org, project, repo, pr_id)
    if not pr:
        emit_error(f"Failed to fetch PR !{pr_id}")
        return 1
    desc = pr.get('description', '')
    if desc:
        print(desc)
    else:
        print(f"{Colors.YELLOW}[!]{Colors.NC} PR !{pr_id} has no description")
    return 0


def _own_policy_run(org, project, repo, pr_id, pr=None):
    """`own_run(build_id)` for `pr_descriptions.problems`: whether a build is one of the PR's own policy runs, from
    its policy evaluations or the build's pull-request trigger on the PR's merge ref; None when it can't be read. The
    PR is read only when a `Test run:` line asks."""
    builds = None

    def own(build_id):
        nonlocal builds, pr
        try:
            if builds is None:
                pr = pr if isinstance(pr, dict) else _fetch_pr(org, project, repo, pr_id)
                project_id = pr['repository']['project']['id']
                builds = {(item.get('context') or {}).get('buildId')
                          for item in _fetch_pr_policy_evaluations(org, project_id, pr_id)}
            if build_id in builds:
                return True
            build = _ado_request('GET', f'https://dev.azure.com/{org}/{project}/_apis/build/builds/{build_id}'
                                        f'?api-version={ADO_API_VERSION}')
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return (isinstance(build, dict) and build.get('reason') == 'pullRequest'
                and build.get('sourceBranch') == f'refs/pull/{pr_id}/merge')
    return own


def _description_refused(description, own_run=None, names=False):
    """Print the description's rule problems (`pr_descriptions.problems`, and with `names` the teammate-names guard)
    and return True when one of them refuses it."""
    import pr_descriptions  # pylint: disable=import-outside-toplevel
    refusals, warnings = pr_descriptions.problems(description, own_run)
    if names and (found := _named_teammates(description, _teammate_names())):
        refusals.append(f"it names teammates ({', '.join(found)})")
    for warning in warnings:
        print(f"{Colors.YELLOW}[!]{Colors.NC} Description: {warning}")
    for refusal in refusals:
        emit_error(f"Description: {refusal}")
    return bool(refusals)


def _title_warned(title):
    """Print the title's warnings (`pr_descriptions.title_warnings`); a title is never refused."""
    import pr_descriptions  # pylint: disable=import-outside-toplevel
    for warning in pr_descriptions.title_warnings(title):
        print(f"{Colors.YELLOW}[!]{Colors.NC} Title: {warning}")


def _remember_pending(org, pr_id, description, title=None):
    """Record the description (and title) about to be written, so the team's check counts it as the tooling's own
    while the write is in flight."""
    import pr_descriptions  # pylint: disable=import-outside-toplevel
    try:
        pr_descriptions.remember(org, pr_id, description, pending=True, title=title)
    except (OSError, ValueError) as error:
        print(f"{Colors.YELLOW}[!]{Colors.NC} Could not record the description about to be written: {error}")


def _remember_description(org, project, repo, pr_id, written, title=None):  # pylint: disable=too-many-arguments
    """Record the PR's description and title after the tooling wrote one, as ADO stored them when they can be read
    back, so the team's check can tell a later edit made outside the tooling. Returns the PR read back, or None."""
    import pr_descriptions  # pylint: disable=import-outside-toplevel
    pr = _fetch_pr(org, project, repo, pr_id)
    read = isinstance(pr, dict)
    try:
        pr_descriptions.remember(org, pr_id, (pr.get('description') or '') if read else written,
                                 title=pr.get('title') if read else title)
    except (OSError, ValueError) as error:
        print(f"{Colors.YELLOW}[!]{Colors.NC} Could not record the description written to !{pr_id}: {error}")
    return pr if isinstance(pr, dict) else None


def _record_reviewed(org, project, repo, pr_id, prints):  # pylint: disable=too-many-arguments
    """Record the live description and title a reviewer reviewed after an edit outside the tooling, each named by
    the start of its fingerprint as the team's check prints it, as the tooling's own, so the check flags only later
    edits. Refuses, recording nothing, when one matches neither: the text changed after the review."""
    import pr_descriptions  # pylint: disable=import-outside-toplevel
    pr = _fetch_pr(org, project, repo, pr_id)
    if not isinstance(pr, dict):
        emit_error(f"Failed to fetch PR !{pr_id}")
        return 1
    live = {'description': pr.get('description') or '', 'title': pr.get('title') or ''}
    named = {part: pr_descriptions.fingerprint(text) for part, text in live.items()}
    prints = [value.lower() for value in prints]
    stale = [value for value in prints if len(value) < 8 or not any(full.startswith(value) for full in named.values())]
    if stale:
        emit_error(f"!{pr_id}: {', '.join(stale)} matches neither its live description nor its title, so it changed "
                   'after the review; review the live text again')
        return 1
    chosen = {part: live[part] for part, full in named.items() if any(full.startswith(value) for value in prints)}
    try:
        pr_descriptions.reviewed(org, pr_id, **chosen)
    except (OSError, ValueError) as error:
        emit_error(f"Could not record the reviewed text of !{pr_id}: {error}")
        return 1
    print(f"{Colors.GREEN}[OK]{Colors.NC} Recorded the reviewed {' and '.join(chosen)} of !{pr_id}; the team's "
          'check flags only later edits')
    return 0


def cmd_pr_desc(args):
    """Show, check, or update the description of an existing PR."""
    target = _require_pr(args)
    if not target:
        return 1
    org, project, repo, pr_id = target
    description = '\n'.join(args.description or [])

    if getattr(args, 'reviewed', None):
        return _record_reviewed(org, project, repo, pr_id, args.reviewed)

    if getattr(args, 'check', False):
        pr = _fetch_pr(org, project, repo, pr_id)
        if not isinstance(pr, dict):
            emit_error(f"Failed to fetch PR !{pr_id}")
            return 1
        text = _ado_pr_mentions(description, org, project)[0] if description else pr.get('description') or ''
        _title_warned(getattr(args, 'title', None) or pr.get('title') or '')
        _roll_warned(target, text, pr)
        if _description_refused(text, _own_policy_run(org, project, repo, pr_id, pr), names=True):
            return 1
        print(f"{Colors.GREEN}[OK]{Colors.NC} Description of !{pr_id} follows the checked rules")
        return 0

    title = getattr(args, 'title', None)
    if not description and not title:
        return _print_pr_description(org, project, repo, pr_id)

    if description:
        description = _with_ado_pr_mentions(description, org, project)
    if _refuse_teammate_names(description, title or ''):
        return 1
    if description and _description_refused(description, _own_policy_run(org, project, repo, pr_id)):
        return 1
    if title:
        _title_warned(title)
    if description:
        _roll_warned(target, description)
    current = description or (_fetch_pr(org, project, repo, pr_id) or {}).get('description') or ''
    _remember_pending(org, pr_id, current, title)
    az_cmd = shutil.which('az') or 'az'
    with _description_as_file_arg(description) as desc_arg:
        result = subprocess.run([
            az_cmd, 'repos', 'pr', 'update',
            '--org', f'https://dev.azure.com/{org}',
            '--id', str(pr_id),
            *(desc_arg if description else []),
            *(['--title', title] if title else []),
            '--output', 'none',
        ])
    if result.returncode != 0:
        return result.returncode

    _remember_description(org, project, repo, pr_id, current, title)
    return _print_pr_description(org, project, repo, pr_id)


_ADO_PR_URL = re.compile(
    r'https://(?:[^/@\s]+@)?(?:dev\.azure\.com/(?P<org>[^/\s]+)|(?P<vs_org>[^./\s]+)\.visualstudio\.com'
    r'(?:/DefaultCollection)?)/(?P<project>[^/\s]+)/_git/(?:[^/\s]+/)?pullrequest/(?P<id>\d+)/?',
    re.IGNORECASE)
_MARKDOWN_CODE = re.compile(r'(```.*?```|`[^`\n]*`)', re.DOTALL)
_LINK = re.compile(r'\[(?P<label>[^\]\n]*)\]\(\s*(?P<target>https://[^\s)]+)\s*\)'
                   r'|<(?P<auto>https://[^\s>]+)>'
                   r'|(?<!=["\'])(?P<bare>https://[^\s<>()\[\]`"\']+)')


def _ado_pr_mentions(text, org, project):
    """Rewrite links to PRs in ``org``/``project`` as ADO's native ``!<id>`` mention.

    Only a plain PR page link is rewritten; deep links (a query, fragment, or deeper path such as
    ``?_a=files&path=...``), other projects, HTML attribute values, inline code, and fenced code blocks
    are left as written.
    Returns ``(text, count)``.
    """
    count = 0

    def pr_id(url):
        m = _ADO_PR_URL.fullmatch(url)
        if not m:
            return None
        same_org = (m['org'] or m['vs_org']).lower() == org.lower()
        same_project = urllib.parse.unquote(m['project']).lower() == urllib.parse.unquote(project).lower()
        return m['id'] if same_org and same_project else None

    def mention(match):
        nonlocal count
        url = match['target'] or match['auto'] or match['bare']
        trail = ''
        if match['bare']:
            trail = url[len(url.rstrip('.,;:!?')):]
            url = url[:len(url) - len(trail)]
        number = pr_id(url)
        if number is None:
            return match[0]
        count += 1
        label = (match['label'] or '').strip()
        if label and not re.search(rf'(?<!\d){number}(?!\d)', label):
            return f'{label} (!{number})'
        return f'!{number}{trail}'

    parts = _MARKDOWN_CODE.split(text)
    parts[::2] = [_LINK.sub(mention, part) for part in parts[::2]]
    return ''.join(parts), count


def _with_ado_pr_mentions(description, org, project):
    """Apply ``_ado_pr_mentions`` and say how many links it rewrote."""
    description, count = _ado_pr_mentions(description, org, project)
    if count:
        print(f"{Colors.CYAN}[i]{Colors.NC} Rewrote {count} PR link(s) as !<id> mentions")
    return description


@contextmanager
def _description_as_file_arg(description):
    """Yield ``['--description', '@<tmpfile>']`` with ``description`` written
    to a tmp file, cleaning up on exit. Yields ``[]`` if description is empty.

    ``az repos pr update/create --description "<string>"`` drops newlines when
    the string is passed inline through subprocess on Windows. Azure CLI's
    ``@<file>`` argument-from-file syntax sidesteps that — the file content is
    read as-is, preserving newlines.
    """
    if not description:
        yield []
        return
    import tempfile
    tf = tempfile.NamedTemporaryFile(
        mode='wb', suffix='.md', delete=False)
    try:
        tf.write(description.encode('utf-8'))
        tf.close()
        yield ['--description', f'@{tf.name}']
    finally:
        try:
            os.unlink(tf.name)
        except OSError:
            pass


def cmd_pr_diff(args):
    """Show the PR diff as ADO would — merge-base diff against target branch."""
    ctx = _resolve_pr_context(args)
    if not ctx:
        return 1
    org, project, repo, branch, pr_id, _az_cmd, git_fn = ctx

    repo_path = getattr(args, 'repo', None) or '.'

    # When --id is used without --repo, resolve the local clone from config
    if git_fn is None and not getattr(args, 'repo', None):
        repo_path = _find_local_repo_path(org, project, repo) or repo_path

    # Determine target branch from PR API or fall back to default
    target = None
    if pr_id:
        # Reuse the PR object already fetched by _resolve_pr_context when present.
        pr_data = getattr(args, 'resolved_pr', None) or _fetch_pr(org, project, repo, pr_id)
        if pr_data:
            target = pr_data.get('targetRefName', '').replace('refs/heads/', '')

    if not target:
        rc, default_branch = _read_pr_git(repo_path, 'rev-parse', '--abbrev-ref', 'origin/HEAD')
        if rc != 0 or not default_branch:
            default_branch = 'origin/master'
        target = default_branch.replace('origin/', '', 1)

    # When resolved via --id (no local git helper), diff remote refs;
    # otherwise diff HEAD against the target (includes unpushed commits).
    use_head = git_fn is not None
    fetch_refs = [target]
    if not use_head:
        fetch_refs.append(branch)

    ref_names = ', '.join(f'origin/{r}' for r in fetch_refs)
    print(f"{Colors.CYAN}[>]{Colors.NC} Fetching {ref_names}...")
    for ref in fetch_refs:
        subprocess.run(['git', '-C', repo_path, 'fetch', 'origin', ref],
                       capture_output=True)

    source_ref = 'HEAD' if use_head else f'origin/{branch}'
    extra = args.diff_args or []
    if extra and extra[0] == '--':
        extra = extra[1:]
    if getattr(args, 'stat', False):
        extra.append('--stat')
    if getattr(args, 'name_only', False):
        extra.append('--name-only')

    print(f"{Colors.CYAN}[>]{Colors.NC} {branch} vs origin/{target} (merge-base)")
    diff_cmd = ['git', '-C', repo_path, 'diff',
                f'origin/{target}...{source_ref}'] + extra
    return subprocess.run(diff_cmd).returncode


def _teammate_names():
    """Private roster names (the `ai.team` keys) that never appear in public text, minus `ai.publicNameExempt`."""
    ai_config = load_config().get('ai') or {}
    exempt = {name.casefold() for name in ai_config.get('publicNameExempt') or []}
    return sorted(name.casefold() for name in ai_config.get('team') or {} if name.casefold() not in exempt)


def _named_teammates(text, names):
    """Roster names in text as whole names: not inside another word, though `<name>_id` and `'\\t<name>'` count."""
    return sorted(name for name in names if re.search(
        rf'(?:(?<![a-z])|(?<=\\[nrt])){re.escape(name)}(?![a-z])', text or '', re.IGNORECASE))


def _refuse_teammate_names(*texts):
    """Report and return True when public text names a teammate from the private roster."""
    found = _named_teammates('\n'.join(text or '' for text in texts), _teammate_names())
    if found:
        emit_error(f"Not sent: the text names teammates ({', '.join(found)}); "
                   "write 'the author', 'review' or 'I' instead")
    return bool(found)


def _post_pr_comment(org, project, repo, pr_id, args, message):
    """Post a PR comment (reply or new thread), optionally resolving the thread.

    Returns process exit code.
    """
    reply_to = getattr(args, 'reply', None)
    file_path = getattr(args, 'file', None)
    line = getattr(args, 'line', None)
    resolve = getattr(args, 'resolve', False)

    if reply_to and (file_path or line):
        emit_error("--reply cannot be combined with --file/--line")
        return 1
    if line and not file_path:
        emit_error("--line requires --file")
        return 1
    if resolve and not reply_to and not message:
        emit_error("--resolve requires a message or --reply <threadId>")
        return 1
    if _refuse_teammate_names(message):
        return 1

    if message:
        content = _apply_bot_prefix(message)
        if reply_to:
            parent = getattr(args, 'parent', 1) or 1
            result = _post_pr_thread_reply(org, project, repo, pr_id, reply_to, parent, content)
            if not result:
                msg = f"Failed to reply to thread {reply_to} on PR !{pr_id}"
                emit_error(f"{msg}")
                return 1
            print(f"{Colors.GREEN}[+]{Colors.NC} Replied to thread {reply_to} on PR !{pr_id} "
                  f"{Colors.GREY}(comment #{result.get('id')}){Colors.NC}")
        else:
            result = _post_pr_thread_new(org, project, repo, pr_id, content, file_path, line)
            if not result:
                emit_error(f"Failed to create thread on PR !{pr_id}")
                return 1
            loc = f"{file_path}:{line}" if (file_path and line) else (file_path or '(PR-level)')
            print(f"{Colors.GREEN}[+]{Colors.NC} Created thread {result.get('id')} on PR !{pr_id} "
                  f"{Colors.GREY}({loc}){Colors.NC}")
            reply_to = result.get('id')

    if resolve:
        if not _set_pr_thread_status(org, project, repo, pr_id, reply_to, 'fixed'):
            emit_error(f"Failed to resolve thread {reply_to} on PR !{pr_id}")
            return 1
        print(f"{Colors.GREEN}[+]{Colors.NC} Resolved thread {reply_to} on PR !{pr_id} "
              f"{Colors.GREY}(status: fixed){Colors.NC}")
    return 0


PR_RESOLVED_THREAD_STATUSES = {'fixed', 'wontFix', 'closed', 'byDesign'}
PR_COMMENT_HISTORY_LIMIT = 1000


def _visible_pr_comment_threads(threads, active_only=False):
    for thread in threads:
        if thread.get('isDeleted') or 'CodeReviewThreadType' in (thread.get('properties') or {}):
            continue
        if active_only and thread.get('status') in PR_RESOLVED_THREAD_STATUSES:
            continue
        comments = [comment for comment in (thread.get('comments') or [])
                    if not comment.get('isDeleted')]
        if comments:
            yield thread, comments


def _pr_comment_hash(thread, comment):
    payload = {
        'thread': {key: value for key, value in thread.items() if key != 'comments'},
        'comment': comment,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _pr_thread_anchor(thread):
    """Return ``(filePath, line)`` for a file-anchored thread, or ``(None, None)`` for a PR-level one."""
    context = thread.get('threadContext') or {}
    file_path = context.get('filePath')
    if not file_path:
        return None, None
    anchor = context.get('rightFileStart') or context.get('leftFileStart') or {}
    return file_path, anchor.get('line')


def _pr_comment_threads_json(threads, active_only):
    """Visible review threads as JSON rows; each comment's ``hash`` matches ``--hash``."""
    rows = []
    for thread, comments in _visible_pr_comment_threads(threads, active_only):
        file_path, line = _pr_thread_anchor(thread)
        status = thread.get('status') or 'open'
        rows.append({
            'id': thread.get('id'),
            'status': status,
            'resolved': status in PR_RESOLVED_THREAD_STATUSES,
            'file': file_path,
            'line': line,
            'comments': [{
                'id': comment.get('id'),
                'parentId': comment.get('parentCommentId') or None,
                'author': (comment.get('author') or {}).get('displayName'),
                'published': comment.get('publishedDate'),
                'type': comment.get('commentType', 'text'),
                'content': comment.get('content') or '',
                'hash': _pr_comment_hash(thread, comment),
            } for comment in comments],
        })
    return rows


def _pr_comment_hash_rows(threads):
    hashes = []
    for thread, comments in _visible_pr_comment_threads(threads, active_only=True):
        if thread.get('id') is None or any(comment.get('id') is None for comment in comments):
            raise ValueError("Cannot hash PR comments without thread and comment IDs")
        hashes.extend((thread['id'], comment['id'], _pr_comment_hash(thread, comment))
                      for comment in comments)
    return sorted(hashes)


def _pr_comment_history_path(ctx):
    identity = json.dumps([*ctx[:3], ctx[4]], separators=(',', ':'))
    key = hashlib.sha256(identity.encode('utf-8')).hexdigest()
    return DEV_TEMP_DIR / 'pr-comment-history' / f'{key}.json'


@contextmanager
def _lock_pr_comment_history(path):
    with path.with_suffix('.lock').open('a+b') as stream:
        if sys.platform == 'win32':
            try:
                import msvcrt
            except ImportError as error:
                raise OSError("Windows file locking is unavailable") from error
            if stream.tell() == 0:
                stream.write(b'\0')
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            try:
                import fcntl
            except ImportError as error:
                raise OSError("POSIX file locking is unavailable") from error
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if sys.platform == 'win32':
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _read_pr_comment_history(path):
    if not path.exists():
        return []
    snapshots = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(snapshots, list) or any(
            not isinstance(snapshot, dict)
            or not isinstance(snapshot.get('timestamp'), str)
            or not isinstance(snapshot.get('commit'), str)
            or not isinstance(snapshot.get('hashes'), dict)
            for snapshot in snapshots):
        raise ValueError(f"Invalid comment history: {path.name}")
    return snapshots


def _record_pr_comment_snapshot(ctx, args, hashes):
    import tempfile

    org, project, repo, _, pr_id, _, _ = ctx
    pr = getattr(args, 'resolved_pr', None) or _fetch_pr(org, project, repo, pr_id)
    commit = ((pr or {}).get('lastMergeSourceCommit') or {}).get('commitId')
    if not commit:
        raise ValueError("Failed to read the PR source commit for comment history")
    timestamp = datetime.now(timezone.utc)
    snapshot = {
        'timestamp': timestamp.isoformat(),
        'commit': commit,
        'sessionId': os.environ.get('COPILOT_AGENT_SESSION_ID') or None,
        'hashes': {f'{thread_id}/{comment_id}': digest for thread_id, comment_id, digest in hashes},
    }
    path = _pr_comment_history_path(ctx)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _lock_pr_comment_history(path):
        snapshots = [*_read_pr_comment_history(path), snapshot][-PR_COMMENT_HISTORY_LIMIT:]
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                    mode='w', encoding='utf-8', dir=path.parent, delete=False, suffix='.tmp') as stream:
                temporary = Path(stream.name)
                json.dump(snapshots, stream, sort_keys=True)
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def _show_pr_comment_history(ctx, last):
    path = _pr_comment_history_path(ctx)
    snapshots = []
    if path.parent.exists():
        with _lock_pr_comment_history(path):
            snapshots = list(reversed(_read_pr_comment_history(path)[-last:]))
    if not snapshots:
        print(f"No saved comment reads for PR !{ctx[4]}.")
    for snapshot in snapshots:
        print(f"{snapshot['timestamp']} commit {snapshot['commit']}"
              f" session {snapshot.get('sessionId') or '-'}")
        for key, digest in sorted(snapshot['hashes'].items()):
            print(f"  {key} {digest}")
        if not snapshot['hashes']:
            print("  (no unresolved comments)")


def cmd_pr_comments(args):
    """List or post comment threads on the PR.

    With no message, lists comment threads (active and resolved) from humans and
    bots. Pass ``--active`` to list only active (unresolved) threads. ADO
    system-activity threads (e.g. "ref was updated" push notices,
    vote/policy/status-change and "published the PR" notices, identified by the
    CodeReviewThreadType property) are skipped so only real review comments are
    shown. Prints PR id, thread id, and comment ids so replies can be issued
    without further lookups.

    ``--hash`` prints only ``threadId/commentId sha256`` for live comments in
    unresolved threads. Hashes cover canonical comment JSON and parent thread
    metadata, so edits and context changes can be detected without reading bodies.
    Successful reads save up to 1,000 local snapshots with UTC time, PR source
    commit, and the inherited agent session ID. ``--history --last 10`` shows
    recent snapshots without fetching comments or recording another entry.

    ``--json`` prints the listed threads (honoring ``--active``) with thread id,
    status, file anchor, and comments carrying the same hash as ``--hash``.

    With ``--post`` and text, opens a new thread; with ``--reply <threadId>``,
    answers one. Text or posting options without either are an error, so a stray
    argument never posts. Every posted comment is stamped with the
    ``Code-review-bot:`` prefix. ``--parent`` selects the in-thread parent comment
    for a reply (default 1), and ``--file``/``--line`` anchor a new thread to a file.
    Without them, a new PR-level thread is created.

    Use ``--resolve`` to mark the thread ``fixed`` after posting: with
    ``--reply`` it resolves the replied-to thread (a message is optional), and
    without ``--reply`` it resolves the newly created thread.
    """
    hash_only = getattr(args, 'hash', False)
    as_json = getattr(args, 'json', False)
    history = getattr(args, 'history', False)
    last = getattr(args, 'last', None)
    post = getattr(args, 'post', False)
    message = '\n'.join(getattr(args, 'message', None) or []).strip()
    posting = (message or post or any(getattr(args, flag, None) for flag in ('reply', 'resolve', 'file', 'line'))
               or getattr(args, 'parent', 1) != 1)
    if (hash_only or as_json or history) and posting:
        emit_error("--hash, --json and --history cannot be combined with comment posting options")
        return 1
    # Posting is explicit so a stray argument can never become a PR comment.
    if posting and not (post or getattr(args, 'reply', None)):
        emit_error("Nothing posted: use --post to open a new thread or --reply THREAD_ID to answer one")
        return 1
    if post and getattr(args, 'reply', None):
        emit_error("--post opens a new thread; --reply answers an existing one")
        return 1
    if post and not message:
        emit_error("--post needs comment text")
        return 1
    if getattr(args, 'reply', None) and not message and not getattr(args, 'resolve', False):
        emit_error("--reply needs comment text or --resolve")
        return 1
    if hash_only and as_json:
        emit_error("--hash and --json are separate read modes")
        return 1
    if history and (hash_only or as_json or getattr(args, 'active', False)):
        emit_error("--history cannot be combined with other read modes")
        return 1
    if last is not None and (not history or last < 1):
        emit_error("--last requires --history and a positive count")
        return 1
    ctx = _resolve_pr_context(args)
    if not ctx:
        return 1
    org, project, repo, _, pr_id, _, _ = ctx

    if not pr_id:
        emit_error("No active PR found for this branch")
        return 1

    if history:
        try:
            _show_pr_comment_history(ctx, 10 if last is None else last)
        except (OSError, ValueError) as error:
            emit_error(f"Cannot read comment history: {error}")
            return 1
        return 0

    if posting:
        return _post_pr_comment(org, project, repo, pr_id, args, message)

    threads = _fetch_pr_threads(org, project, repo, pr_id)
    if threads is None:
        emit_error(f"Failed to fetch threads for PR !{pr_id}")
        return 1

    try:
        hashes = _pr_comment_hash_rows(threads)
        _record_pr_comment_snapshot(ctx, args, hashes)
    except (OSError, ValueError) as error:
        emit_error(f"Cannot save comment snapshot: {error}")
        return 1
    if hash_only:
        for thread_id, comment_id, digest in hashes:
            print(f"{thread_id}/{comment_id} {digest}")
        return 0

    if as_json:
        print(json.dumps(_pr_comment_threads_json(threads, getattr(args, 'active', False)), indent=2))
        return 0

    print(f"{Colors.BLUE}PR !{pr_id}{Colors.NC} {Colors.GREY}({org}/{project}/{repo}){Colors.NC}")
    print()

    active_only = getattr(args, 'active', False)
    printed = 0
    for thread, comments in _visible_pr_comment_threads(threads, active_only):
        status = thread.get('status') or 'open'

        file_path, line = _pr_thread_anchor(thread)
        if file_path:
            loc = f"{file_path}:{line}" if line else file_path
        else:
            loc = '(PR-level)'

        thread_id = thread.get('id')
        status_label = f"{status}, resolved" if status in PR_RESOLVED_THREAD_STATUSES else status
        print(f"{Colors.CYAN}[>]{Colors.NC} {loc}  "
              f"{Colors.GREY}thread {thread_id} ({status_label}){Colors.NC}")
        for comment in comments:
            comment_id = comment.get('id')
            author = (comment.get('author') or {}).get('displayName', 'unknown')
            published = (comment.get('publishedDate') or '')[:19]
            content = (comment.get('content') or '').rstrip()
            parent_id = comment.get('parentCommentId')
            ctype = comment.get('commentType', 'text')
            tags = []
            if parent_id:
                tags.append(f"reply to #{parent_id}")
            if ctype and ctype != 'text':
                tags.append(ctype)
            tag_str = f" {Colors.GREY}({', '.join(tags)}){Colors.NC}" if tags else ''
            print(f"  {Colors.YELLOW}#{comment_id}{Colors.NC} "
                  f"{Colors.GREEN}{author}{Colors.NC} "
                  f"{Colors.GREY}{published}{Colors.NC}{tag_str}")
            for line in content.split('\n'):
                print(f"    {line}")
        print()
        printed += 1

    if printed == 0:
        if active_only:
            print(f"{Colors.YELLOW}[!]{Colors.NC} PR !{pr_id} has no active (unresolved) comment threads")
        else:
            print(f"{Colors.YELLOW}[!]{Colors.NC} PR !{pr_id} has no human or bot comment threads")

    return 0


def main():
    """Run one `dev` command; a missing workspace root is one line on stderr and exit 1, never a traceback."""
    try:
        return _dispatch()
    except WorkspaceRootError as error:
        emit_error(str(error))
        return 1


def _dispatch():
    # Families share this module's runtime helpers, so load them only after the entry module is initialized.
    from dev_cli.dev import build, diff, pipeline  # pylint: disable=import-outside-toplevel
    from dev_cli.dev import config as config_command  # pylint: disable=import-outside-toplevel
    from dev_cli.dev import set as set_command  # pylint: disable=import-outside-toplevel

    parser = argparse.ArgumentParser(
        prog='dev',
        description='Dev CLI - cross-platform development workflow tool.',
        epilog=(
            'Examples:\n'
            '  dev repo status               Show which tracked repositories exist here (read-only)\n'
            '  dev repo sync --tooling       Fast-forward only this tool; never commits or pushes\n'
            '  dev repo sync                 Update tracked repos; can commit and push the bootstrap repo\n'
            '  dev repo old --days 30        List stale user branches (add --delete to prune)\n'
            '  dev pr create -t "Title"      Open a draft PR from the current branch\n'
            '  dev pr list                   List your active PRs in an Azure DevOps project\n'
            '  dev pr show --id 12345        Print live PR state, refs, reviewers, work items\n'
            '  dev pr diff --id 12345        Show a PR diff by id\n'
            '  dev diff --review-file review.json  Open isolated VS Code diffs\n'
            '  dev pr comments --active      List only unresolved PR threads\n'
            '  dev pr policy --id 12345       Print pending or failed policy run links\n'
            '  dev pr tag --id 12345          List PR tags\n'
            '  dev build show 12345          Read build status and failed timeline records\n'
            '  dev build progress 12345      Show how much longer a running build needs, and its step\n'
            '  dev ado token                 Print a cached Azure DevOps access token\n'
            '  dev ado file REPO PATH        Read an Azure Repos file without a checkout\n'
            '\n'
            'Run `dev <command> -h` for command-specific help.'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument('--version', '-V', action='version', version=f'dev {__version__}')
    parser.add_argument('--no-color', action='store_true', help='Disable colored output')
    subparsers = parser.add_subparsers(dest='command', help='Available commands')

    diff.register(subparsers)

    repo_parser = dev_repo.register(subparsers)

    # ado subcommand
    ado_parser = subparsers.add_parser('ado', help='Azure DevOps integration')
    ado_sub = ado_parser.add_subparsers(dest='ado_command')

    set_pat_p = ado_sub.add_parser('set-pat', help='Set Azure DevOps PAT')
    set_pat_p.add_argument('pat', nargs='?', help='PAT value (will prompt if not provided)')

    ado_sub.add_parser('show-pat', help='Show if PAT is configured')
    ado_sub.add_parser('clear-pat', help='Clear stored PAT')

    # Git owns its options; NUL cannot occur in a real command-line argument.
    git_p = ado_sub.add_parser('git', help='Run git with ADO PAT auth',
                               prefix_chars='\0', add_help=False)
    git_p.add_argument('git_args', nargs=argparse.REMAINDER, help='Git command and arguments')

    ado_sub.add_parser('token', help='Get ADO access token (cached)')

    file_p = ado_sub.add_parser('file', help='Read repository text or Git Item metadata without a checkout')
    file_p.add_argument('repository', help='Azure Repos repository name or ID')
    file_p.add_argument('path', help='Repository-relative item path (Git-style forward slashes)')
    file_p.add_argument('--ref',
                        help='Branch, refs/tags/<tag>, or full commit SHA (default: remote default branch)')
    file_p.add_argument('--project', metavar='ORG/PROJECT',
                        help="ADO project (default: this repository's origin, else the only configured one)")
    file_p.add_argument('--json', action='store_true', help='Print Git Item metadata instead of file content')

    wi_p = ado_sub.add_parser('wi', help='Read work items by ID or flat WIQL query')
    wi_sub = wi_p.add_subparsers(dest='wi_command', required=True)
    wi_show_p = wi_sub.add_parser('show', help='Show work items with state, assignee, iteration, and linked PRs')
    wi_show_p.add_argument('ids', nargs='+', type=_work_item_id, help='Work item IDs')
    wi_query_p = wi_sub.add_parser('query', help='Show the work items a flat WIQL query returns')
    wi_query_p.add_argument('wiql', help='WIQL, e.g. "SELECT [System.Id] FROM WorkItems WHERE ..."')
    wi_query_p.add_argument('--top', type=int, default=50, help='Maximum items (default: 50, at most 1000)')
    wi_update_p = wi_sub.add_parser(
        'update', help='Set Markdown fields, state and reasons, or add a Markdown comment, then read it back',
        description='Markdown fields are stored with ADO\'s native Markdown format. ADO cannot switch a field back '
                    'to HTML, so a field that already holds HTML needs --yes.')
    wi_update_p.add_argument('id', type=_work_item_id, help='Work item ID')
    wi_update_p.add_argument('--description-file', metavar='FILE', help='Markdown for Description ("-" for stdin)')
    wi_update_p.add_argument('--repro-file', metavar='FILE', help='Markdown for Repro Steps ("-" for stdin)')
    wi_update_p.add_argument('--state', help='New state, e.g. Active, Resolved, Closed')
    wi_update_p.add_argument('--reason', help='System.Reason, for a transition that needs one')
    wi_update_p.add_argument('--resolved-reason', help="Resolved Reason, e.g. Fixed, Won't Fix, Duplicate")
    wi_update_p.add_argument('--comment', metavar='MARKDOWN', help='Add a Markdown comment')
    wi_update_p.add_argument('--yes', action='store_true',
                             help='Convert a field that already holds HTML to Markdown (one-way per item)')
    for parser_ in (wi_show_p, wi_query_p, wi_update_p):
        parser_.add_argument('--project', metavar='ORG/PROJECT',
                             help="ADO project (default: this repository's origin, else the only configured one)")
    for parser_ in (wi_show_p, wi_query_p):
        parser_.add_argument('--json', action='store_true',
                             help='Print id, type, state, reason, title, assignedTo, iteration, area, parent, prs, '
                                  'text (Description, plus Repro Steps for a Bug, as plain text), url')

    cred_p = ado_sub.add_parser('credential-helper',
                                help='git credential helper (internal; supplies ADO token)')
    cred_p.add_argument('op', nargs='?', default='get',
                        help='git credential operation (get/store/erase)')

    # pr subcommand
    pr_parser = subparsers.add_parser('pr', help='Pull request operations')
    pr_sub = pr_parser.add_subparsers(dest='pr_command')

    pr_list_p = pr_sub.add_parser('list', help='List your active PRs across an Azure DevOps project')
    pr_list_p.add_argument('--project', metavar='ORG/PROJECT',
                           help="ADO project (default: this repository's origin, else the only configured one)")
    pr_list_p.add_argument('--json', action='store_true', help='Print JSON')

    pr_create_p = pr_sub.add_parser('create', help='Create a PR (draft by default) from the current branch')
    pr_create_p.add_argument('--title', '-t', help='PR title (defaults to last commit message)')
    pr_create_p.add_argument('--description-file', '-d',
                             help='Path to a file containing the PR description (use "-" for stdin)')
    pr_create_p.add_argument('--repo', '-r', help='Path to git repository (default: current directory)')
    pr_create_p.add_argument('--branch', '-b', help='Source branch (default: current branch)')
    pr_create_p.add_argument('--id', type=int, help='Existing PR ID (skips creation, prints URL)')
    pr_create_p.add_argument('--base-pr', type=int, metavar='PR_ID',
                             help='Create a native stacked PR based on this PR in the same repository')
    pr_create_p.add_argument('--draft', type=_parse_bool_arg, nargs='?', const=True, default=True,
                             metavar='{true,false}',
                             help='Create PR as draft (default: true). Use "--draft false" to create as active.')

    pr_desc_p = pr_sub.add_parser('desc', help='Show or update PR description')
    pr_desc_p.add_argument('description', nargs='*',
                           help='New description (omit to read current)')
    pr_desc_p.add_argument('--repo', '-r', help='Path to git repository (default: current directory)')
    pr_desc_p.add_argument('--branch', '-b', help='Source branch (default: current branch)')
    pr_desc_p.add_argument('--id', type=int, help='PR ID (alternative to --repo/--branch)')
    pr_desc_p.add_argument('--title', help='Set the PR title too (or alone), recorded as the tooling\'s own')
    pr_desc_p.add_argument('--check', action='store_true',
                           help='Check the given text, or the live description, against the exact PR description '
                                'rules without writing; exit 1 on a refusal')
    pr_desc_p.add_argument('--reviewed', action='append', metavar='FINGERPRINT',
                           help="Record the live description or title, named by the fingerprint the team's check "
                                'printed, as reviewed, so only later edits are flagged; refuses if it changed since')

    pr_diff_p = pr_sub.add_parser('diff', help='Show PR diff (merge-base diff against target)')
    pr_diff_p.add_argument('--repo', '-r', help='Path to git repository (default: current directory)')
    pr_diff_p.add_argument('--branch', '-b', help='Source branch (default: current branch)')
    pr_diff_p.add_argument('--id', type=int, help='PR ID (alternative to --repo/--branch)')
    pr_diff_p.add_argument('--stat', action='store_true', help='Show diffstat summary')
    pr_diff_p.add_argument('--name-only', action='store_true', help='Show only changed file names')
    pr_diff_p.add_argument('diff_args', nargs=argparse.REMAINDER,
                           help='Extra args for git diff (use -- before flags)')

    pr_comments_p = pr_sub.add_parser('comments', help='List or post PR comment threads (human and bot)')
    pr_comments_p.add_argument('message', nargs='*',
                               help='Comment text; needs --post (new thread) or --reply (answer); omit to list')
    pr_comments_p.add_argument('--post', action='store_true', help='Open a new thread with the comment text')
    pr_comments_p.add_argument('--repo', '-r', help='Path to git repository (default: current directory)')
    pr_comments_p.add_argument('--branch', '-b', help='Source branch (default: current branch)')
    pr_comments_p.add_argument('--id', type=int, help='PR ID (alternative to --repo/--branch)')
    pr_comments_p.add_argument('--reply', type=int, metavar='THREAD_ID', help='Reply to this existing thread id')
    pr_comments_p.add_argument('--parent', type=int, default=1, help='In-thread parent comment id (default: 1)')
    pr_comments_p.add_argument('--file', help='Anchor a new thread to this repo-relative file path')
    pr_comments_p.add_argument('--line', type=int, help='Anchor a new thread to this line (requires --file)')
    pr_comments_p.add_argument('--resolve', action='store_true',
                               help='Mark the thread as fixed: the --reply thread, or the newly created one')
    pr_comments_p.add_argument('--active', action='store_true',
                               help='When listing, show only active (unresolved) threads')
    pr_comments_p.add_argument('--hash', action='store_true',
                               help='Print thread/comment IDs and JSON hashes for unresolved comments (read-only)')
    pr_comments_p.add_argument('--json', action='store_true',
                               help='Print review threads (id, status, file, line, comments with hashes) as JSON')
    pr_comments_p.add_argument('--history', action='store_true',
                               help='Show saved comment-read snapshots, newest first (default: last 10)')
    pr_comments_p.add_argument('--last', type=int, metavar='N', help='Number of snapshots to show with --history')

    pr_stack_p = pr_sub.add_parser('stack', help='Show native ADO PR stack membership (read-only)')
    pr_stack_p.add_argument('--json', action='store_true', help='Output the native stack response as JSON')
    pr_show_p = pr_sub.add_parser('show', help="Print a PR's live state: draft, refs and revisions, merge, "
                                                 'reviewers, labels, and work items (read-only)')
    pr_show_p.add_argument('--json', action='store_true', help='Print JSON')
    review_doc_p = pr_sub.add_parser(
        'review-doc', help="Write a formatted local review of a PR from the reviewers' JSON; posts nothing")
    review_doc_p.add_argument('--id', type=int, required=True, help='PR ID')
    review_doc_p.add_argument('--input', required=True, metavar='JSON',
                              help='Review JSON: reviewers, verdict (one line, with why), risk (Low|Medium|High), '
                                   'summary (one line), change (one line: what must change), why, risks, '
                                   'comments [{label, file, line, text}]')
    review_doc_p.add_argument('--out', metavar='FILE', help='Output file (default: pr.reviewDir/<id>.md)')
    push_review_p = pr_sub.add_parser(
        'push-review', help="Write a push's review document (link, base check, commits, inventory, diff, pin)")
    push_review_p.add_argument('--id', type=int, required=True, help='PR ID')
    push_review_p.add_argument('--repo', help="The PR's worktree (default: current directory)")
    push_review_p.add_argument('--out', metavar='FILE', help='Output file (default: pr.reviewDir/<id>-push.md)')
    push_p = pr_sub.add_parser('push', help='Push HEAD to the PR only when it is exactly the approved push review')
    push_p.add_argument('--id', type=int, required=True, help='PR ID')
    push_p.add_argument('--pin', required=True, metavar='BASE..TREE', help='The pin dev pr push-review printed')
    push_p.add_argument('--repo', help="The PR's worktree (default: current directory)")
    pr_link_p = pr_sub.add_parser('link', help='Print "[PR <id> <title>](<url>)" for each PR, resolved from ADO')
    pr_link_p.add_argument('--id', type=int, help='PR ID')
    pr_link_p.add_argument('--ids', type=int, nargs='+', metavar='ID', help='Several PR IDs')
    pr_policy_p = pr_sub.add_parser(
        'policy', help='Print links to pending or failed PR policy runs, or queue build policies with --queue')
    pr_policy_p.add_argument('--json', action='store_true',
                             help='Print every included evaluation (name, status, blocking, run link) as JSON')
    pr_policy_p.add_argument('--queue', nargs='*', metavar='SELECTOR',
                             help='Queue build policies that need a run (failed, expired, out of date, or never '
                                  'run); select by build definition ID or name glob (default: all, except held)')
    pr_policy_p.add_argument('--wait', action='store_true',
                             help='Wait until no blocking build policy is queued or running, then print the --json '
                                  'list; exit 1 if one failed or needs a run, 2 on timeout')
    pr_policy_p.add_argument('--timeout', type=float, metavar='MINUTES',
                             help='With --wait, stop waiting after this many minutes (default: 120)')
    pr_tag_p = pr_sub.add_parser('tag', help='List, add, or remove PR tags')
    pr_roll_p = pr_sub.add_parser('roll', help='Print the fenced list of PRs a roll PR brings in (pr.rolls)')
    for command_parser in (pr_show_p, pr_stack_p, pr_policy_p, pr_tag_p, pr_roll_p):
        command_parser.add_argument('--repo', '-r', help='Path to git repository (default: current directory)')
        command_parser.add_argument('--branch', '-b', help='Source branch (default: current branch)')
        command_parser.add_argument('--id', type=int, help='PR ID (alternative to --repo/--branch)')
    pr_tag_p.add_argument('--json', action='store_true', help='Output tag names as a JSON array')
    pr_tag_p.add_argument('--add', metavar='NAME', help='Add this tag without replacing other tags')
    pr_tag_p.add_argument('--remove', metavar='NAME', help='Remove only this tag')
    pr_tag_p.add_argument('--expect', metavar='NAME',
                          help='Fail without writing if this tag is missing (not an atomic lock)')

    pipeline.register(subparsers)
    build.register(subparsers)
    config_command.register(subparsers)
    set_command.register(subparsers)

    # Init command
    subparsers.add_parser('init', help='Set up pinned Python, shell profiles, and custom hooks')

    team_parser = subparsers.add_parser('team', allow_abbrev=False, help='Run a team command for the active app')
    team_parser.add_argument('--app', choices=('codex', 'ghcopilot'), help='Override session detection')
    team_parser.add_argument('team_args', nargs=argparse.REMAINDER,
                             help='A team command, as `ai -h` lists them (teammate, stats, session-heartbeat, '
                                  'work-monitor, ...); the old `ai team` names work until 2026-12-25. Codex also '
                                  'has roster, queue, status and watchdog.')

    ai_parser = subparsers.add_parser('ai', help='Launch the configured AI with full permissions in interactive mode')
    ai_parser.add_argument('ai_args', nargs=argparse.REMAINDER,
                           help='AI CLI arguments (use -- before flags)')

    python_cmd.register(subparsers)

    md.register(subparsers)

    # Test command
    test_parser = subparsers.add_parser('test', help='Run unit tests and pylint')
    test_parser.add_argument('--serial', action='store_true',
                             help='Run unittest discovery in a single process')
    test_parser.add_argument('--wsl', action='store_true',
                             help='Also run the unit suite in WSL on a copy of this working tree (Windows)')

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

    work_parser = subparsers.add_parser('work', help='Check work lists and sync the active work view')
    work_parser.add_argument('work_args', nargs=argparse.REMAINDER,
                             help='check [--orphans] [--live]|sync|review --since YYYY-MM-DD')

    dev_repo.register_background(subparsers)

    args = parser.parse_args()

    if (args.command == 'ado' and args.ado_command == 'git'
            and args.git_args[:1] in (['-h'], ['--help'])):
        git_p.print_help()
        git_p.exit()

    if getattr(args, 'no_color', False):
        Colors.configure(False)

    if args.command == 'team':
        try:
            if team_dispatch.use_codex(args.app, args.team_args):
                return team_dispatch.run(args.team_args)
        except (ValueError, OSError) as error:
            emit_error(str(error))
            return 1
        args.ai_args = team_commands.dev_team(args.team_args)

    if args.command in ('ai', 'team'):
        arguments = args.ai_args[1:] if args.ai_args[:1] == ['--'] else args.ai_args
        try:
            config = load_config()
            workspace = get_base_path(config)
        except (OSError, ValueError) as error:
            emit_error(f"AI configuration failed: {error}")
            return 1
        return ai.run_chat(config, arguments, workspace, sys.modules[__name__])

    try:
        trust_claude_workspace(get_base_path())
    except (ValueError, KeyError):
        pass

    if args.command == 'init':
        return cmd_init(args)
    elif args.command == 'test':
        return cmd_test(args)
    elif args.command == 'work':
        import team  # pylint: disable=import-outside-toplevel
        import work_check  # pylint: disable=import-outside-toplevel
        try:
            config = load_config()
            def roster():
                options = (config.get('ai') or {}).get('team', {})
                profile = ai.profiles_root() / ai.DEFAULT_PROFILE
                agents = [Path.home() / '.copilot' / 'agents', profile / '.github' / 'agents']
                names = {member: alias for alias, member in team.aliases(options, agents).items() if alias != member}
                return {member: {**spec, **({'name': names[member]} if member in names else {})}
                        for member, spec in team.roster(options).items()}

            board = config.get('workBoard')
            board_check = join = None
            if board is not None:
                import work_board  # pylint: disable=import-outside-toplevel
                import work_join  # pylint: disable=import-outside-toplevel
                identity = config.get('identity') or {}

                def check_board(path, text):
                    if not isinstance(identity, dict):
                        raise ValueError('workBoard needs identity.creatorEmail')
                    return work_board.check(path, text, board, identity.get('creatorEmail'))

                excluded = work_join.excluded_prs(config.get('workExcludePRs', []))

                def join_board(report, path):
                    org, _, project = board.partition('/')
                    work_join.check(report, path, org, project, _WorkReads(org, project, config.get('workBoardArea')),
                                    excluded=excluded)

                board_check, join = check_board, join_board
            return work_check.main(config.get('workLists', {}), args.work_args, expand_config_path,
                                   fetch_pr=_fetch_pr, roster=roster, board_check=board_check, join=join,
                                   view=config.get('workView'))
        except (OSError, ValueError) as error:
            emit_error(f"Work check failed: {error}")
            return 1
    elif args.command == 'wt':
        return cmd_wt_stale(args)
    elif args.command == 'diff':
        return diff.run(args)
    elif args.command == 'python':
        return python_cmd.run(args)
    elif args.command == 'md':
        return md.run(args)
    elif args.command == 'config':
        return config_command.run(args)
    elif args.command == 'set':
        return set_command.run(args)
    elif args.command == 'ado':
        cmd_map = {
            'set-pat': cmd_ado_set_pat,
            'show-pat': cmd_ado_show_pat,
            'clear-pat': cmd_ado_clear_pat,
            'git': cmd_ado_git,
            'token': cmd_ado_token,
            'file': cmd_ado_file,
            'wi': cmd_ado_wi,
            'credential-helper': cmd_ado_credential_helper,
        }
        if args.ado_command in cmd_map:
            return cmd_map[args.ado_command](args)
        else:
            ado_parser.print_help()
    elif args.command == 'pr':
        cmd_map = {
            'create': cmd_pr_create,
            'list': cmd_pr_list,
            'stack': cmd_pr_stack,
            'desc': cmd_pr_desc,
            'diff': cmd_pr_diff,
            'comments': cmd_pr_comments,
            'policy': cmd_pr_policy,
            'show': cmd_pr_show,
            'roll': cmd_pr_roll,
            'link': cmd_pr_link,
            'review-doc': cmd_pr_review_doc,
            'push-review': cmd_pr_push_review,
            'push': cmd_pr_push,
            'tag': cmd_pr_tag,
        }
        if args.pr_command in cmd_map:
            return cmd_map[args.pr_command](args)
        else:
            pr_parser.print_help()
    elif args.command == 'pipeline':
        return pipeline.run(args)
    elif args.command == 'build':
        return build.run(args)
    elif args.command in ('repo', '__bg_sync__'):
        return dev_repo.run(args, repo_parser)
    else:
        parser.print_help()

    return 0

"""
Dev CLI - Cross-platform development workflow tool. The checkout's dev.py runs it and registers it as `dev`.
"""

import argparse
import base64
import fnmatch
import html
import http.client
import io
import json
import ntpath
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from functools import partial
from pathlib import Path

import ai
import team_commands
import team_dispatch
from dev_cli.core import checkouts, runtime, terminal
from dev_cli.core import config as configuration
from dev_cli.core import user as team_user
from dev_cli.core.config import expand_config_path, load_jsonc
from dev_cli.dev import ado
from dev_cli.dev import md
from dev_cli.dev import pr as pr_commands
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


def _fetch_pr(org, project, repo, pr_id, api_version=ADO_API_VERSION, include_work_items=False):
    """Fetch PR details from ADO REST API. Returns the PR dict or None."""
    base = f'https://dev.azure.com/{org}/{project}/_apis/git/repositories'
    refs = '&includeWorkItemRefs=true' if include_work_items else ''
    return _ado_get_json(f'{base}/{repo}/pullrequests/{pr_id}?api-version={api_version}{refs}')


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


def _discover_authored_prs(org, project):
    org_url = f'https://dev.azure.com/{urllib.parse.quote(org, safe="")}'
    project_url = f'{org_url}/{urllib.parse.quote(project, safe="")}'
    creator = _authenticated_ado_user(org_url)
    records = _ado_list_pages(f'{project_url}/_apis/git/pullrequests', {
        'searchCriteria.creatorId': creator, 'searchCriteria.status': 'active', 'api-version': ADO_API_VERSION,
    }, 'pullRequestId')
    return [_pr_list_entry(project_url, record, creator) for record in records]


def _pr_presence(org, project_id, pr_id, head, records=None):
    """Why the PR still needs its author's Proof of Presence for `head` (`pr_policies.presence_needed`), or None. It
    reads the policy evaluations unfiltered, since `pr.policyExclude` may hide this human gate from readiness views;
    an unreadable read is needed, not passed."""
    from dev_cli.dev.pr import policies as pr_policies  # pylint: disable=import-outside-toplevel
    if records is None:
        try:
            records = _fetch_pr_policy_evaluations(org, project_id, pr_id)
        except (OSError, ValueError) as error:
            return f"couldn't read its policies: {error}"
    if not isinstance(records, list):
        return "couldn't read its policies"
    return pr_policies.presence_needed(records, head)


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


# Every comment posted via `dev pr comments` is stamped with this marker so it is
# clearly attributable to the automated code-review agent rather than a human.
BOT_COMMENT_PREFIX = 'Code-review-bot:'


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

    ado.register(subparsers)

    pr_commands.register(subparsers)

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

    if args.command == 'ado':
        ado.git_help(args)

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
        return ado.run(args)
    elif args.command == 'pr':
        return pr_commands.run(args)
    elif args.command == 'pipeline':
        return pipeline.run(args)
    elif args.command == 'build':
        return build.run(args)
    elif args.command in ('repo', '__bg_sync__'):
        return dev_repo.run(args, repo_parser)
    else:
        parser.print_help()

    return 0

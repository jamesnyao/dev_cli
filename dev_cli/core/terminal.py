"""Windows Terminal setup for the configured default shell."""

import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import uuid

from dev_cli.core.config import load_jsonc


GIT_BASH_GUID = '{00000000-0000-0000-ba54-000000000002}'
DEFAULT_SHELLS = ('system', 'bash')


def default_shell(config):
    """Validate and return the configured default shell."""
    shell = config.get('defaultShell', 'system')
    if not isinstance(shell, str) or shell not in DEFAULT_SHELLS:
        raise ValueError(f"defaultShell must be one of: {', '.join(DEFAULT_SHELLS)}.")
    return shell


def git_bash():
    candidates = []
    for variable in ('ProgramFiles', 'LOCALAPPDATA'):
        root = os.environ.get(variable)
        if root:
            suffix = ('Git', 'bin', 'bash.exe') if variable == 'ProgramFiles' \
                else ('Programs', 'Git', 'bin', 'bash.exe')
            candidates.append(Path(root).joinpath(*suffix))
    return next((path for path in candidates if path.is_file()), None)


def _settings_path():
    local = Path(os.environ.get('LOCALAPPDATA', Path.home() / 'AppData' / 'Local'))
    candidates = [
        local / 'Packages' / 'Microsoft.WindowsTerminal_8wekyb3d8bbwe'
        / 'LocalState' / 'settings.json',
        local / 'Packages' / 'Microsoft.WindowsTerminalPreview_8wekyb3d8bbwe'
        / 'LocalState' / 'settings.json',
        local / 'Microsoft' / 'Windows Terminal' / 'settings.json',
    ]
    return next((path for path in candidates if path.is_file()), None)


def _write_settings(path, settings):
    staging = path.with_name(f'.{path.name}.{uuid.uuid4().hex}')
    try:
        with staging.open('x', encoding='utf-8', newline='\n') as stream:
            json.dump(settings, stream, indent=4)
            stream.write('\n')
        staging.replace(path)
    finally:
        staging.unlink(missing_ok=True)


def _configure_git_bash(settings, bash):
    profiles = settings.setdefault('profiles', {})
    if not isinstance(profiles, dict):
        raise ValueError("Windows Terminal profiles must be an object.")
    entries = profiles.setdefault('list', [])
    if not isinstance(entries, list):
        raise ValueError("Windows Terminal profiles.list must be an array.")

    commandline = f'"{bash}" --login -i'
    profile = next((entry for entry in entries if isinstance(entry, dict)
                    and (entry.get('guid') == GIT_BASH_GUID
                         or (isinstance(entry.get('commandline'), str)
                             and 'git\\bin\\bash.exe' in entry['commandline'].lower().replace('/', '\\')))), None)
    if profile is None:
        profile = {
            'commandline': commandline,
            'guid': GIT_BASH_GUID,
            'hidden': False,
            'name': 'Git Bash',
            'startingDirectory': '%USERPROFILE%',
        }
        entries.append(profile)
    else:
        profile['commandline'] = commandline
        profile.setdefault('guid', GIT_BASH_GUID)
        profile['hidden'] = False
        profile.setdefault('name', 'Git Bash')
        profile.setdefault('startingDirectory', '%USERPROFILE%')
    settings['defaultProfile'] = profile['guid']


def setup_windows_terminal(config):
    """Apply the configured default shell to Windows Terminal."""
    try:
        shell = default_shell(config)
        if shell == 'system' or platform.system() != 'Windows':
            return 0
        bash = git_bash()
        if not bash:
            raise RuntimeError("Git Bash was not found; install Git for Windows and rerun dev init.")
        settings_path = _settings_path()
        if not settings_path:
            raise RuntimeError("Windows Terminal settings were not found; open Windows Terminal and rerun dev init.")
        settings = load_jsonc(settings_path)
        if not isinstance(settings, dict):
            raise ValueError("Windows Terminal settings must be an object.")
        before = json.dumps(settings, sort_keys=True)
        _configure_git_bash(settings, bash)
        if json.dumps(settings, sort_keys=True) != before:
            _write_settings(settings_path, settings)
        emit_ok(f"Windows Terminal default shell: Git Bash ({settings_path})")
        return 0
    except (OSError, ValueError, RuntimeError) as error:
        emit_error(f"Windows Terminal setup failed: {error}")
        return 1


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


def get_os_type():
    system = platform.system().lower()
    if system == 'darwin':
        return 'darwin'
    elif system == 'windows':
        return 'windows'
    return 'linux'


def is_dir_link(path):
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


MARKDOWNLINT_OFFLINE = ['exec', '--offline', '--yes', '--package=markdownlint-cli', '--', 'markdownlint']


def native_tool(name):
    """Find ``name`` on PATH, ignoring Windows binaries seen through WSL interop (they misread Linux paths)."""
    path = shutil.which(name)
    if path and get_os_type() != 'windows' and re.match(r'/mnt/[a-z]/', path):
        return None
    return path


def markdownlint_command():
    """Return an installed or npm-cached markdownlint that runs offline, or None."""
    installed = native_tool('markdownlint')
    npm = native_tool('npm')
    candidates = ([[installed]] if installed else []) + ([[npm, *MARKDOWNLINT_OFFLINE]] if npm else [])
    for command in candidates:
        try:
            probe = subprocess.run([*command, '--version'], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            continue
        if probe.returncode == 0:
            return command
    return None


Colors.configure(_color_default_enabled())

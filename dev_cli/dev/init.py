"""`dev init`: set up the pinned Python, shell profiles, custom hooks and shared tools."""

import ntpath
import os
from pathlib import Path
import shutil
import subprocess
import sys

from dev_cli.ai import cli as ai
from dev_cli.core import checkouts, runtime, terminal
from dev_cli.core.config import load_jsonc
from dev_cli.dev import cli  # pylint: disable=cyclic-import
# The helpers every family shares stay in cli, some with private names, until they move to dev_cli.core.
# pylint: disable=protected-access


def register(subparsers):
    subparsers.add_parser('init', help='Set up pinned Python, shell profiles, and custom hooks')


def run(args):
    return cmd_init(args)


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
    target = checkouts.resolve_context(cli.SCRIPT_DIR).primary_root
    if cli._is_dir_link(link):
        if link.resolve() == target.resolve():
            cli.emit_ok(f"dev tool link -> {target}")
            return 0
        if not link.exists():
            try:
                link.unlink()
            except OSError:
                link.rmdir()
        else:
            if link.resolve() != (Path.home() / 'dev_cli').resolve():
                cli.emit_error(f"{link} already links to {link.resolve()}; expected {target}.")
                return 1
            try:
                link.unlink()
            except OSError:
                link.rmdir()
    if link.exists():
        cli.emit_error(f"Refusing to replace existing {link}; move it aside, then rerun dev init.")
        return 1
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as error:
        if os.name != 'nt':
            cli.emit_error(f"Could not create {link}: {error}")
            return 1
        result = subprocess.run(
            ['cmd', '/c', 'mklink', '/J', str(link), str(target)],
            capture_output=True, text=True, check=False)
        if result.returncode != 0:
            cli.emit_error(f"Could not create {link}: {result.stderr.strip() or result.stdout.strip()}")
            return 1
    cli.emit_ok(f"dev tool link -> {target}")
    return 0


def _init_windows():
    """Register the redirect for both installed PowerShell editions."""
    shells = [shell for shell in ('pwsh', 'powershell') if shutil.which(shell)]
    if not shells:
        cli.emit_error("PowerShell is required to install the shell profile")
        return 1

    _ensure_profile_source(Path.home() / '.psrc.ps1', PSRC_SOURCE_LINE)
    for shell in shells:
        result = subprocess.run(
            [shell, '-NoProfile', '-Command',
             '[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); '
             '$PROFILE.CurrentUserCurrentHost'],
            capture_output=True, text=True, encoding='utf-8')
        if result.returncode != 0 or not result.stdout.strip():
            cli.emit_error(f"Could not determine {shell} $PROFILE: {result.stderr.strip()}")
            return 1
        profile_path = Path(result.stdout.strip())
        content = profile_path.read_text(encoding='utf-8') if profile_path.exists() else ''
        if '.psrc.ps1' not in content:
            _ensure_profile_source(profile_path, PSRC_CONTENT)
        cli.emit_ok(f"{shell} profile -> .psrc.ps1 ({profile_path})")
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
                cli.emit_ok(f"user PATH includes {link}")
                return 0
            winreg.SetValueEx(key, 'Path', 0, kind, updated)
    except OSError as error:
        cli.emit_error(f"Could not add {link} to the user PATH: {error}")
        return 1
    # Explorer rereads the environment on this broadcast, so apps it starts from now on get the entry.
    ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, 'Environment', 0x0002, 5000, None)
    cli.emit_ok(f"user PATH includes {link}; restart running apps to pick it up")
    return 0


def _init_unix():
    """Register native bash and zsh setup without changing the user's shell."""
    _init_bash()
    _ensure_profile_source(Path.home() / '.zshrc', ZSHRC_SOURCE_LINE)
    cli.emit_ok("Registered bash and zsh shell profiles")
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
        cli.emit_ok("Bash autosuggestions already installed")
        return 0
    if cli.get_os_type() == 'windows':
        bash = terminal._git_bash()  # pylint: disable=protected-access
    else:
        bash = shutil.which('bash')
    if not bash:
        cli.emit_error("Bash was not found; install Bash and rerun dev init.")
        return 1
    try:
        subprocess.run(
            [str(bash), '--noprofile', '--norc', (cli.SCRIPT_DIR / 'setup' / 'install_blesh.sh').as_posix()],
            env=dict(os.environ, HOME=Path.home().as_posix()), check=True, timeout=180)
    except (OSError, subprocess.SubprocessError) as error:
        cli.emit_error(f"Bash autosuggestions setup failed: {error}")
        return 1
    return 0


def _init_jq():
    """Install missing jq with the native package manager and verify it works."""
    system = cli.get_os_type()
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
                cli.emit_error("Install jq with your OS package manager, then rerun dev init.")
                return 1
            prefix = ['sudo'] if system == 'linux' and os.geteuid() != 0 else []  # pylint: disable=no-member
            if command[0] == 'apt-get':
                subprocess.run([*prefix, 'apt-get', 'update'], check=True, timeout=300)
            subprocess.run([*prefix, *command], check=True, timeout=300)
            jq = shutil.which('jq', path=search_path)
            if not jq:
                cli.emit_error("jq is not available after installation; open a new terminal and rerun dev init.")
                return 1
        version = subprocess.run(
            [jq, '--version'], check=True, capture_output=True, text=True, timeout=10).stdout.strip()
        if not version.startswith('jq-'):
            cli.emit_error("jq --version returned unexpected output.")
            return 1
        query = subprocess.run(
            [jq, '-e', '.value == 42'], input='{"value":42}\n',
            check=True, capture_output=True, text=True, timeout=10)
        if query.stdout.strip() != 'true':
            cli.emit_error("jq JSON verification returned unexpected output.")
            return 1
    except (OSError, subprocess.SubprocessError) as error:
        cli.emit_error(f"jq setup failed: {error}")
        return 1
    cli.emit_ok(f"{version} verified ({jq})")
    return 0


def _init_config():
    """Create the private override config from the sample, prompting for a
    username when one isn't already configured and the terminal is interactive."""
    if cli.OVERRIDE_CONFIG_FILE.is_file():
        cli.emit_ok(f"{cli.OVERRIDE_CONFIG_FILE} already exists")
        return 0
    if not cli.SAMPLE_CONFIG_FILE.is_file():
        cli.emit_error(f"Sample config not found: {cli.SAMPLE_CONFIG_FILE}")
        return 1

    config = load_jsonc(cli.SAMPLE_CONFIG_FILE)
    if not config.get('identity', {}).get('username') and sys.stdin.isatty():
        try:
            answer = input(
                "Username for branch names/PRs (blank = auto-detect from OS): ").strip()
        except EOFError:
            answer = ''
        if answer:
            config.setdefault('identity', {})['username'] = answer

    cli.save_config(config)
    cli.emit_ok(f"Created {cli.OVERRIDE_CONFIG_FILE}")
    return 0


def _env_path():
    """Path to the private environment file for this platform."""
    name = {
        'windows': 'env_windows.ps1',
        'darwin': 'env_mac.sh',
        'linux': 'env_linux.sh',
    }[cli.get_os_type()]
    return checkouts.resolve_context(cli.SCRIPT_DIR).private_root / 'dev_env' / name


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
        cli.emit_ok(f"{env_path} already exists")
        return 0
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text(stub, encoding='utf-8')
    cli.emit_ok(f"Created {env_path}")
    return 0


def _init_ai():
    """Prompt for an AI provider and persist changes before invoking its setup."""
    config = cli.load_config()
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
        cli.emit_error(f"AI provider selection failed: {error}")
        return 1

    if selected != config:
        override = load_jsonc(cli.OVERRIDE_CONFIG_FILE) if cli.OVERRIDE_CONFIG_FILE.is_file() else {}
        override['ai'] = {**override.get('ai', {}), 'provider': provider}
        cli.save_config(override)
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
    system = cli.get_os_type()
    config = cli.load_config()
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
    cli.emit_ok(f"Default Python: {python}")
    hooks = [str(_env_path())]
    if system == 'windows' and config.get('defaultShell', 'system') == 'bash':
        hooks.append(str(_env_path().with_name('env_windows.sh')))
    print(f"Customize {' or '.join(hooks)}; it runs LAST, after dev_cli sets PATH.")
    print(f"Edit {cli.OVERRIDE_CONFIG_FILE} for Python version, machines, and repositories.")
    print("Open a new terminal to use dev, python, and python3.")
    return 0


def _init_markdownlint():
    """Cache markdownlint for offline `dev md lint`; it is optional, so failures only warn."""
    if cli._markdownlint_command():
        cli.emit_ok("Markdown lint available offline")
        return
    npm = cli._native_tool('npm')
    if not npm:
        cli.emit_warn("npm not found; dev md lint is unavailable until markdownlint or Node.js is installed")
        return
    try:
        subprocess.run([npm, 'exec', '--yes', '--package=markdownlint-cli', '--', 'markdownlint', '--version'],
                       check=True, capture_output=True, timeout=300)
    except (OSError, subprocess.SubprocessError) as error:
        cli.emit_warn(f"Could not cache markdownlint-cli from npm: {error}")
        return
    if cli._markdownlint_command():
        cli.emit_ok("Markdown lint cached for offline use")
    else:
        cli.emit_warn("markdownlint-cli was fetched but does not run offline")

"""Provider-specific AI setup and the link to bundled, public skills."""

import http.client
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import subprocess
import sys
import urllib.request

from dev_cli.core import environments
from dev_cli.core import checkouts
from dev_cli.core.config import load_jsonc
from dev_cli.ai import app
from dev_cli.ai import teammate
from dev_cli.ai import _commands as commands
from dev_cli.core import ado_client
from dev_cli.core import dev_config
from dev_cli.core import terminal
from dev_cli.dev import pr
from dev_cli.dev.work import join
from dev_cli.dev.pr import policies
from dev_cli.core.config import expand_config_path


MODE_FLAGS = {'--mode', '--autopilot', '--plan'}
PROMPT_FLAGS = {'-p', '--prompt'}
MODEL_TIERS = {'auto': 'auto'}
AI_OPTIONS = {'provider', 'skills', 'models', 'defaultModel', 'continueModel', 'profiles', 'team', 'teamTables',
              'teamGreeting', 'teamTick', 'teamTimers', 'teamLogs', 'teamReport', 'publicNameExempt', 'teamHost',
              'teamLocation', 'approvalPage', 'briefLint', 'statusFocus', 'user'}
PROFILE_OPTIONS = {'command', 'addWorkspace', 'defaultModel', 'agent', 'env', 'flags'}
DEFAULT_PROFILE = 'default'
PROFILE_NAME = re.compile(r'^[A-Za-z0-9_-]+$')
GITHUB_SHORTHAND = re.compile(r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$')
FLAG = re.compile(r'^(-[A-Za-z0-9]|--[A-Za-z0-9][A-Za-z0-9_-]*)$')
# Leading flags that dev ai or common Copilot usage already gives a meaning.
RESERVED_FLAGS = {'--profile', '--add-env', '--add-flag', '--model', '--mode', '--plan', '--autopilot',
                  '--continue', '--resume', '-p', '--prompt', '-i', '--interactive', '-h', '--help', '-v', '--version',
                  '--allow-all', '--add-dir', '--agent'}
CONTINUE_FLAGS = {'-c', '--continue'}
COPILOT_INSTALL_URL = 'https://gh.io/copilot-install'
COPILOT_DOCS = 'https://docs.github.com/en/copilot/how-tos/copilot-cli/set-up-copilot-cli/install-copilot-cli'


def _copilot_command():
    command = shutil.which('copilot')
    if command:
        return command
    home = Path.home()
    if platform.system() == 'Windows':
        local = Path(os.environ.get('LOCALAPPDATA', home / 'AppData' / 'Local'))
        candidates = [local / 'Microsoft' / 'WinGet' / 'Links' / 'copilot.exe']
        packages = local / 'Microsoft' / 'WinGet' / 'Packages'
        candidates.extend(packages.glob('GitHub.Copilot_*/copilot.exe'))
        if os.environ.get('ProgramFiles'):
            candidates.append(Path(os.environ['ProgramFiles']) / 'WinGet' / 'Links' / 'copilot.exe')
    else:
        candidates = [home / '.local' / 'bin' / 'copilot']
    return next((str(path) for path in candidates if path.is_file()), None)


def _verify_copilot(command):
    result = subprocess.run(
        [command, '--version'], capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise RuntimeError(
            f"Copilot CLI is not runnable: {command} --version failed (exit {result.returncode}).")


def _install_copilot():
    system = platform.system()
    if system == 'Windows':
        winget = shutil.which('winget')
        if not winget:
            raise RuntimeError(f"WinGet is required to install Copilot CLI on Windows. See {COPILOT_DOCS}")
        command = [
            winget, 'install', '--id', 'GitHub.Copilot', '--exact', '--source', 'winget',
            '--accept-package-agreements', '--accept-source-agreements', '--disable-interactivity',
        ]
        subprocess.run(command, check=True, timeout=600)
    elif system in ('Darwin', 'Linux'):
        bash = shutil.which('bash')
        if not bash or not (shutil.which('curl') or shutil.which('wget')):
            raise RuntimeError("Copilot's native installer requires bash and curl or wget.")
        prefix = Path.home() / '.local'
        # Including the destination on PATH prevents the installer prompting to edit shell profiles.
        env = dict(os.environ, PREFIX=str(prefix),
                   PATH=str(prefix / 'bin') + os.pathsep + os.environ.get('PATH', ''))
        with urllib.request.urlopen(COPILOT_INSTALL_URL, timeout=60) as response:
            script = response.read()
        subprocess.run([bash], input=script, env=env, check=True, timeout=600)
    else:
        raise RuntimeError(f"Copilot CLI installation is unsupported on {system}.")
    command = _copilot_command()
    if not command:
        raise RuntimeError(
            "Copilot installer completed but its executable was not found. "
            "Open a new terminal and rerun dev init.")
    _verify_copilot(command)
    return command


def skills_link():
    """Personal skill directory that Copilot scans and dev init links to the bundled skills."""
    return Path.home() / '.agents' / 'skills'


def _skills_enabled(options):
    value = options.get('skills', True)
    if isinstance(value, bool):
        return value
    raise ValueError("ai.skills must be true or false.")


def _is_link(path):
    return path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())


def _same_path(first, second):
    return os.path.normcase(os.path.realpath(first)) == os.path.normcase(os.path.realpath(second))


def _create_directory_link(link, target):
    if os.name == 'nt':
        import _winapi  # pylint: disable=import-error
        # Junctions need neither administrator rights nor Developer Mode.
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


def _link_directory(link, target, what):
    """Link `link` to `target` unless something else is already there, which is preserved and reported; an empty
    folder there holds nothing to keep, so it is replaced."""
    if _is_link(link):
        if _same_path(link, target):
            terminal.emit_ok(f"{what.capitalize()} are linked: {link}")
        else:
            terminal.emit_warn(f"Preserving {link}, which links elsewhere; point it at {target} for {what}.")
    elif link.exists() and not (link.is_dir() and not any(link.iterdir())):
        terminal.emit_warn(f"Preserving existing {link}; replace it with a link to {target} for {what}.")
    else:
        if link.exists():
            link.rmdir()
        link.parent.mkdir(parents=True, exist_ok=True)
        _create_directory_link(link, target)
        terminal.emit_ok(f"Linked {what}: {link} -> {target}")


def _link_skills():
    """Link the bundled skills into ~/.agents/skills and the default profile's skills into ~/.copilot/skills. Both
    are user skill locations, which Copilot lists with their descriptions; a configured skill directory is listed after
    plugin skills, so a long listing shows its skills by name only."""
    target = bundled_skills().resolve()
    _link_directory(skills_link(), target, 'bundled skills')
    personal = Path.home() / '.copilot' / 'skills'
    profile = profiles_root() / DEFAULT_PROFILE / 'skills'
    if profile.is_dir():
        _link_directory(personal, profile.resolve(), 'profile skills')
    extensions = profiles_root() / DEFAULT_PROFILE / 'extensions'
    if extensions.is_dir():
        _link_directory(Path.home() / '.copilot' / 'extensions', extensions.resolve(), 'profile extensions')
    agents = profiles_root() / DEFAULT_PROFILE / '.github' / 'agents'
    if agents.is_dir():
        _link_directory(Path.home() / '.copilot' / 'agents', agents.resolve(), 'profile agents')
    for source in sorted(target.iterdir()) if not (_is_link(personal) and _same_path(personal, profile)) else []:
        shadow = personal / source.name
        if (source / 'SKILL.md').is_file() and (shadow.exists() or _is_link(shadow)):
            terminal.emit_warn(f"Personal skill {shadow} takes precedence over the bundled {source.name} skill.")
    for skill in sorted(profiles_root().glob('*/skills/*/SKILL.md')):
        if (target / skill.parent.name / 'SKILL.md').is_file():
            terminal.emit_warn(f"Bundled {skill.parent.name} skill hides {skill.parent}; rename the profile skill.")


def bundled_skills():
    """Skills shipped in the stable primary tool checkout."""
    return checkouts.resolve_context(Path(__file__).resolve().parents[2]).primary_root / 'skills'


def profiles_root():
    """Directory holding one tracked configuration folder per AI profile."""
    return checkouts.resolve_context(Path(__file__).resolve().parents[2]).private_root / 'dev_ai'


def plugin_cache():
    """Ignored directory holding git checkouts of profile plugins."""
    return Path.home() / '.dev_temp' / 'dev_cli' / 'plugins'


def _plugin_specs(directory, workspace):
    """Validate a profile's plugins.json, returning (local path) or (url, checkout, subpath) entries."""
    manifest = directory / 'plugins.json'
    if not manifest.is_file():
        return []
    data = load_jsonc(manifest)
    plugins = data.get('plugins') if isinstance(data, dict) else None
    if not isinstance(plugins, list):
        raise ValueError(f'{manifest} must contain {{"plugins": [...]}}.')
    specs = []
    for entry in plugins:
        if isinstance(entry, str) and entry:
            specs.append((Path(_expand(entry, workspace)),))
        elif isinstance(entry, dict) and set(entry) <= {'repo', 'path'} and isinstance(entry.get('repo'), str) \
                and isinstance(entry.get('path', ''), str):
            url = entry['repo']
            if GITHUB_SHORTHAND.match(url):
                url = f'https://github.com/{url}.git'
            parts = [part for part in re.split(r'[:/\\@]+', re.sub(r'^[a-z+]+://', '', url)) if part]
            raw = entry.get('path', '')
            relative = PurePosixPath(raw.replace('\\', '/'))
            if not parts or any(part in ('.', '..') for part in parts) or relative.is_absolute() \
                    or '..' in relative.parts or ':' in raw:
                raise ValueError(f'{manifest}: invalid plugin {entry!r}.')
            subpath = Path(*relative.parts)
            checkout = plugin_cache().joinpath(*parts).with_suffix('') if parts[-1].endswith('.git') \
                else plugin_cache().joinpath(*parts)
            specs.append((url, checkout, subpath))
        else:
            raise ValueError(f'{manifest}: each plugin must be a local path or {{"repo": ..., "path": ...}}.')
    return specs


def _update_checkout(url, checkout):
    if not (checkout / '.git').is_dir():
        checkout.parent.mkdir(parents=True, exist_ok=True)
        terminal.emit_info(f"Cloning plugin repository {url}")
        subprocess.run(['git', 'clone', '--depth', '1', url, str(checkout)], check=True, timeout=600)
    else:
        subprocess.run(['git', '-C', str(checkout), 'fetch', '--depth', '1', 'origin', 'HEAD'],
                       check=True, timeout=600)
        subprocess.run(['git', '-C', str(checkout), 'reset', '--hard', '--quiet', 'FETCH_HEAD'],
                       check=True, timeout=60)


def plugin_dirs(directory, workspace, update=False):
    """Resolve a profile's plugin folders, cloning missing git sources and updating them when asked."""
    folders, updated = [], set()
    for spec in _plugin_specs(directory, workspace):
        if len(spec) == 3:
            url, checkout, subpath = spec
            if checkout not in updated and (update or not (checkout / '.git').is_dir()):
                _update_checkout(url, checkout)
                updated.add(checkout)
            folder = checkout / subpath
        else:
            folder = spec[0]
        if not folder.is_dir():
            raise ValueError(f'Plugin folder does not exist: {folder} (from {directory / "plugins.json"}).')
        folders.append(folder)
    return folders


def update_plugins(config):
    """Update every profile's git plugin sources; used by dev init and dev repo sync."""
    root = profiles_root()
    for directory in sorted(root.iterdir() if root.is_dir() else []):
        if directory.is_dir() and PROFILE_NAME.match(directory.name) and (directory / 'plugins.json').is_file():
            for folder in plugin_dirs(directory, dev_config.get_base_path(config), update=True):
                terminal.emit_ok(f"{directory.name} plugin ready: {folder}")


def _profile_env(name, directory, profile, workspace):
    env = dict(os.environ, DEV_AI_PROFILE=name,
               COPILOT_SKILLS_DIRS=str(directory / 'skills'),
               COPILOT_CUSTOM_INSTRUCTIONS_DIRS=str(directory))
    for variable, value in environments.resolve({'env': profile.get('env') or {}}, workspace)['env'].items():
        if value is None:
            env.pop(variable, None)
        else:
            env[variable] = value
    return env


class Reads:  # pylint: disable=too-few-public-methods
    """The ADO and PR reads and writes the team commands take as `dev`. Each name is looked up in its home when it is
    used, so a test passes a fake `dev` instead, or patches the home."""

    HOMES = {**{name: ado_client for name in ('ado_request', 'ado_list_pages', 'authenticated_ado_user')},
             **{name: policies for name in ('fetch_pr_policy_evaluations', 'pr_policy_exclusions',
                                               'pr_policy_included')},
             **{name: pr for name in ('pr_presence', 'resolve_pr_context', 'pr_link')}}

    def __getattr__(self, name):
        if name not in self.HOMES:
            raise AttributeError(name)
        return getattr(self.HOMES[name], name)


def _team_metrics(config):
    """`now -> lines` of the team's improvement metrics (`team_metrics`), from `ai.teamLogs`, the work lists, and the
    live fix-squad reader."""
    def collect(now):
        from dev_cli.ai import stats  # pylint: disable=import-outside-toplevel
        return stats.collect(config.get('workLists'), config.get('ai', {}).get('teamLogs'),
                             expand_config_path, join.fix_squad_reader(config), now)
    return collect


def _heartbeat(config, dev, workspace, always=False):
    """`session_heartbeat.Heartbeat` when ai.teamTick has keepalive set (or `always`, for `ai off-hours` and
    `ai status-update`); else None."""
    if not (always or ((config.get('ai') or {}).get('teamTick') or {}).get('keepalive')):
        return None
    from dev_cli.ai import session_heartbeat  # pylint: disable=import-outside-toplevel
    return session_heartbeat.Heartbeat(config, dev, _agent_directories(profiles_root() / DEFAULT_PROFILE, workspace),
                                       _team_metrics(config), _hourly(config, dev))


def _team_command(config, arguments, workspace, dev):  # pylint: disable=too-many-return-statements
    """Run one of the team's commands, `ai <command> ...`, as `team_commands.TREE` lists them."""
    name, rest, ai = arguments[0], arguments[1:], config.get('ai', {})
    agents, expand, work_lists = _agent_directories(profiles_root() / DEFAULT_PROFILE, workspace), \
        expand_config_path, config.get('workLists')
    if name == 'app':
        return app.main(rest, teammate.aliases(ai.get('team', {}), agents))
    if name == 'teammate':
        return teammate.main(ai.get('team', {}), rest, workspace, agents, work_lists, expand, ai.get('teamTables'),
                             ai.get('teamGreeting'), dev_config.OVERRIDE_CONFIG_FILE)
    if name == 'stats':
        from dev_cli.ai import stats  # pylint: disable=import-outside-toplevel
        from dev_cli.ai import stats_downtime  # pylint: disable=import-outside-toplevel
        return stats.main(ai.get('team', {}), rest, agents, work_lists, expand,
                          metrics=_team_metrics(config),
                          downtime=lambda: stats_downtime.main(work_lists, expand, dev))
    if name == 'session-heartbeat':
        from dev_cli.ai import session_heartbeat  # pylint: disable=import-outside-toplevel
        return session_heartbeat.main(ai.get('team', {}), rest, workspace, agents, work_lists, expand,
                                      ai.get('teamTables'), heartbeat=_heartbeat(config, dev, workspace))
    if name == 'session-heartbeat-pager':
        from dev_cli.ai import session_heartbeat_pager  # pylint: disable=import-outside-toplevel
        return session_heartbeat_pager.main(config, rest)
    if name == 'work-monitor':
        from dev_cli.ai import work_monitor  # pylint: disable=import-outside-toplevel
        return work_monitor.main(ai.get('team', {}), ai.get('teamTick'), agents, work_lists, expand, rest, dev,
                                 metrics=_team_metrics(config), hourly=_hourly(config, dev))
    if name == 'proxy-monitor':
        from dev_cli.ai import proxy_monitor  # pylint: disable=import-outside-toplevel
        return proxy_monitor.main(config, rest)
    if name == 'call':
        from dev_cli.ai import proxy_monitor  # pylint: disable=import-outside-toplevel
        return proxy_monitor.call_main(config, rest)
    if name == 'off-hours':
        from dev_cli.ai import off_hours  # pylint: disable=import-outside-toplevel
        return off_hours.main(_heartbeat(config, dev, workspace, always=True), rest)
    if name == 'status-update':
        from dev_cli.ai import status_update  # pylint: disable=import-outside-toplevel
        return status_update.status_update(rest, _hourly(config, dev),
                                           lead=lambda: _heartbeat(config, dev, workspace, always=True).lead_session(),
                                           run_lint=lambda file: status_update.lint(
                                               ai.get('briefLint'), file, (ai.get('teamTick') or {}).get('state')))
    if name == 'blocked':
        from dev_cli.ai import blocked  # pylint: disable=import-outside-toplevel
        return blocked.main(ai.get('teamTick'), work_lists, expand, rest, dev, ai.get('team'))
    if name == 'pop':
        from dev_cli.ai import pop  # pylint: disable=import-outside-toplevel
        return pop.main(rest, ai.get('approvalPage'))
    from dev_cli.ai import summary_report  # pylint: disable=import-outside-toplevel
    return summary_report.main(ai.get('team', {}), ai.get('teamReport'), agents, expand, rest, work_lists,
                               _team_metrics(config))


def _hourly(config, dev):
    """Build the user's hourly update and send it to the relay's chat."""
    def build():
        from dev_cli.ai import status_update  # pylint: disable=import-outside-toplevel
        return status_update.Hourly(config, dev)
    return build


def _profiles(options):
    """Validate and return ai.profiles."""
    profiles = options.get('profiles', {})
    if not isinstance(profiles, dict):
        raise ValueError('ai.profiles must map profile names to objects.')
    tiers = _model_tiers(options)[0]
    owners = {}
    for name, profile in profiles.items():
        where = f'ai.profiles.{name}'
        if not PROFILE_NAME.match(name):
            raise ValueError(f'{where}: profile names may contain only letters, digits, "-" and "_".')
        if not isinstance(profile, dict) or set(profile) - PROFILE_OPTIONS:
            raise ValueError(f"{where} must be an object containing only {', '.join(sorted(PROFILE_OPTIONS))}.")
        if not isinstance(profile.get('command', ''), str):
            raise ValueError(f'{where}.command must be a string.')
        if not isinstance(profile.get('addWorkspace', True), bool):
            raise ValueError(f'{where}.addWorkspace must be true or false.')
        if 'defaultModel' in profile and profile['defaultModel'] not in tiers:
            raise ValueError(f"{where}.defaultModel must be one of: {', '.join(tiers)}.")
        if 'agent' in profile and (not isinstance(profile['agent'], str) or not profile['agent'].strip()):
            raise ValueError(f'{where}.agent must be a nonempty agent name.')
        environments.resolve({'env': profile.get('env') or {}}, Path.home())
        flags = profile.get('flags', [])
        if not isinstance(flags, list) or not all(isinstance(flag, str) and FLAG.match(flag) for flag in flags):
            raise ValueError(f'{where}.flags must be a list like ["-x", "--name"].')
        for flag in flags:
            if flag in RESERVED_FLAGS:
                raise ValueError(f'{where} cannot use {flag}, which dev ai or Copilot already uses.')
        for flag in flags:
            if flag in owners:
                raise ValueError(f'{where} and ai.profiles.{owners[flag]} both use {flag}.')
            owners[flag] = name
    return profiles


def _profile_flags(profiles):
    return {flag: name for name, profile in profiles.items() for flag in profile.get('flags', [])}


def _expand(value, workspace):
    return environments.resolve({'cwd': value}, workspace)['cwd']


def _setup_ghcopilot(skills):
    command = _copilot_command()
    if command:
        _verify_copilot(command)
    else:
        terminal.emit_info("Installing GitHub Copilot CLI using its native installer.")
        command = _install_copilot()
    terminal.emit_ok(f"Copilot CLI is runnable: {command}")
    if skills:
        _link_skills()
    terminal.emit_info(
        "Authentication was not changed or checked. Run copilot and use /login if sign-in is required.")
    return command


def _setup_claude(skills):
    raise NotImplementedError("Claude setup is not implemented yet. Choose ghcopilot or none.")


def _setup_none(skills):
    terminal.emit_info("AI setup disabled (ai.provider: none).")


PROVIDERS = {
    'ghcopilot': _setup_ghcopilot,
    'claude': _setup_claude,
    'none': _setup_none,
}
DEFAULT_PROVIDER = 'ghcopilot'


def provider_name(config):
    """Validate AI options and resolve the selected provider."""
    if not isinstance(config, dict):
        raise ValueError("Configuration must be an object.")
    options = config.get('ai', {})
    if not isinstance(options, dict) or set(options) - AI_OPTIONS:
        raise ValueError(f"ai must be an object containing only {', '.join(sorted(AI_OPTIONS))}.")
    provider = options.get('provider', DEFAULT_PROVIDER)
    if not isinstance(provider, str) or provider not in PROVIDERS:
        raise ValueError(f"ai.provider must be one of: {', '.join(PROVIDERS)}.")
    user = options.get('user')
    if user is not None and not (isinstance(user, str) and user.strip()):
        raise ValueError('ai.user must be the name the team\'s formats use for the user, such as "Alice".')
    host = options.get('teamHost', 'app')
    if host not in ('app', 'vscode'):
        raise ValueError('ai.teamHost must be "app" (the GitHub Copilot app) or "vscode" (the VS Code agent host).')
    teammate.HOST = host
    home = options.get('teamLocation', 'local')
    if not (isinstance(home, str) and teammate.LOCATION.fullmatch(home)) or home == teammate.CLOUD:
        raise ValueError('ai.teamLocation must be a plain lowercase name for this computer\'s workspace location, '
                         'such as "pc", and not "cloud".')
    teammate.HOME = home
    exempt = options.get('publicNameExempt', [])
    if not isinstance(exempt, list) or not all(isinstance(name, str) and name for name in exempt):
        raise ValueError('ai.publicNameExempt must be a list of roster IDs.')
    lint = options.get('briefLint')
    if lint is not None and (not isinstance(lint, str) or not lint):
        raise ValueError('ai.briefLint must be the path of the brief lint script.')
    focus = options.get('statusFocus')
    if focus is not None and not (
            isinstance(focus, dict) and set(focus) <= {'command', 'member'}
            and isinstance(focus.get('command'), list) and focus['command']
            and all(isinstance(part, str) and part for part in focus['command'])
            and isinstance(focus.get('member', ''), str)):
        raise ValueError('ai.statusFocus must be {"command": [<argument>, ...], "member": "<roster ID>"}.')
    _skills_enabled(options)
    _model_tiers(options)
    _profiles(options)
    teammate.roster(options.get('team', {}))
    return provider


def _model_tiers(options):
    """Return the tier-to-model map (built-ins plus ai.models), the default tier, and the continue tier."""
    configured = options.get('models', {})
    if not isinstance(configured, dict) or not all(
            isinstance(model, str) and model for model in configured.values()):
        raise ValueError('ai.models must map tier names to model names.')
    tiers = {**MODEL_TIERS, **configured}
    for option in ('defaultModel', 'continueModel'):
        tier = options.get(option)
        if tier is not None and tier not in tiers:
            raise ValueError(f"ai.{option} must be one of: {', '.join(tiers)}.")
    default = options.get('defaultModel')
    return tiers, default, options.get('continueModel', default)


def _model_arguments(options, arguments, defaults=True):
    """Replace a leading tier name with --model, falling back to ai.continueModel or ai.defaultModel."""
    tiers, tier, resume = _model_tiers(options)
    explicit = any(arg == '--model' or arg.startswith('--model=') for arg in arguments)
    if arguments and arguments[0] in tiers:
        if explicit:
            raise ValueError(f"Choose either the '{arguments[0]}' tier or --model, not both.")
        tier, arguments = arguments[0], arguments[1:]
    elif explicit or not defaults:
        tier = None
    elif _resumes(arguments, tiers):
        tier = resume
    return ([] if tier is None else ['--model', tiers[tier]]), arguments


def _resumes(arguments, tiers):
    """Whether a launch resumes a session: a leading -c/--continue after any tier, or -r/--resume before `--`.

    A prompt value such as `-p -r` is text, not a flag.
    """
    head = arguments[:arguments.index('--')] if '--' in arguments else arguments
    if head and head[0] in tiers:
        head = head[1:]
    prompts = {*PROMPT_FLAGS, '-i', '--interactive'}
    return bool(head) and (head[0] in CONTINUE_FLAGS or any(
        arg.split('=', 1)[0] in ('-r', '--resume') and (index == 0 or head[index - 1] not in prompts)
        for index, arg in enumerate(head)))


def _selected_agent(profile, arguments):
    """Return the custom agent a launch selects: an explicit --agent, else the profile's agent."""
    for index, argument in enumerate(arguments):
        if argument.startswith('--agent='):
            return argument.split('=', 1)[1]
        if argument == '--agent' and index + 1 < len(arguments):
            return arguments[index + 1]
    return profile.get('agent')


def _agent_directories(directory, workspace):
    """Agent folders in Copilot's precedence order: a personal agent overrides profile and workspace agents."""
    return [Path.home() / '.copilot' / 'agents', directory / '.github' / 'agents', workspace / '.github' / 'agents']


def _agent_pins_model(agent, directories):
    """Whether the agent's file sets `model:` in its front matter, which Copilot then uses."""
    return 'model' in teammate.front_matter(agent, directories)


def setup_ai(config):
    """Run the selected provider's setup, reporting unavailable providers explicitly."""
    try:
        provider = provider_name(config)
        PROVIDERS[provider](_skills_enabled(config.get('ai', {})))
        if provider == 'ghcopilot' and _skills_enabled(config.get('ai', {})):
            update_plugins(config)
        return 0
    except (OSError, ValueError, RuntimeError, http.client.HTTPException, subprocess.SubprocessError) as error:
        terminal.emit_error(f"AI setup failed: {error}")
        return 1


def _profile_argument(arguments, profiles):
    """Split a leading profile selector (--profile NAME, --profile=NAME, or a profile flag) from the arguments."""
    if arguments[:1] == ['--profile']:
        if len(arguments) < 2:
            raise ValueError('--profile requires a profile name.')
        return arguments[1], arguments[2:]
    if arguments and arguments[0].startswith('--profile='):
        return arguments[0].split('=', 1)[1], arguments[1:]
    flags = _profile_flags(profiles)
    if arguments and arguments[0] in flags:
        return flags[arguments[0]], arguments[1:]
    return None, arguments


def _add_arguments(arguments):
    """Parse `--add-env [NAME] [--add-flag FLAG]...`."""
    name, flags, rest = None, [], arguments[1:]
    while rest:
        if rest[0] == '--add-flag':
            if len(rest) < 2:
                raise ValueError('--add-flag requires a flag such as -x.')
            flags.append(rest[1])
            rest = rest[2:]
        elif name is None and not rest[0].startswith('-'):
            name, rest = rest[0], rest[1:]
        else:
            raise ValueError(f'Unexpected argument {rest[0]!r}; use: ai --add-env NAME [--add-flag -x].')
    return name, flags


def add_profile(config, arguments):
    """Register a profile with --NAME and any extra flags, and create its configuration folder."""
    name, flags = _add_arguments(arguments)
    if name is None:
        if not sys.stdin.isatty():
            raise ValueError('Profile name required: ai --add-env NAME [--add-flag -x].')
        try:
            name = input('Profile name (also usable as --NAME): ').strip()
            short = input('Extra flag, e.g. -x (Enter for none): ').strip()
        except EOFError as error:
            raise ValueError('Profile name required: ai --add-env NAME [--add-flag -x].') from error
        flags += [short] if short else []
    if name == DEFAULT_PROFILE or not PROFILE_NAME.match(name):
        raise ValueError(f'Invalid profile name {name!r}; use letters, digits, "-" and "_", not "default".')
    override = load_jsonc(dev_config.OVERRIDE_CONFIG_FILE) if dev_config.OVERRIDE_CONFIG_FILE.is_file() else {}
    profiles = {**config.get('ai', {}).get('profiles', {}), **override.get('ai', {}).get('profiles', {})}
    profile = dict(profiles.get(name, {}))
    wanted = list(dict.fromkeys([*profile.get('flags', []), f'--{name}', *flags]))
    profile['flags'] = wanted
    candidate = {**config.get('ai', {}), 'profiles': {**profiles, name: profile}}
    _profiles(candidate)
    for flag in wanted:
        if flag in CONTINUE_FLAGS:
            terminal.emit_warn(f"{flag} now selects the {name} profile; use --continue to continue a session.")
    override['ai'] = {**override.get('ai', {}),
                      'profiles': {**override.get('ai', {}).get('profiles', {}), name: profile}}
    dev_config.save_config(override)
    directory = profiles_root() / name
    (directory / 'skills').mkdir(parents=True, exist_ok=True)
    (directory / '.github' / 'instructions').mkdir(parents=True, exist_ok=True)
    terminal.emit_ok(f"Profile {name} uses {directory}; launch it with {' or '.join('ai ' + flag for flag in wanted)}.")
    return 0


def _launch_command(config, requested, arguments, workspace):
    """Resolve the profile's launch; return (command, run options)."""
    options = config.get('ai', {})
    profiles = _profiles(options)
    name = DEFAULT_PROFILE if requested is None else requested
    directory = profiles_root() / name
    if requested is not None and (not PROFILE_NAME.match(name)
                                  or (name not in profiles and not directory.is_dir())):
        raise ValueError(f"Unknown AI profile {name!r}; add it with ai --add-env {name}.")
    profile = profiles.get(name, {})
    launch, plugins = {}, []
    if directory.is_dir() or name in profiles:
        launch['env'] = _profile_env(name, directory, profile, workspace)
        for folder in plugin_dirs(directory, workspace):
            plugins += ['--plugin-dir', str(folder)]
    if 'defaultModel' in profile:
        options = {**options, 'defaultModel': profile['defaultModel']}
    explicit_agent = _selected_agent({}, arguments) is not None
    # Copilot restores a resumed session's own agent and model, so ai adds neither unless the launch names one.
    resumed = not explicit_agent and _resumes(arguments, _model_tiers(options)[0])
    selected = _selected_agent(profile, arguments)
    # A model in the agent's front matter beats ai's default tier; an explicit tier or --model still wins.
    pinned = bool(selected) and _agent_pins_model(selected, _agent_directories(directory, workspace))
    model, arguments = _model_arguments(options, arguments, defaults=not (resumed or pinned))
    if arguments and arguments[0] == '-c':
        arguments = ['--continue', *arguments[1:]]
    if 'command' in profile:
        command = _expand(profile['command'], workspace)
    else:
        command = _copilot_command()
        if not command:
            command = _setup_ghcopilot(_skills_enabled(options))
    mode = [] if any(arg in MODE_FLAGS or arg.startswith('--mode=') for arg in arguments) \
        else ['--mode', 'interactive']
    agent = [] if not profile.get('agent') or explicit_agent or resumed else ['--agent', profile['agent']]
    add_dir = ['--add-dir', str(workspace)] if profile.get('addWorkspace', True) else []
    if (directory / '.github' / 'agents').is_dir():
        add_dir += ['--add-dir', str(directory)]
    return [command, '--allow-all', *mode, *model, *agent, *add_dir, *plugins, *arguments], launch


def run_chat(config, arguments, workspace):
    """Bootstrap the configured chat CLI, and launch it from the workspace root."""
    try:
        provider = provider_name(config)
        if provider == 'none':
            raise ValueError("AI is disabled. Set ai.provider to ghcopilot in dev_config.json.")
        if provider == 'claude':
            raise NotImplementedError("Claude chat is not implemented yet. Choose ghcopilot.")
        workspace = Path(workspace)
        if not workspace.is_dir():
            raise ValueError(f"Workspace root does not exist or is not a directory: {workspace}")
        profiles = _profiles(config.get('ai', {}))
        if arguments[:1] == ['team']:
            arguments, notice = commands.translate(list(arguments))
            print(notice, file=sys.stderr, flush=True)
        if arguments[:1] in (['-h'], ['--help']):
            print(commands.help_text(), flush=True)  # before Copilot's own help, which it runs next
        elif arguments[:1] and arguments[0] in commands.NAMES:
            return _team_command(config, list(arguments), workspace, Reads())
        if arguments[:1] == ['--add-env']:
            return add_profile(config, list(arguments))
        requested, arguments = _profile_argument(list(arguments), profiles)
        command, launch = _launch_command(config, requested, arguments, workspace)
        return subprocess.run(command, cwd=workspace, check=False, **launch).returncode
    except (OSError, ValueError, RuntimeError, http.client.HTTPException, subprocess.SubprocessError) as error:
        terminal.emit_error(f"AI chat failed: {error}")
        return 1
    except KeyboardInterrupt:
        return 130

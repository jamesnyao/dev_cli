"""List or switch named development environments."""

import argparse
import json
import os
import sys

from dev_cli.core import environments
from dev_cli.core import dev_config
from dev_cli.core import terminal


def register(subparsers):
    parser = subparsers.add_parser(
        'set', help='Switch this shell to a named environment from dev_config.json (no name lists them)')
    parser.add_argument('name', nargs='?', help='Environment name')
    parser.add_argument('--quiet', action='store_true', help='Do not print a confirmation line')
    parser.add_argument('--shell', choices=environments.SHELLS, help=argparse.SUPPRESS)


def run(args):
    """List named environments, or emit shell code that switches to one.

    The `dev` shell function (installed by the dev_cli profiles) appends
    `--shell` and evaluates the output, because a child process cannot change
    the calling shell's variables or directory.
    """
    try:
        config = dev_config.load_config()
    except (OSError, json.JSONDecodeError) as error:
        terminal.emit_error(f"Could not read config: {error}")
        return 1
    envs = config.get('environments') or {}
    if not args.name:
        if not envs:
            terminal.emit_info("No environments configured. Add an \"environments\" map to "
                               f"{dev_config.OVERRIDE_CONFIG_FILE}.")
            return 0
        current = os.environ.get('DEV_ENV')
        for name in sorted(envs):
            marker = '*' if name == current else ' '
            description = envs[name].get('description', '') if isinstance(envs[name], dict) else ''
            print(f"{marker} {name:<16} {description}".rstrip())
        return 0
    if args.name not in envs:
        terminal.emit_error(f"Unknown environment '{args.name}'. Available: {', '.join(sorted(envs)) or '(none)'}")
        return 1
    if not args.shell:
        terminal.emit_error("`dev set <name>` must run through the dev shell function; open a new shell after `dev "
                            "init`.")
        return 1
    try:
        resolved = environments.resolve(envs[args.name], dev_config.get_base_path(config))
    except ValueError as error:
        terminal.emit_error(f"Environment '{args.name}': {error}")
        return 1
    for entry in resolved['path']:
        if not os.path.isdir(entry):
            terminal.emit_warn(f"PATH entry does not exist: {entry}")
    script = environments.render(args.name, resolved, args.shell)
    if not args.quiet:
        description = envs[args.name].get('description') or args.name
        message = f"[OK] {args.name}: {description}"
        if args.shell == 'pwsh':
            script += f"Write-Host {environments.pwsh_quote(message)}\n"
        else:
            script += f"printf '%s\\n' {environments.sh_quote(message)}\n"
    sys.stdout.write(script)
    return 0

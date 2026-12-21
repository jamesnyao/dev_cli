"""Read merged configuration values and selected checkout paths."""

import json

from dev_cli.core import checkouts
from dev_cli.core import dev_config
from dev_cli.core import terminal


def register(subparsers):
    parser = subparsers.add_parser('config', help='Read values from the dev_config.json file')
    parser.set_defaults(config_help=parser.print_help)
    actions = parser.add_subparsers(dest='config_command')
    config_get_p = actions.add_parser('get', help='Print a dotted-path value (e.g. identity.gitEmail)')
    config_get_p.add_argument('key')
    context_p = actions.add_parser('context', help='Show selected checkout and state paths')
    context_p.add_argument('--field', choices=['toolRoot', 'primaryRoot', 'privateRoot', 'configFile', 'stateDir'])


def run(args):
    if args.config_command == 'get':
        return cmd_config_get(args)
    if args.config_command == 'context':
        return cmd_config_context(args)
    args.config_help()
    return 0


def cmd_config_get(args):
    """Print a dotted-path value from the merged config (e.g. `identity.gitEmail`):
    SAMPLE_CONFIG_FILE (dev_cli/dev_config.json) overridden by
    OVERRIDE_CONFIG_FILE (the selected private checkout's dev_config.json).

    Lets non-Python callers (shell/PowerShell setup scripts) read the same
    config dev.py uses, instead of hardcoding personal values. Exits 1 with
    no output if the key is missing anywhere, so callers can fall
    back to a generic default.
    """
    try:
        config = dev_config.load_config()
    except (OSError, json.JSONDecodeError) as error:
        # Quiet only for a missing key: a config that can't be read or parsed is a setup error to fix.
        detail = f'{error.filename}: {error.strerror}' if isinstance(error, OSError) and error.filename else error
        terminal.emit_error(f"Can't read the dev config ({detail}); fix that file, then rerun.")
        return 1
    value = config
    for part in args.key.split('.'):
        if isinstance(value, dict) and part in value:
            value = value[part]
        else:
            return 1
    if value is None:
        return 1
    print(value if isinstance(value, str) else json.dumps(value))
    return 0


def cmd_config_context(args):
    """Print derived checkout paths without exposing configuration values."""
    context = checkouts.resolve_context(dev_config.SCRIPT_DIR)
    paths = {
        'toolRoot': str(context.tool_root),
        'primaryRoot': str(context.primary_root),
        'privateRoot': str(context.private_root),
        'configFile': str(context.config_file),
        'stateDir': str(context.state_dir),
    }
    print(paths[args.field] if args.field else json.dumps(paths, indent=2))
    return 0

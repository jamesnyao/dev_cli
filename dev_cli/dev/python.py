"""`dev python`: the configured Python runtime."""

from dev_cli.core import runtime
from dev_cli.dev import cli  # pylint: disable=cyclic-import


def register(subparsers):
    python_parser = subparsers.add_parser('python', help='Manage the configured Python runtime')
    python_sub = python_parser.add_subparsers(dest='python_command', required=True)
    python_sub.add_parser('path', help='Print the managed Python directory for PATH')
    python_sub.add_parser('update', help='Install the exact pythonVersion in dev_config.json')


def run(args):
    return cmd_python(args)


def cmd_python(args):
    """Use the exact configured Python, never an interpreter discovered on PATH."""
    if args.python_command == 'path':
        print(runtime.python_bin())
    else:
        cli.emit_ok(f"Configured Python is ready: {runtime.ensure_python()}")
    return 0

"""Launch team members from the ai.team roster: print launch specs, or run members in terminals."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys

MEMBER_FIELDS = ('contextTier', 'kickoff')


def roster(options):
    """Return ai.team, a map of agent ID to launch spec, after checking each spec has exactly the member fields."""
    if not isinstance(options, dict) or not all(
            isinstance(spec, dict) and sorted(spec) == sorted(MEMBER_FIELDS)
            and all(isinstance(value, str) and value for value in spec.values()) for spec in options.values()):
        raise ValueError(f"ai.team must map agent IDs to objects with the text fields {', '.join(MEMBER_FIELDS)}.")
    return options


def front_matter(agent, directories):
    """The top-level `key: value` front matter of the first `<agent>.agent.md` in the directories, or {}."""
    for directory in directories:
        path = Path(directory) / f'{agent}.agent.md'
        if not path.is_file():
            continue
        lines, fields = path.read_text(encoding='utf-8-sig').splitlines(), {}
        for line in lines[1:] if lines[:1] == ['---'] else []:
            if line.strip() == '---':
                break
            key, separator, value = line.partition(':')
            if separator and value.strip() and not line[:1].isspace():
                fields[key.strip()] = value.strip()
        return fields
    return {}


def members(options, agents, selected):
    """The selected members' full specs: her name, agent display name, model, and effort come from her agent file."""
    team, specs = {}, roster(options)
    unknown = [member for member in selected if member not in specs]
    if unknown:
        raise ValueError(f"Unknown team member {', '.join(unknown)}; choose from {', '.join(specs) or 'none'}.")
    for member in selected:
        fields = front_matter(member, agents)
        if not fields.get('name'):
            raise ValueError(f"Team member {member} needs an agent file {member}.agent.md with a name.")
        team[member] = {'name': fields['name'].rpartition(' - ')[2], 'agent': fields['name'],
                        'model': fields.get('model'), 'reasoningEffort': fields.get('reasoning-effort'),
                        **specs[member]}
    return team


def newest_session(sessions, spec):
    """The resume ID of the most recently used Copilot session named after the member or her agent."""
    labels = {spec['name'].casefold(), spec['agent'].casefold()}
    named = [entry for entry in sessions
             if str(entry.get('name', '')).casefold() in labels and entry.get('resumeId')]
    return max(named, key=lambda entry: entry.get('modifiedAt', ''), default={}).get('resumeId')


def launch_arguments(member, spec, session=None):
    """`ai` arguments that run a member: resume her session, else start one with her kickoff prompt.

    Her agent file pins her model and reasoning effort, so only the context tier is passed.
    """
    pinned = ['--agent', member, '--context', spec['contextTier']]
    return [*pinned, f'--resume={session}'] if session else [*pinned, '-i', spec['kickoff']]


def _tabs(selected, team, workspace, dev, resume):
    """One Windows Terminal call with a tab per member, each running `ai team start` from the workspace.

    Tabs carry only plain tokens: wt splits commands on `;` and drops quotes, so prompts never pass through it.
    """
    terminal = shutil.which('wt')
    if not terminal:
        raise ValueError('ai team up needs Windows Terminal (wt); elsewhere run ai team start <member> per terminal.')
    command = [terminal, '-w', 'team']
    for member in selected:
        command += [*([';'] if len(command) > 3 else []), 'new-tab', '--title', team[member]['name'],
                    '-d', str(workspace), sys.executable, str(Path(dev.__file__).resolve()),
                    'ai', '--', 'team', 'start', member, *(['--resume'] if resume else [])]
    return command


def main(options, arguments, workspace, dev, agents, sessions, launch):
    """Run `ai team specs|start|up`.

    `agents` are the agent directories in Copilot's precedence order, `sessions()` lists Copilot sessions, and
    `launch(arguments)` runs ai in this terminal.
    """
    parser = argparse.ArgumentParser(prog='ai team', description='Launch team members from the ai.team roster.')
    actions = parser.add_subparsers(dest='action', required=True)
    specs = actions.add_parser('specs', help="Print each member's launch spec")
    specs.add_argument('--json', action='store_true', help='Print JSON, for creating Copilot app sessions')
    start = actions.add_parser('start', help='Run a member in this terminal, starting a session with her kickoff')
    start.add_argument('member', help='Agent ID, such as alpha')
    up = actions.add_parser('up', help='Open a Windows Terminal tab running ai team start for each member')
    up.add_argument('members', nargs='*', help='Agent IDs (default: everyone)')
    # Copilot's session list mixes CLI, live app, and archived app sessions, so resuming one is opt-in.
    for action, run in ((start, 'the ai arguments'), (up, 'the wt command')):
        action.add_argument('--resume', action='store_true',
                            help="Resume the member's most recently used session instead, if she has one")
        action.add_argument('--dry-run', action='store_true', help=f'Print {run} instead of running it')
    args = parser.parse_args(arguments)
    selected = [args.member] if args.action == 'start' else getattr(args, 'members', None) or list(roster(options))
    team = members(options, agents, selected)
    if args.action == 'specs':
        if args.json:
            print(json.dumps([{'id': member, **spec} for member, spec in team.items()], indent=2))
        for member, spec in [] if args.json else team.items():
            print('  '.join([member, spec['agent'], spec['model'] or '-', spec['reasoningEffort'] or '-',
                             spec['contextTier']]))
        return 0
    if args.action == 'start':
        spec = team[args.member]
        arguments = launch_arguments(args.member, spec, newest_session(sessions(), spec) if args.resume else None)
        if args.dry_run:
            print(subprocess.list2cmdline(['ai', *arguments]))
            return 0
        return launch(arguments)
    command = _tabs(selected, team, workspace, dev, args.resume)
    if args.dry_run:
        print(subprocess.list2cmdline(command))
        return 0
    return subprocess.run(command, check=False).returncode

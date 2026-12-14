"""Launch team members from the ai.team roster: print launch specs, or run members in terminals."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import app_bridge

MEMBER_FIELDS = ('contextTier', 'kickoff')


def _valid(spec):
    return (isinstance(spec, dict) and set(MEMBER_FIELDS) <= set(spec) <= {*MEMBER_FIELDS, 'scheduled'}
            and all(isinstance(spec[field], str) and spec[field] for field in MEMBER_FIELDS)
            and isinstance(spec.get('scheduled', False), bool))


def roster(options):
    """Return ai.team, a map of agent ID to launch spec, after checking each spec's fields.

    `scheduled: true` marks a member whose app session must keep an active automation, such as a recurring check.
    """
    if not isinstance(options, dict) or not all(_valid(spec) for spec in options.values()):
        raise ValueError(f"ai.team must map agent IDs to objects with the text fields {', '.join(MEMBER_FIELDS)} "
                         "and an optional true or false scheduled.")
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
        title, _, name = fields['name'].rpartition(' - ')
        team[member] = {'name': name, 'title': title or name, 'agent': fields['name'],
                        'model': fields.get('model'), 'reasoningEffort': fields.get('reasoning-effort'),
                        **specs[member]}
    return team


def identities(options, agents):
    """Map each roster member who has an agent file to her name and title, both read from that file."""
    present = [member for member in roster(options) if front_matter(member, agents).get('name')]
    return {member: {'name': spec['name'], 'title': spec['title']}
            for member, spec in members(options, agents, present).items()}


def aliases(found):
    """Map each member's ID and first name (casefolded) to her agent ID and session title, for `ai app`."""
    return {alias.casefold(): (member, spec['title']) for member, spec in found.items()
            for alias in (member, spec['name'])}


def newest_session(sessions, spec):
    """The resume ID of the most recently used Copilot session named after the member's title, name, or agent."""
    labels = {spec['title'].casefold(), spec['name'].casefold(), spec['agent'].casefold()}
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


def _owner(row, team):
    """The member an app session belongs to: by its agent, else by its "Title - Name" or plain name."""
    if row.get('agent') in team:
        return row['agent']
    label = app_bridge.label(row).casefold()
    return next((member for member, spec in team.items()
                 if label in (spec['title'].casefold(), spec['agent'].casefold(), spec['name'].casefold())
                 or label.rpartition(' - ')[2] == spec['name'].casefold()), None)


def _activity(row):
    if row.get('is_running') == 0:
        return 'stopped'
    status = row.get('status', {})
    return 'waiting' if status.get('awaiting_user_input') else status.get('activity', {}).get('status', '?')


def _drift(member, spec, row):
    """What differs between a member's app session and her launch spec; only her title is a healthy label."""
    wanted = {'agent': member, 'model': spec['model'], 'reasoning_effort': spec['reasoningEffort'],
              'context_tier': spec['contextTier']}
    found = [f"{key} {row.get(key) or '-'} (want {value})" for key, value in wanted.items()
             if value and 'agent' in row and row.get(key) != value]
    if row.get('remote_control_enabled') == 0:
        found.append('remote control off (want on)')
    if row.get('auto_approve') == 0:
        found.append('auto-approve off (want on)')
    if spec.get('scheduled') and 'schedules' in row and all(item.endswith(' paused') for item in row['schedules']):
        found.append('no active schedule (want one)')
    if app_bridge.label(row) != spec['title']:
        found.append(f"title {app_bridge.label(row)!r} (want {spec['title']!r})")
    return found


def _same_path(first, second):
    return os.path.normcase(os.path.normpath(first)) == os.path.normcase(os.path.normpath(second))


def _archivable(row, workspace):
    """A stale session is safe to archive only when it is a stopped folder session in the workspace that no session
    created or coordinates: archiving removes a session's worktree, and a child may hold another's work.
    """
    status = row.get('status', {})
    return (_activity(row) == 'stopped' and status.get('session_type') == 'folder'
            and _same_path(row.get('path') or '', workspace)
            and not any(row.get(key) or status.get(key) for key in (
                'creator_session_id', 'coordinating_creator_session_id', 'parent_session_id')))


def check(team, archive_stale, workspace):
    """Print each member's live app session and its drift from the roster; return 1 when anything is off.

    `github session list` decides which sessions exist; the app's database adds the settings it does not print.
    With `archive_stale`, archive members' stale sessions that `_archivable` allows; the rest are only reported.
    """
    github = app_bridge.github_command()
    rows = app_bridge.list_sessions(github)
    stored = app_bridge.settings([row['id'] for row in rows])
    for row in rows:
        row.update(stored.get(row['id'], {}), status=app_bridge.session_status(github, row['id']))
    owned = {member: [] for member in team}
    extras = []
    for row in rows:
        owner = _owner(row, team)
        (owned[owner] if owner else extras).append(row)
    problems = 0
    if rows and not stored:
        print('note: app settings unavailable; data.db was not found')
        problems += 1
    for member, spec in team.items():
        # Her session is the running one, else the newest; any others are stale duplicates.
        mine = sorted(owned[member], key=lambda row: (row.get('is_running') == 1, row.get('created_at', '')))
        if not mine:
            print(f'{member}  missing')
            problems += 1
            continue
        row, stale = mine[-1], mine[:-1]
        drift = _drift(member, spec, row)
        print('  '.join([member, 'drift' if drift else 'ok', row['id'][:8], _activity(row),
                         row.get('model') or '?', row.get('reasoning_effort') or '?', row.get('context_tier') or '?',
                         'auto-approve ' + {1: 'on', 0: 'off'}.get(row.get('auto_approve'), '?'),
                         'remote ' + {1: 'on', 0: 'off'}.get(row.get('remote_control_enabled'), '?'),
                         'schedule ' + (', '.join(row.get('schedules') or []) or '-'), app_bridge.label(row)]))
        for item in drift:
            print(f'  {item}')
        extras += [{**entry, 'stale': member} for entry in stale]
        problems += len(drift)
    for row in extras:
        stale = row.get('stale') and _archivable(row, str(workspace))
        archived = stale and archive_stale and app_bridge.archive(github, row['id']).returncode == 0
        print('  '.join(['archived' if archived else 'stale' if row.get('stale') else 'extra', row['id'],
                         _activity(row), app_bridge.label(row)]))
        problems += not archived
    return 1 if problems else 0


def main(options, arguments, workspace, dev, agents, sessions, launch):
    """Run `ai team specs|start|up|check`.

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
    checking = actions.add_parser('check', help="Compare each member's GitHub Copilot app session with the roster")
    checking.add_argument('--archive-stale', action='store_true',
                          help="Archive members' extra app sessions that are not running")
    args = parser.parse_args(arguments)
    selected = [args.member] if args.action == 'start' else getattr(args, 'members', None) or list(roster(options))
    team = members(options, agents, selected)
    if args.action == 'check':
        return check(team, args.archive_stale, workspace)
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

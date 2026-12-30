"""The team's `ai` commands: their tree, the help that prints it, and the old `ai team ...` names they replace.

Each service is named for what it watches, then its role (`work-monitor`, `session-heartbeat-pager`), and the same
name is its Windows task and the opening of its messages. The old `ai team ...` commands keep working, with a
`renamed:` line on stderr, through `RENAMED_UNTIL`.
"""

from collections.abc import Iterable, Sequence
from datetime import date
import os

RENAMED_UNTIL = date(2026, 12, 25)
# The Copilot runtime names the session whose tool shell runs a command.
SESSION_ENV = 'COPILOT_AGENT_SESSION_ID'

TREE = (
    ('session-heartbeat', 'run | status | install | uninstall',
     'keeps every session alive and sends your status updates each minute; runs the monitors every 5 minutes'),
    ('session-heartbeat-pager', 'run | status | install | uninstall',
     'pages its watchers if the heartbeat stops'),
    ('work-monitor', 'run | status',
     'checks work and teammates every 5 minutes: idle teammates, your list, PRs, rollouts, stale files'),
    ('proxy-monitor', 'run | status',
     'checks that what you saw on a call matches what was sent'),
    ('call', 'status | set | clear',
     "who's on your call, from proxy's joined and left lines"),
    ('off-hours', 'status | dry-run',
     "says whether it's off hours, and why"),
    ('blocked', 'list | todo | add | where | blocks | move | done | drop | check',
     'your list of everything waiting on you'),
    ('pop', 'list | arm | watch | check | verify | key (add | list | revoke)',
     'approve pushes from your phone with your passkey'),
    ('status-update', 'list | add | send | lint | focus',
     'the lines in your 5- and 45-minute updates'),
    ('summary-report', 'draft',
     'drafts the end-of-day report'),
    ('teammate', 'list | check | kickoff | set | ack | presence | greet | wake',
     "runs teammates' sessions: start, check, reload, wake"),
    ('stats', 'team | cost | downtime',
     'team health: activity, spend, waiting time'),
    ('app', 'list | send | log',
     'message any app session'),
)
NAMES = {name for name, _, _ in TREE}

# Each old `ai team <verb>` and the new command and verb it runs; `check --repair`, `tick --new`, `hours --dry-run`,
# `brief --check` and `report --hourly [--send]` are decided by their flags in `translate`.
OLD: dict[str, tuple[str, str | None]] = {
    'specs': ('teammate', 'list'), 'check': ('teammate', 'check'), 'kickoff': ('teammate', 'kickoff'),
    'set-session': ('teammate', 'set'), 'ack': ('teammate', 'ack'), 'presence': ('teammate', 'presence'),
    'greet': ('teammate', 'greet'), 'wake': ('teammate', 'wake'),
    'stats': ('stats', 'team'), 'cost': ('stats', 'cost'), 'downtime': ('stats', 'downtime'),
    'copilot-keepalive': ('session-heartbeat', None), 'keepalive-watch': ('session-heartbeat-pager', None),
    'tick': ('work-monitor', 'status'), 'hours': ('off-hours', 'status'),
    'order': ('blocked', None), 'box': ('pop', None),
    'update': ('status-update', 'add'), 'brief': ('status-update', 'lint'), 'report': ('summary-report', 'draft'),
}


def help_text() -> str:
    """The tree, with each command's verbs and purpose, as `ai -h` prints it above Copilot's own help."""
    width = max(len(name) for name, _, _ in TREE) + 2
    lines = ['Team commands (`ai <command> -h` for each):', '', 'ai']
    for name, verbs, purpose in TREE:
        lines += [f'  {name:<{width}}{verbs}', f'      {purpose}']
    return '\n'.join(lines + ['', 'Everything else goes to Copilot:', ''])


def _without(arguments: Iterable[str], *flags: str) -> list[str]:
    return [argument for argument in arguments if argument not in flags]


def translate(arguments: Sequence[str], today: date | None = None) -> tuple[list[str], str]:
    """(the new `ai` arguments, the `renamed:` notice) for an old `ai team ...` command line. After `RENAMED_UNTIL`,
    or for a verb that never existed, a ValueError names the new command instead."""
    old = list(arguments[1:])
    verb, rest = (old[0], old[1:]) if old else (None, [])
    if verb in (None, '-h', '--help'):
        new = ['-h']
    elif verb not in OLD:
        raise ValueError(f'ai team {verb} is not a command; see ai -h')
    else:
        command, new_verb = OLD[verb]
        if verb == 'check' and '--repair' in rest:
            command, new_verb, rest = 'session-heartbeat', 'run', _without(rest, '--repair')
        elif verb == 'tick' and '--new' in rest:
            new_verb, rest = 'run', _without(rest, '--new')
        elif verb == 'hours' and '--dry-run' in rest:
            new_verb, rest = 'dry-run', _without(rest, '--dry-run')
        elif verb == 'brief':
            rest = _without(rest, '--check')
        elif verb == 'report' and '--hourly' in rest:
            command = 'status-update'
            new_verb = 'send' if '--send' in rest else 'list'
            rest = _without(rest, '--hourly', '--send') if new_verb == 'send' else []
        new = [command, *([new_verb] if new_verb else []), *rest]
    named = ' '.join(new[:2]) if new != ['-h'] else '-h'
    if (today or date.today()) > RENAMED_UNTIL:
        raise ValueError(f'ai team {verb or ""} was renamed: use ai {named}'.replace('  ', ' '))
    return new, f'renamed: use ai {named}'


def dev_team(arguments: Sequence[str]) -> list[str]:
    """The `ai` arguments for `dev team <arguments>`: a new command's line passes through, and anything else is an old
    `ai team` line. `stats` is both, so it is the new command only with one of its own verbs."""
    name, rest = (arguments[0], arguments[1:]) if arguments else (None, [])
    new = name in NAMES and (name not in OLD or rest[:1] in (['team'], ['cost'], ['downtime'], ['-h'], ['--help']))
    return list(arguments) if new else ['team', *arguments]


def refuse_session(command: str) -> str | None:
    """Why a `run` may not go ahead here, or None. Each service's `run` is its scheduled, consuming pass: only the
    heartbeat or its task runs it, so a call from an agent session's shell is refused, and `status` is for anyone."""
    session = os.environ.get(SESSION_ENV)
    if session:
        return (f'ai {command} run is the scheduled pass, which only the heartbeat runs; this is session {session}. '
                f'Use ai {command} status')
    return None

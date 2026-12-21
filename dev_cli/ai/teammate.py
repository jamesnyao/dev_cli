"""The ai.team roster: launch specs for Copilot app sessions, session checks, and busy and idle stats."""

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import time

from dev_cli.ai import _commands as team_commands
from dev_cli.ai import _session_runtime as team_watchdog
from dev_cli.ai import app as app_bridge
from dev_cli.ai import session_heartbeat
from dev_cli.core import user as team_user

MEMBER_FIELDS = ('contextTier', 'kickoff')
HOST = 'app'  # ai.teamHost: the GitHub Copilot app, or 'vscode', the VS Code agent host
MEMBER_FLAGS = ('scheduled', 'onCall', 'remoteControl')
MODES = ('interactive', 'plan', 'autopilot')
LOCATIONS = ('local', 'cloud')
IDLE_GAP = timedelta(minutes=10)
PROBE_WAIT = timedelta(minutes=5)
PROBE_POLL = 10
RELOAD_LEAD = 'This is for {name}, not for {user}: your updated profile follows, word for word.'
RELOAD = ('That is the full text of your updated profile, which replaces the one you have. Read it in full and follow '
          'it from now on, then reply in one line with what changed for you.')


def _valid(spec):
    allowed = {*MEMBER_FIELDS, *MEMBER_FLAGS, 'area', 'name', 'mode', 'location', 'session', 'color'}
    return (isinstance(spec, dict) and set(MEMBER_FIELDS) <= set(spec) <= allowed
            and spec.get('mode', MODES[0]) in MODES and spec.get('location', LOCATIONS[0]) in LOCATIONS
            and (spec.get('location') == 'cloud') == (isinstance(spec.get('session'), str)
                                                      and bool(spec.get('session')))
            and all(isinstance(spec[field], str) and spec[field] for field in MEMBER_FIELDS)
            and all(field not in spec or (isinstance(spec[field], str) and bool(spec[field].strip())
                                          and len(spec[field].splitlines()) == 1) for field in ('area', 'name'))
            and all(isinstance(spec.get(flag, False), bool) for flag in MEMBER_FLAGS)
            and ('color' not in spec or (isinstance(spec['color'], str) and 1 <= len(spec['color']) <= 2
                                         and not spec['color'].isspace())))


def roster(options):
    """Return ai.team, a map of agent ID to launch spec, after checking each spec's fields.

    `scheduled: true` marks a member whose app session must keep an active automation, such as a recurring check.
    `onCall: true` marks a member who waits for someone between messages, such as a remote relay. Stats never flags
    either kind idle without a job. A local member's app session keeps remote control off unless `remoteControl:
    true` turns it on. `mode` is the session mode her app session must keep. `location: cloud` means
    her app chat runs on a cloud host, reachable while this computer is off, so it needs no remote control; a cloud
    host can't load our agent files, so her chat runs no custom agent and `session` names it by ID. `color` is her
    identity marker, one emoji such as a color square, shown before her ID in terminal output.
    """
    if not isinstance(options, dict) or not all(_valid(spec) for spec in options.values()):
        raise ValueError(f"ai.team must map agent IDs to objects with the text fields {', '.join(MEMBER_FIELDS)} "
                         f"and optional area and name (text), mode ({', '.join(MODES)}), "
                         f"location ({', '.join(LOCATIONS)}; cloud needs its session ID), color (one emoji), "
                         f"and {' and '.join(MEMBER_FLAGS)} "
                         f"(true or false).")
    return options


def agent_file(agent, directories):
    """The first `<agent>.agent.md` in the directories, in Copilot's precedence order, or None."""
    return next((Path(directory) / f'{agent}.agent.md' for directory in directories
                 if (Path(directory) / f'{agent}.agent.md').is_file()), None)


def front_matter(agent, directories):
    """The top-level `key: value` front matter of the first `<agent>.agent.md` in the directories, or {}."""
    path = agent_file(agent, directories)
    if not path:
        return {}
    lines, fields = path.read_text(encoding='utf-8-sig').splitlines(), {}
    for line in lines[1:] if lines[:1] == ['---'] else []:
        if line.strip() == '---':
            break
        key, separator, value = line.partition(':')
        if separator and value.strip() and not line[:1].isspace():
            fields[key.strip()] = value.strip()
    return fields


def members(options, agents, selected):
    """The selected members' full specs: her agent display name, model, and effort come from her agent file, whose
    name is her session name, the user's label: "Title (initial)" or any other label they give it. Her first name is
    her agent ID capitalized, or the roster's `name`. An agent file still named "Title - Name" gives both, and her
    session name is then "Title (initial)"."""
    team, specs = {}, roster(options)
    unknown = [member for member in selected if member not in specs]
    if unknown:
        raise ValueError(f"Unknown team member {', '.join(unknown)}; choose from {', '.join(specs) or 'none'}.")
    for member in selected:
        fields = front_matter(member, agents)
        if not fields.get('name'):
            raise ValueError(f"Team member {member} needs an agent file {member}.agent.md with a name.")
        agent = fields['name']
        title, _, name = agent.rpartition(' - ')
        if title:
            session = f'{title} ({name[:1]})'
        else:
            session, title, name = agent, re.sub(r' \(\w\)$', '', agent), member.capitalize()
        team[member] = {'name': name, 'title': title, 'sessionName': session, 'agent': agent,
                        'model': fields.get('model'), 'reasoningEffort': fields.get('reasoning-effort'),
                        **specs[member]}
        if specs[member].get('location') != 'cloud':
            # A session can start without its agent attached, so its first step reads the profile itself.
            path = agent_file(member, agents)
            team[member]['agentFile'] = str(path)
            team[member]['kickoff'] = f'First read your agent file in full ({path}) and follow it. ' + \
                specs[member]['kickoff']
    return team


def aliases(options, agents):
    """Map each member's ID and first name (casefolded) to her agent ID, for `ai app`. A first name wins over an ID
    it collides with, since a member renamed in place keeps her agent ID."""
    present = [member for member in roster(options) if front_matter(member, agents).get('name')]
    named = members(options, agents, present)
    return {**{member: member for member in named},
            **{spec['name'].casefold(): member for member, spec in named.items()}}


def _owner(row, team):
    """The member whose `session` is this one, else whose agent it runs; its name is the user's label and never
    decides it."""
    pinned = next((member for member, spec in team.items() if spec.get('session') == row.get('id')), None)
    return pinned or (row.get('agent') if row.get('agent') in team else None)


def _activity(row):
    """The app's live activity: busy, idle, or waiting for input. The database's is_running only says whether a
    session's process is resident, so a live session between turns can read 0 there.
    """
    status = row.get('status', {})
    return 'waiting' if status.get('awaiting_user_input') else status.get('activity', {}).get('status', '?')


def _scheduled(row):
    """Whether the session owns an unpaused automation; archiving a session deletes its automations for good."""
    return any(not item.endswith(' paused') for item in row.get('schedules') or [])


def _off_machine(location):
    """Whether the app's stored execution location is a host other than this computer: 'local', or JSON whose kind
    names the host, such as {"kind": "remote", "host_id": ...} for a GitHub sandbox chat."""
    try:
        location = json.loads(location)
    except (TypeError, ValueError):
        pass
    kind = location.get('kind') if isinstance(location, dict) else location
    return kind not in (None, 'local')


def _drift(member, spec, row):
    """What differs between a member's app session and her launch spec; any session name is fine."""
    cloud = spec.get('location') == 'cloud'
    # A cloud chat runs no custom agent and has no context tier; her profile reaches her in the kickoff.
    wanted = {'agent': None if cloud else member, 'model': spec['model'], 'reasoning_effort': spec['reasoningEffort'],
              'context_tier': None if cloud else spec['contextTier'], 'mode': spec.get('mode')}
    found = [f"{key} {row.get(key) or '-'} (want {value})" for key, value in wanted.items()
             if value and 'agent' in row and row.get(key) != value]
    if 'execution_location' in row and cloud != _off_machine(row['execution_location']):
        found.append(f"runs {'locally' if cloud else 'on a cloud host'} (want {spec.get('location', 'local')})")
    want_remote = bool(spec.get('remoteControl'))
    if row.get('remote_control_enabled') in (0, 1) and bool(row['remote_control_enabled']) != want_remote and not cloud:
        found.append(f"remote control {'off' if want_remote else 'on'} (want {'on' if want_remote else 'off'})")
    if row.get('auto_approve') == 0:
        found.append('auto-approve off (want on)')
    if spec.get('scheduled') and 'schedules' in row and not _scheduled(row):
        found.append('no active schedule (want one)')
    return found


def tables(paths, expand):
    """The `ai.teamTables` files' rows, by file name: each row of a markdown table with Name and Title columns, as
    a map of column to cell."""
    if not isinstance(paths, list) or not all(isinstance(path, str) and path for path in paths):
        raise ValueError('ai.teamTables must be a list of markdown file paths.')
    found = {}
    for path in map(Path, map(expand, paths)):
        if not path.is_file():
            raise ValueError(f'ai.teamTables file {path} does not exist.')
        rows, header = found.setdefault(path.name, []), None
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            cells = [cell.strip() for cell in line.strip().strip('|').split('|')]
            if not line.lstrip().startswith('|'):
                header = None
            elif header is None:
                header = cells
            elif {'Name', 'Title'} <= set(header) and not all(set(cell) <= set('-: ') for cell in cells):
                rows.append(dict(zip(header, cells)))
    return found


def tagged(team, member):
    """Her ID after her roster `color`, her identity marker in terminal output; just the ID without one."""
    color = (team.get(member) or {}).get('color')
    return f'{color} {member}' if color else member


def _column(team, member):
    """Her ID padded for a column, after her `color`, or after two spaces (an emoji's width) when anyone else on the
    roster has one, so the rows line up."""
    color = (team.get(member) or {}).get('color') or ('  ' if any(spec.get('color') for spec in team.values()) else '')
    return f'{color} {member:<8}' if color else f'{member:<8}'


def _first_name(cell):
    words = re.findall(r'\w+', cell)
    return words[0].casefold() if words else ''


def _table_drift(member, spec, rows_by_file):
    """Where a team table's row for the member (by its Id, else her first name) disagrees with her agent file's
    name, title, or session name, or is missing."""
    found = []
    for name, rows in rows_by_file.items():
        row = next((row for row in rows if row.get('Id', '').strip('`') == member), None) or next(
            (row for row in rows if _first_name(row['Name']) == spec['name'].casefold()), None)
        if row is None:
            found.append(f'{name}: no row for her')
            continue
        if _first_name(row['Name']) != spec['name'].casefold():
            found.append(f"{name}: name {row['Name']!r} (want {spec['name']!r})")
        wanted = {'Title': spec['title'], 'Session': spec['sessionName'], 'Color': spec.get('color') or ''}
        found += [f'{name}: {column.lower()} {row[column]!r} (want {value!r})' for column, value in wanted.items()
                  if column in row and row[column].strip('`') != value]
    return found


def newest_sessions(github, names, team=None):
    """Each named member's newest app session (her `session`, else one running her agent), with its stored
    settings, or None."""
    rows = app_bridge.list_sessions(github)
    stored = app_bridge.settings([row['id'] for row in rows])
    newest = {}
    for row in sorted(rows, key=lambda row: row.get('created_at', '')):
        member = _owner({'id': row['id'], 'agent': stored.get(row['id'], {}).get('agent')}, team or {})
        member = member or stored.get(row['id'], {}).get('agent')
        if member in names:
            newest[member] = {**row, **stored.get(row['id'], {})}
    return {name: newest.get(name) for name in names}


def _check_greeting(team, greeting):
    if not (isinstance(greeting, dict) and isinstance(greeting.get('message'), str) and greeting['message'].strip()
            and isinstance(greeting.get('except', []), list) and set(greeting.get('except', [])) <= set(team)):
        raise ValueError('ai.teamGreeting must be {"message": text, "except": [team member IDs]}.')


def greet(team, greeting, github):
    """Send `ai.teamGreeting`'s message to every idle member but its `except` list, each at the session running her
    agent; a busy one is skipped so her work isn't interrupted. Return 1 when any could not be reached."""
    _check_greeting(team, greeting)
    names = [member for member in team if member not in greeting.get('except', [])
             and team[member].get('location') != 'cloud']
    missed = 0
    for member, row in newest_sessions(github, names, team).items():
        activity = _activity({'status': app_bridge.session_status(github, row['id'])}) if row else None
        if activity and activity != 'idle':
            print(f"skipped  {member}  {row['id']}  {activity}")
            continue
        sent = row is not None and team_watchdog.send(github, row['id'], greeting['message'],
                                                      team_watchdog.TEAMMATE).returncode == 0
        print(f"{'asked' if sent else 'missed'}  {member}  {row['id'] if row else 'no session'}")
        missed += not sent
    return 1 if missed else 0


def _agent_name(event):
    """A subagent.selected event's agent display name, or None when the event selects a built-in agent, such as the
    explore agent a task tool starts, rather than the session's custom profile; only a custom selection carries
    `__copilotSelectedAgentBuiltin: false`. VS Code logs its own agent ID (`vscode-agent-<sha1>`) as agentName and the
    name as agentDisplayName; the app logs the name as agentName."""
    if event.get('__copilotSelectedAgentBuiltin') is not False:
        return None
    data = event.get('data') or {}
    return data.get('agentDisplayName') or data.get('agentName')


def _name_drift(member, spec, session):
    """A drift line when the session's last custom agent selection, from its events.jsonl, bound another agent file.
    The app resumes a session by that file's ID and reloads it, so a renamed display name needs no new session. A
    host that logs no ID is checked by display name, where an earlier "Title - Name" naming her still counts."""
    bound = name = None
    for event in team_watchdog.session_events(session_root() / session / 'events.jsonl', 'subagent.selected'):
        if _agent_name(event):
            bound, name = event.get('__copilotSelectedAgentDefinitionId'), _agent_name(event)
    if bound:
        return [] if bound == member else [f'runs agent {bound!r} (want {member!r}; recreate her session)']
    if name and name != spec['agent'] and name.rpartition(' - ')[2] != spec['name']:
        return [f"agent name {name!r} (want {spec['agent']!r}; recreate her session)"]
    return []


def _label_drift(spec, label):
    """A drift line when her agent file's name differs from her session's name, which the user sets."""
    return [] if label == spec['agent'] else [f"agent file name {spec['agent']!r} (want her session name {label!r})"]


def session_root():
    return Path(os.environ.get('COPILOT_HOME') or Path.home() / '.copilot') / 'session-state'


def ack_dir():
    """Where `ai teammate ack` records, one file per member, the agent file each member read and confirmed."""
    return Path.home() / '.dev_temp' / 'dev_cli' / 'team-acks'


def _content_id(path):
    """A short ID of the agent file's exact text, so an ack names what she read."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:12]


def _acked(member):
    """The member's recorded ack, or None when there is none or it cannot be read."""
    try:
        record = json.loads((ack_dir() / f'{member}.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    valid = isinstance(record, dict) and all(isinstance(record.get(key), str) for key in ('content', 'at'))
    return record if valid else None


def _profile_drift(member, agents):
    """A drift line until the member has acknowledged her current agent file: an app session keeps the agent file
    it started with, so she re-reads a changed one in full, confirms it, and records `ai teammate ack`."""
    path = agent_file(member, agents)
    if not path:
        return []
    record = _acked(member)
    if record and record['content'] == _content_id(path):
        return []
    since = f"changed since her ack at {record['at'][:16]}" if record else 'not acknowledged'
    return [f'agent file {since} (read it in full, confirm it, then `ai teammate ack {member}`)']


def kickoff(member, team, agents, github, send=None, reload=False):
    """A cloud member's first message: her agent file's body, which a cloud host can't load itself, then her roster
    kickoff with each `{session:<member>}` replaced by that member's live session ID. Send it to the `send` chat, or
    print it and, on Windows, copy it to the clipboard when the clipboard is available. With `reload`, the message is
    the body and a note to read it in full and confirm, for a profile changed since her kickoff; send it to whoever
    relays to her, since it never goes to her chat by default."""
    path = agent_file(member, agents)
    if not path:
        raise ValueError(f'Team member {member} has no agent file {member}.agent.md.')
    text = path.read_text(encoding='utf-8-sig')
    body = text.split('---', 2)[2].strip() if text.startswith('---') else text.strip()
    if reload:
        lead = RELOAD_LEAD.format(name=team[member].get('name', member), user=team_user.name())
        message, what = lead + '\n\n' + body + '\n\n' + RELOAD, 'updated profile'
    else:
        names = re.findall(r'\{session:(\w+)\}', team[member]['kickoff'])
        sessions = newest_sessions(github, names, team) if names else {}
        missing = [name for name in names if not sessions.get(name)]
        if missing:
            raise ValueError(f"No app session for {', '.join(missing)}, named in {member}'s kickoff.")
        message, what = body + '\n\n' + re.sub(r'\{session:(\w+)\}', lambda match: sessions[match.group(1)]['id'],
                                                 team[member]['kickoff']), 'kickoff'
    if send:
        result = app_bridge.send_message(github, send, message)
        print(f'sent {member} her {what} at {send}' if result.returncode == 0 else
              f'could not send {member} her {what} at {send}: {(result.stderr or result.stdout).strip()}')
        return result.returncode
    print(message)
    if os.name == 'nt':
        # The BOM marks the bytes as UTF-16 for clip, so curly quotes and dashes survive the paste.
        copied = subprocess.run(['clip'], input=('\ufeff' + message).encode('utf-16-le'), capture_output=True,
                                check=False)
        if copied.returncode:
            print('(the clipboard is unavailable here; copy the text above)')
    return 0


def probe(github, session, reply, root):
    """Ask the chat to send a nonce to the `reply` session and wait for it to arrive there: a message both ways."""
    nonce = f'probe-{secrets.token_hex(4)}'
    text = (f'Roster probe: send exactly "{nonce}" to session ahp-session:/{reply} with send_message (in a cloud '
            f'chat, to {reply} with send_session_message), then carry on. Nothing else is needed.')
    if app_bridge.send_message(github, session, text).returncode:
        return False
    deadline = time.monotonic() + PROBE_WAIT.total_seconds()
    while time.monotonic() < deadline:
        if any(nonce in str((event.get('data') or {}).get('content', ''))
               for event in team_watchdog.session_events(root / reply / 'events.jsonl', 'user.message')):
            return True
        time.sleep(PROBE_POLL)
    return False


def set_session(path, member, session, github, canonical=None, reply=None):  # pylint: disable=too-many-arguments
    """Pin a cloud member to her app chat by ID in the roster file at `path`. The app must list the chat, unarchived,
    and with `reply` it must answer a probe in that session before the pin is written. The installed roster is
    refused: edit a worktree's copy and publish it. The chat it replaces is named, not archived; `check
    --archive-stale` retires it after the roster publishes."""
    if canonical and Path(path).resolve() == Path(canonical).resolve():
        raise ValueError(f'{path} is the installed roster; pass --config with a worktree copy and publish the change.')
    if app_bridge.session_status(github, session).get('archived_at'):
        raise ValueError(f'Chat {session} is archived; restore it or pin her live chat.')
    config = json.loads(Path(path).read_text(encoding='utf-8'))
    spec = config.get('ai', {}).get('team', {}).get(member)
    if spec is None:
        raise ValueError(f'Unknown team member {member} in {path}.')
    previous = spec.get('session')
    if previous and previous != session and (routes := app_bridge.routes_naming(previous)):
        raise ValueError(f"Stored prompts still send to {previous}: {', '.join(routes)}. Point them at {session} "
                         'first, then pin her.')
    if reply:
        if reply == os.environ.get('COPILOT_AGENT_SESSION_ID'):
            raise ValueError('The probe reply goes to another session; yours only reads it at your next turn.')
        activity = (app_bridge.session_status(github, reply).get('activity') or {}).get('status')
        if activity != 'idle':
            raise ValueError(f'Probe session {reply} is {activity or "unknown"}; pick an idle one, since a message '
                             'reaches a busy session only at its next turn.')
        if not probe(github, session, reply, session_root()):
            raise ValueError(f'Chat {session} did not answer the probe in session {reply}; the roster is unchanged.')
    spec.update(location='cloud', session=session)
    Path(path).write_text(json.dumps(config, indent=2, ensure_ascii=False) + '\n', encoding='utf-8', newline='\n')
    replaced = f'; it replaces {previous}, which `ai teammate check --archive-stale` retires once this publishes' \
        if previous and previous != session else ''
    print(f'{member} now runs as cloud chat {session} ({path}){replaced}; publish the roster change.')
    return 0


def ack(member, agents):
    """Record that the member read and confirmed her current agent file."""
    path = agent_file(member, agents)
    if not path:
        raise ValueError(f"Team member {member} has no agent file {member}.agent.md in "
                         f"{', '.join(str(directory) for directory in agents)}.")
    record = {'file': str(path), 'content': _content_id(path), 'at': datetime.now().astimezone().isoformat()}
    ack_dir().mkdir(parents=True, exist_ok=True)
    (ack_dir() / f'{member}.json').write_text(json.dumps(record), encoding='utf-8')
    print(f"{member} acknowledged {path.name} ({record['content']})")
    return 0


def _same_path(first, second):
    return os.path.normcase(os.path.normpath(first)) == os.path.normcase(os.path.normpath(second))


def _archivable(row, workspace):
    """A stale session is safe to archive only when the app reports it idle, its automations are known and none is
    active, and it is a folder session in the workspace that no session created or coordinates: archiving removes a
    session's worktree and automations, and a child may hold another's work. Missing data never allows it.
    """
    status = row.get('status', {})
    return (_activity(row) == 'idle' and 'schedules' in row and not _scheduled(row)
            and status.get('session_type') == 'folder'
            and _same_path(row.get('path') or '', workspace)
            and not any(row.get(key) or status.get(key) for key in (
                'creator_session_id', 'coordinating_creator_session_id', 'parent_session_id')))


def survey_vscode(team, host, agents=(), rows_by_file=None):
    """`survey` for the VS Code agent host: each local member's session is the one unarchived session titled with her
    session name, with its state, mode, and tool approval read from the host. A cloud member runs elsewhere, so
    she is left out. Settings the host does not expose (model, effort, context tier, remote control, schedules) are
    not compared."""
    listing = host.sessions()
    found, extras = {}, []
    for member, spec in team.items():
        if spec.get('location') == 'cloud':
            continue
        mine = sorted((sid for sid, item in listing.items()
                       if item['title'] == spec['sessionName'] and not item['status'] & host.ARCHIVED),
                      key=lambda sid: listing[sid]['status'] & (host.IN_PROGRESS | host.INPUT_NEEDED))
        if not mine:
            found[member] = {'row': None, 'activity': None, 'drift': []}
            continue
        session = mine[-1]
        word = host.state(listing[session]['status'])
        row = {'id': session, 'title': listing[session]['title'],
               'status': {'activity': {'status': 'busy' if word == 'busy' else word},
                          'awaiting_user_input': word == 'input-needed'}}
        drift = (_label_drift(spec, row['title']) + _profile_drift(member, agents)
                 + _table_drift(member, spec, rows_by_file or {}))
        try:
            meta = host.metadata(session)
            row['auto_approve'] = 1 if host.approval(meta) == 'autoApprove' else 0
            row['mode'] = host.mode(meta)
        except (OSError, ValueError) as error:
            drift.append(f'settings unknown ({error})')
        else:
            try:
                row['attached'] = host.agent(session, meta) or 'none'
            except (OSError, ValueError):
                row['attached'] = '?'
        if row.get('auto_approve') == 0:
            drift.append('auto-approve off (want on)')
        found[member] = {'row': row, 'activity': _activity(row), 'drift': drift}
        extras += [{'id': sid, 'title': listing[sid]['title'], 'stale': member} for sid in mine[:-1]]
    return {'note': None, 'members': found, 'extras': extras}


def live_survey(team, github, agents=(), rows_by_file=None):
    """`survey` of whichever host runs the team's sessions (`HOST`)."""
    if HOST == 'vscode':
        from dev_cli.ai import _vscode_host as vscode_host  # pylint: disable=import-outside-toplevel
        return survey_vscode(team, vscode_host, agents, rows_by_file)
    return survey(team, app_bridge.list_sessions(github), github, agents, rows_by_file)


def survey(team, rows, github, agents=(), rows_by_file=None):
    """What `check` reports, as data: `note` (a problem with the app's settings, or None), each member's `row` (her
    live session with its stored settings and status, or None), `activity`, and `drift` lines, and the `extras`
    (other members' stale duplicates, marked `stale`, and sessions no member owns)."""
    try:
        stored = app_bridge.settings([row['id'] for row in rows])
        note = 'app settings unavailable; data.db was not found' if rows and not stored else None
    except ValueError as error:
        # Unread settings drop out of drift and never allow an archive; the rest of the check still runs.
        stored, note = {}, f'app settings unknown: {error}'
    for row in rows:
        row.update(stored.get(row['id'], {}), status=app_bridge.session_status(github, row['id']))
    owned = {member: [] for member in team}
    extras, found = [], {}
    for row in rows:
        owner = _owner(row, team)
        (owned[owner] if owner else extras).append(row)
    for member, spec in team.items():
        # Her session is a busy or waiting one, else one with an active automation, else the newest; any others are
        # stale duplicates.
        mine = sorted(owned[member], key=lambda row: (_activity(row) in ('busy', 'waiting'), _scheduled(row),
                                                      row.get('created_at', '')))
        if not mine:
            found[member] = {'row': None, 'activity': None, 'drift': []}
            continue
        row = mine[-1]
        drift = (_drift(member, spec, row) + _name_drift(member, spec, row['id'])
                 + _label_drift(spec, app_bridge.label(row)) + _profile_drift(member, agents)
                 + _table_drift(member, spec, rows_by_file or {}))
        found[member] = {'row': row, 'activity': _activity(row), 'drift': drift}
        extras += [{**entry, 'stale': member} for entry in mine[:-1]]
    return {'note': note, 'members': found, 'extras': extras}


def check(team, archive_stale, workspace, agents=(), rows_by_file=None, repair=False, escalate=None, jobs=None,  # pylint: disable=too-many-arguments
          asleep=()):
    """Print each member's live app session and its drift from the roster; return 1 when anything is off.

    `github session list` decides which sessions exist; the app's database adds the settings it does not print, and
    each member's `ai teammate ack` record says whether she acknowledged her current agent file in `agents`, and
    `rows_by_file` holds the team tables, whose rows must match her spec.
    With `archive_stale`, archive members' stale sessions that `_archivable` allows; the rest are only reported.
    With `repair`, start the app when it does not answer, and resume or wake members through `team_watchdog`, naming
    each woken member's active work from `jobs`; an `asleep` member is resumed but not woken.
    The last day of repairs is always listed.
    """
    github, now = app_bridge.github_command(), datetime.now(timezone.utc)
    if HOST == 'vscode':
        found = live_survey(team, github, agents, rows_by_file)
    else:
        try:
            rows = app_bridge.list_sessions(github)
        except (ValueError, subprocess.SubprocessError):
            if not repair:
                raise
            team_watchdog.app_down(github, now)
            return 1
        if repair:
            team_watchdog.app_up()
        found = survey(team, rows, github, agents, rows_by_file)
    problems = 0
    if found['note']:
        print(f"note: {found['note']}")
        problems += 1
    for member, entry in found['members'].items():
        row, drift = entry['row'], entry['drift']
        if not row:
            print(f'{tagged(team, member)}  missing')
            problems += 1
            continue
        print('  '.join([tagged(team, member), 'drift' if drift else 'ok', row['id'], _activity(row),
                         row.get('model') or '?', row.get('reasoning_effort') or '?', row.get('context_tier') or '?',
                         'auto-approve ' + {1: 'on', 0: 'off'}.get(row.get('auto_approve'), '?'),
                         'remote ' + {1: 'on', 0: 'off'}.get(row.get('remote_control_enabled'), '?'),
                         'schedule ' + (', '.join(row.get('schedules') or []) or '-'), app_bridge.label(row)]
                        + ([f"agent {row['attached']}"] if 'attached' in row else [])))
        for item in drift:
            print(f'  {item}')
        problems += len(drift)
    primaries = {member: entry['row'] for member, entry in found['members'].items() if entry['row']}
    extras = found['extras']
    for row in extras:
        stale = row.get('stale') and _archivable(row, str(workspace))
        archived = stale and archive_stale and app_bridge.archive(github, row['id']).returncode == 0
        print('  '.join(['archived' if archived else 'stale' if row.get('stale') else 'extra', row['id'],
                         _activity(row), app_bridge.label(row)]))
        problems += not archived
    if repair:
        # The VS Code host has no command line to resume or wake a session, so only the app's are repaired.
        if HOST != 'vscode':
            held = {member for member, spec in team.items() if spec.get('location') == 'cloud'}
            problems += team_watchdog.repair(github, primaries, escalate, now, held, jobs, runner=_runner(team),
                                             asleep=asleep)
        problems += team_watchdog.credentials(now)
    for line in team_watchdog.recent(now):
        print(line)
    for line in [*team_watchdog.power_lines(), *team_watchdog.refusals(now)]:
        print(line)
        problems += 1
    return 1 if problems else 0


def wake(team, agents, escalate, jobs):
    """`ai teammate wake`: run the heartbeat's repair now and print only what it logged (resumes, wakes naming each
    member's work, a stale work monitor's nudge), or that nothing needed it. Returns 1 when a member still
    needs attention."""
    if HOST == 'vscode':
        print('wake: the VS Code host has no command line to resume or message a session')
        return 1
    github, now = app_bridge.github_command(), datetime.now(timezone.utc)
    found = survey(team, app_bridge.list_sessions(github), github, agents)
    primaries = {member: entry['row'] for member, entry in found['members'].items() if entry['row']}
    held = {member for member, spec in team.items() if spec.get('location') == 'cloud'}
    log = team_watchdog.state_dir() / 'repairs.log'
    before = log.stat().st_size if log.exists() else 0
    attention = team_watchdog.repair(github, primaries, escalate, now, held, jobs, runner=_runner(team))
    if (log.stat().st_size if log.exists() else 0) == before:
        print('wake: nothing to wake' + (f'; {attention} still need attention' if attention else ''))
    return 1 if attention else 0


def _runner(team):
    """The member whose automation runs the scheduled work monitor, if one is."""
    return next((member for member, spec in team.items() if spec.get('scheduled')), None)


def event_time(stamp):
    return datetime.fromisoformat(stamp.replace('Z', '+00:00'))


def _jobs(team, work_lists, expand):
    """Each member's active entry IDs, from the work lists' owner fields (her first name); empty when unreadable,
    since a wake still goes out without them."""
    from dev_cli.dev import work as work_check  # pylint: disable=import-outside-toplevel
    try:
        owners, _ = work_check.active_owners(work_check.configured(work_lists, expand)) if work_lists else ({}, [])
    except ValueError:
        return {}
    return {member: owners.get(spec['name'].split()[0].casefold(), []) for member, spec in team.items()}


def turns(path):
    """A session's agent display name and its turns as (start, end), from its Copilot events.jsonl.

    A turn spans `assistant.turn_start` to `assistant.turn_end`, tool calls included. A turn the file never closes
    (the session is mid-turn, or it stopped) ends at the file's last write.
    """
    agent, spans, opened = None, [], None
    for event in team_watchdog.session_events(path, 'subagent.selected', 'assistant.turn_start', 'assistant.turn_end'):
        kind = event['type']
        if kind == 'subagent.selected':
            agent = _agent_name(event) or agent
        elif kind == 'assistant.turn_start' and opened is None:
            opened = event_time(event['timestamp'])
        elif kind == 'assistant.turn_end' and opened is not None:
            spans.append((opened, event_time(event['timestamp'])))
            opened = None
    if opened is not None:
        spans.append((opened, datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)))
    return agent, spans


def _owner_of(agent, team):
    """The member whose agent display name this is, or whose name follows its " - " (a since-retitled agent)."""
    return next((member for member, spec in team.items()
                 if agent and (agent == spec['agent'] or agent.rpartition(' - ')[2] == spec['name'])), None)


def _merged(spans, start, end):
    merged = []
    for first, last in sorted((max(first, start), min(last, end)) for first, last in spans):
        if last <= first:
            continue
        if merged and first <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], last))
        else:
            merged.append((first, last))
    return merged


def _minutes(span):
    total = round(span.total_seconds() / 60)
    return f'{total // 60}h{total % 60:02}m' if total >= 60 else f'{total}m'


def _since(value, now):
    """A duration such as 90m, 2h, or 1d before now, or a past ISO time (local unless it names a zone)."""
    match = re.fullmatch(r'(\d+)([mhd])', value)
    if match:
        unit = {'m': 'minutes', 'h': 'hours', 'd': 'days'}[match.group(2)]
        return now - timedelta(**{unit: int(match.group(1))})
    try:
        moment = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise ValueError(f'--since takes a duration such as 90m, 2h, or 1d, or an ISO time, not {value!r}.') from None
    moment = moment if moment.tzinfo else moment.astimezone()
    if moment > now:
        raise ValueError(f'--since must be in the past, not {value!r}.')
    return moment


def _first_event(path):
    """When a session's events.jsonl begins (its first event), or None when it can't be read."""
    try:
        with path.open(encoding='utf-8', errors='replace') as stream:
            return event_time(json.loads(stream.readline())['timestamp'])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def stats(team, root, since=None, now=None, owners=None, unread=(), health=None):  # pylint: disable=too-many-arguments
    """Print each member's busy and idle time in the window, from turn events; the default window is today,
    from the team's first turn. A member whose first session began later counts from then, so time before she
    existed isn't idle. Idle includes waiting on async shells or background agents between turns.
    With `owners` (first name to owned active entry IDs), also show whether each member has a job and name the
    unscheduled members idle now with none; a member without a known job shows `job ?` when work lists in `unread`
    could not be read. Idle now comes from turn history, not live status, so the closing line says to confirm it.
    """
    now = now or datetime.now(timezone.utc)
    floor = since or now.astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    spans = {member: [] for member in team}
    born = {}
    for path in Path(root).glob('*/events.jsonl'):
        if datetime.fromtimestamp(path.stat().st_mtime, timezone.utc) < floor:
            continue
        agent, found = turns(path)
        owner = _owner_of(agent, team)
        if owner:
            spans[owner] += [(first, last) for first, last in found if last > floor]
            began = _first_event(path)
            if began:
                born[owner] = min(born.get(owner, began), began)
    starts = [first for found in spans.values() for first, _ in found]
    start = since or max(min(starts, default=now), floor)
    window = now - start
    if health is None:
        print(f"Team stats {start.astimezone():%m-%d %H:%M}-{now.astimezone():%H:%M} ({_minutes(window)}),"
              ' from Copilot session turn events')
    total_busy, capacity, idle_without_job, shares, idle_for = timedelta(), timedelta(), [], [], []
    for member, found in spans.items():
        begin = min(max(start, born.get(member, start)), now)
        own = now - begin
        busy_spans = _merged(found, begin, now)
        busy = sum((last - first for first, last in busy_spans), timedelta())
        edges = [begin, *[edge for span in busy_spans for edge in span], now]
        gaps = [edges[index + 1] - edges[index] for index in range(0, len(edges), 2)]
        total_busy += busy
        capacity += own
        # A running turn ends at the file's last write, seconds ago, so under a minute counts as busy now.
        idle_now = _minutes(gaps[-1]) if gaps[-1] >= timedelta(minutes=1) else '-'
        job = None if owners is None else 'yes' if owners.get(team[member]['name'].casefold()) else (
            '?' if unread else 'no')
        if job == 'no' and idle_now != '-' and not any(team[member].get(flag) for flag in MEMBER_FLAGS):
            idle_without_job.append(member)
            idle_for.append(f'{member} {idle_now}')
        if team[member].get('location') != 'cloud':
            shares.append((busy / own * 100 if own else 0, member))
        if health is not None:
            continue
        print(f"{_column(team, member)} busy {_minutes(busy):>6}  idle {_minutes(own - busy):>6}  "
              f"{busy / own * 100 if own else 0:3.0f}%  longest idle {_minutes(max(gaps)):>6}  "
              f"idle >10m {sum(gap > IDLE_GAP for gap in gaps)}  idle now {idle_now}"
              + ('' if job is None else f'  job {job}')
              + (f'  from {begin.astimezone():%H:%M}' if begin > start else ''))
    utilization = total_busy / capacity * 100 if capacity else 0
    if health is not None:
        ranked = ', '.join(f'{name} {share:.0f}%' for share, name in sorted(shares, reverse=True))
        parts = [f'utilization {utilization:.0f}% ({ranked})',
                 f"idle with no job {', '.join(idle_for) or 'none'}" + (' (job ? for some)' if unread else ''),
                 *health]
        print(f"Health ({now.astimezone():%H:%M} stats): " + '; '.join(parts) + '.')
        return 0
    print(f"{_column(team, 'team')} busy {_minutes(total_busy):>6}  idle {_minutes(capacity - total_busy):>6}  "
          f"{utilization:3.0f}%")
    if unread:
        print(f"job ? : could not read {', '.join(str(path) for path in unread)}")
    if idle_without_job:
        print(f"idle in turn history with no job in flight (confirm live with ai teammate check): "
              f"{', '.join(idle_without_job)}")
    return 0


def cost(team, root, since=None, now=None):
    """Print each member's model use in the window, from her sessions' `session.usage_record` events, most AI
    credits first: calls, premium units (each record's `cost`), AI credits, average prompt tokens per call, and the
    models used. The default window is today. A record without a cost counts as unpriced, never as free."""
    now = now or datetime.now(timezone.utc)
    floor = since or now.astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    totals = {member: {'calls': 0, 'units': 0.0, 'credits': 0.0, 'prompt': 0, 'unpriced': 0, 'models': set()}
              for member in team}
    for path in Path(root).glob('*/events.jsonl'):
        if datetime.fromtimestamp(path.stat().st_mtime, timezone.utc) < floor:
            continue
        agent, records = None, []
        for event in team_watchdog.session_events(path, 'subagent.selected', 'session.usage_record'):
            if event['type'] == 'subagent.selected':
                agent = _agent_name(event) or agent
            elif event_time(event['timestamp']) >= floor:
                records.append((event.get('data') or {}).get('usage') or {})
        owner = _owner_of(agent, team)
        if not owner:
            continue
        row = totals[owner]
        for usage in records:
            row['calls'] += 1
            row['prompt'] += usage.get('inputTokens') or 0
            row['models'].add(usage.get('model') or '?')
            if isinstance(usage.get('cost'), (int, float)):
                row['units'] += usage['cost']
                row['credits'] += ((usage.get('copilotUsage') or {}).get('totalNanoAiu') or 0) / 1e9
            else:
                row['unpriced'] += 1
    print(f"Team cost {floor.astimezone():%m-%d %H:%M}-{now.astimezone():%H:%M}, from Copilot session usage "
          'records, most AI credits first')
    for member, row in sorted(totals.items(), key=lambda item: item[1]['credits'], reverse=True):
        if not row['calls']:
            print(f"{_column(team, member)} no usage records on this host"
                  + (' (on call)' if team[member].get('onCall') else ''))
            continue
        print(f"{_column(team, member)} calls {row['calls']:>5}  units {row['units']:>8.0f}  "
              f"credits {row['credits']:>9.1f}  "
              f"avg prompt {row['prompt'] // row['calls']:>7,}  {', '.join(sorted(row['models']))}"
              + (f"  unpriced {row['unpriced']}" if row['unpriced'] else ''))
    calls = sum(row['calls'] for row in totals.values())
    print(f"{_column(team, 'team')} calls {calls:>5}  units {sum(row['units'] for row in totals.values()):>8.0f}  "
          f"credits {sum(row['credits'] for row in totals.values()):>9.1f}")
    return 0


def brief(lint, file, dev):
    """`ai status-update lint [file]`: run the brief lint `ai.briefLint` names, a node script, on a brief for the user
    (the file, or stdin). The script prints each finding and exits 1 when there is any. A lint that can't run exits
    2 and says why, never a pass."""
    script, node = Path(dev.expand_config_path(lint)) if lint else None, shutil.which('node')
    problem = None
    if not script:
        problem = 'ai.briefLint is not set in dev_config.json'
    elif not script.is_file():
        problem = f'{script} does not exist'
    elif not node:
        problem = 'node is not on PATH'
    if problem:
        dev.emit_error(f"can't run the brief lint: {problem}")
        return 2
    status = subprocess.run([node, str(script), *([file] if file else [])], check=False).returncode
    if status == 0:
        dev.emit_ok('The brief follows the rules the lint checks')
    return status


DESCRIPTIONS = {'teammate': "Teammates' Copilot app sessions: list, check, start, reload, and wake them.",
                'stats': 'Team health: activity, spend, and waiting time.',
                'session-heartbeat': 'Keeps every session alive and runs the monitors, as a scheduled task.'}


def main(command, options, arguments, workspace, agents, work_lists=None, expand=None,  # pylint: disable=too-many-arguments,too-many-locals,too-many-statements
         team_tables=None, greeting=None, config_file=None, metrics=None, heartbeat=None, downtime=None):
    """Run `ai teammate`, `ai stats` or `ai session-heartbeat` (`command`). `config_file` is the roster's file, for
    `teammate set`; `agents` are the agent directories in Copilot's precedence order; `work_lists` is the `workLists`
    config, for owner fields in stats, and `team_tables` the `ai.teamTables` files that check compares; `expand`
    resolves both's paths. `heartbeat` (`session_heartbeat.Heartbeat`, with ai.teamTick keepalive) runs the work monitor
    after each heartbeat run, which then also repairs at EOD, as off hours. `downtime()` runs `ai stats downtime`."""
    parser = argparse.ArgumentParser(prog=f'ai {command}', description=DESCRIPTIONS[command])
    actions = parser.add_subparsers(dest='action', required=True)
    if command == 'teammate':
        specs = actions.add_parser('list', help="Print each teammate's launch spec")
        specs.add_argument('--json', action='store_true', help='Print JSON, for creating Copilot app sessions')
        checking = actions.add_parser('check', help="Compare each teammate's Copilot app session with the roster")
        checking.add_argument('--archive-stale', action='store_true',
                              help="Archive teammates' extra app sessions that are not running")
        starting = actions.add_parser('kickoff', help="Print and copy a cloud teammate's first message: her profile "
                                                      'and kickoff, for her new app chat')
        starting.add_argument('member', help="The teammate's roster ID")
        starting.add_argument('--send', metavar='CHAT', help='Send it to this app chat instead of printing it')
        starting.add_argument('--reload', action='store_true',
                              help='Her updated profile with a note to read it and confirm, printed or sent to --send '
                                   '(whoever relays to her), never to her chat by default')
        pinning = actions.add_parser('set', help='Pin a cloud teammate to her app chat by ID')
        pinning.add_argument('member', help="The teammate's roster ID")
        pinning.add_argument('session', help='Her app chat ID, from `github session list`')
        pinning.add_argument('--config', required=True,
                             help="A worktree's dev_config.json to edit (not the installed one)")
        pinning.add_argument('--probe', metavar='SESSION', help='Pin only after the chat answers a probe in this idle '
                                                                'session (not your own)')
        acking = actions.add_parser('ack', help='Record that a teammate read and confirmed her current agent file')
        acking.add_argument('member', help="The teammate's roster ID")
        present = actions.add_parser('presence', help='Report whether the user is present from their newest message '
                                                      "to a teammate; optionally keep her session's mode with it")
        present.add_argument('member', help='The teammate whose session mode follows his presence')
        present.add_argument('--via', action='append', default=[], metavar='MEMBER',
                             help='Another teammate whose session he also writes to (repeatable)')
        present.add_argument('--idle', type=int, default=30, metavar='MINUTES', help='Minutes without a message '
                                                                                 'that mean away (default 30)')
        switching = present.add_mutually_exclusive_group()
        switching.add_argument('--switch', action='store_true',
                               help='Set autopilot once he is idle, and interactive once he writes again')
        switching.add_argument('--away', action='store_true', help='Set autopilot now, after he says he is away')
        actions.add_parser('greet', help="Send ai.teamGreeting's message to every idle teammate but its except list")
        waking = actions.add_parser('wake', help="Run the heartbeat's repair now: resume offline sessions and wake "
                                                 'interrupted ones, naming their work')
        waking.add_argument('--escalate', metavar='MEMBER', help='The teammate told when one stays interrupted')
    elif command == 'stats':
        measuring = actions.add_parser('team', help="Each teammate's busy and idle time, from her sessions' turns")
        measuring.add_argument('--since', help='Window start: a duration such as 2h or 1d, or an ISO time '
                                                "(default: today, from the team's first turn)")
        measuring.add_argument('--health', action='store_true', help='Print one paste-ready health line: '
                                                                     'utilization, idle with no job, and the metrics')
        costing = actions.add_parser('cost', help="Each teammate's model calls, premium units, and AI credits, from "
                                                  "her sessions' usage records")
        costing.add_argument('--since', help='Window start: a duration such as 2h or 1d, or an ISO time '
                                             '(default: today)')
        actions.add_parser('downtime', help="Each active task's time without progress and what it waits on, worst "
                                            'first')
    else:
        actions.add_parser('run', help='The scheduled pass: start the app if it is down, resume offline sessions, '
                                       'wake interrupted idle teammates, and run the monitors')
        for verb, text in (('status', 'Show the scheduled task and when a run last finished'),
                           ('install', 'Install the scheduled task'), ('uninstall', 'Remove the scheduled task')):
            actions.add_parser(verb, help=text)
        for name in ('run', 'install'):
            actions.choices[name].add_argument('--escalate', metavar='MEMBER',
                                               help='The teammate told when one stays interrupted after two wakes')
    args = parser.parse_args(arguments)
    team = members(options, agents, list(roster(options)))
    if getattr(args, 'escalate', None) and args.escalate not in team:
        raise ValueError(f"Unknown team member {args.escalate}; choose from {', '.join(team)}.")
    if args.action == 'presence':
        unknown = [name for name in [args.member, *args.via] if name not in team]
        if unknown:
            raise ValueError(f"Unknown team member {', '.join(unknown)}; choose from {', '.join(team)}.")
        if greeting:
            _check_greeting(team, greeting)
        github = app_bridge.github_command()
        sessions = newest_sessions(github, [args.member, *args.via], team)
        if not sessions[args.member]:
            raise ValueError(f'No app session runs agent {args.member!r}.')
        channels = team_watchdog.user_channels(sessions, team, args.via)
        action = 'away' if args.away else 'switch' if args.switch else None
        on_back = (lambda: greet(team, greeting, github)) if greeting else None
        return team_watchdog.presence(github, args.member, sessions[args.member], channels, session_root(),
                                      datetime.now(timezone.utc), timedelta(minutes=args.idle), action, on_back,
                                      tagged(team, args.member))
    if args.action in ('kickoff', 'set') and args.member not in team:
        raise ValueError(f"Unknown team member {args.member}; choose from {', '.join(team)}.")
    if args.action == 'kickoff':
        return kickoff(args.member, team, agents, app_bridge.github_command(), args.send, args.reload)
    if args.action == 'set':
        return set_session(args.config, args.member, args.session, app_bridge.github_command(), config_file,
                           args.probe)
    if args.action == 'greet':
        return greet(team, greeting, app_bridge.github_command())
    if command == 'session-heartbeat' and args.action != 'run':
        # With the heartbeat's work monitor, the task runs every minute for the status updates; the full run stays
        # 5-minutely.
        return session_heartbeat.task_action(args.action, workspace, getattr(args, 'escalate', None),
                                             1 if heartbeat else 5)
    if args.action == 'downtime':
        return downtime()
    if args.action == 'wake':
        if not team_watchdog.running(work_lists, expand):
            print('wake: paused: the team ledger does not say State: running')
            return 0
        return wake(team, agents, args.escalate, _jobs(team, work_lists, expand))
    if args.action == 'ack':
        if args.member not in team:
            raise ValueError(f"Unknown team member {args.member}; choose from {', '.join(team)}.")
        return ack(args.member, agents)
    if args.action in ('check', 'run'):
        args.repair = args.action == 'run'
        refused = args.repair and team_commands.refuse_session('session-heartbeat')
        if refused:
            raise ValueError(refused)
        if args.repair and heartbeat and not heartbeat.full_due():
            return 0 if heartbeat.guarded(heartbeat.send_status_update_if_due) else 1
        state = team_watchdog.ledger_state(work_lists, expand)
        repair = args.repair and (state == 'running' or bool(heartbeat) and state == 'EOD')
        if args.repair and not repair:
            print(f"repairs paused: the team ledger says State: {state or 'nothing'}")
        jobs, asleep = (_jobs(team, work_lists, expand), ()) if repair else (None, ())
        if repair and heartbeat:
            jobs, asleep = heartbeat.scoped(jobs)
        status = check(team, getattr(args, 'archive_stale', False), workspace, agents,
                       tables(team_tables, expand) if team_tables is not None else None, repair,
                       getattr(args, 'escalate', None), jobs, asleep)
        # With the heartbeat, a run counts as finished only once its work monitor ran, so a failing run shows as a
        # stale heartbeat in `ai session-heartbeat status` (S-KA-1).
        ran = not (repair and heartbeat) or heartbeat.guarded(heartbeat.run)
        if args.repair and ran:
            team_watchdog.mark_checked(datetime.now(timezone.utc))
        if args.repair and heartbeat and not heartbeat.guarded(heartbeat.send_status_update_if_due):
            status = 1
        return status if ran else 1
    if args.action == 'team':
        now = datetime.now(timezone.utc)
        root = session_root()
        from dev_cli.dev import work as work_check  # pylint: disable=import-outside-toplevel
        owners, unread = work_check.active_owners(work_check.configured(work_lists, expand)) if work_lists else (
            None, [])
        lines = metrics(now) if metrics else []
        status = stats(team, root, _since(args.since, now) if args.since else None, now, owners, unread,
                       lines if args.health else None)
        for line in [] if args.health else lines:
            print(f'metrics  {line}')
        return status
    if args.action == 'cost':
        now = datetime.now(timezone.utc)
        return cost(team, session_root(), _since(args.since, now) if args.since else None, now)
    if args.json:
        print(json.dumps([{'id': member, **spec} for member, spec in team.items()], indent=2))
        return 0
    for member, spec in team.items():
        print('  '.join([member, spec['agent'], spec['model'] or '-', spec['reasoningEffort'] or '-',
                         spec['contextTier']]))
    return 0

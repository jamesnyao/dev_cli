"""`ai team tick`: the deterministic part of the team's 5-minute check. It reads the team's state and prints one line
per item that needs action, so nothing is printed when all is well, including a `james:` line for each open thread
James opened on an open PR an active WIP lists. With `--new`, for the scheduled caller, it holds back a line it printed
within the last hour, so an unchanged item wakes no one again until it is an hour old, flags each James thread once
(again only if it is resolved and reopened), and always prints one `hourly:` line on its first run in each clock hour,
so its caller wakes at least hourly; its one write is that hold record."""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess

import app_bridge
import pr_descriptions
import team
import team_downtime
import team_box
import team_hourly  # imported here, not when the hourly is due, so a tick that spans an install never mixes versions
import team_order
import team_watchdog
import work_check

ASKS = "## James's asks"
REPEAT = timedelta(hours=1)
STALL = timedelta(hours=1)
HOURLY = 'hourly'
# The Copilot runtime names the session whose tool shell runs a command.
RUNNER_ENV = 'COPILOT_AGENT_SESSION_ID'
KEEPALIVE = 'keepalive'  # the caller when the keepalive's scheduled run runs the tick (ai.teamTick keepalive)
PROXY = re.compile(r'^Proxy: (on|off)\b', re.MULTILINE)
PROXY_GAP = timedelta(minutes=5)
# Every proxy call ends after this long with no message from James through his relay (James, 12-16 17:10).
PROXY_QUIET = timedelta(minutes=10)
# Printed on every run, never held for the hour: while proxy mode is on, James is owed an update every 5 minutes.
UNHELD = ('proxy:',)
JAMES = 'james '  # tick.json key prefix for a James thread already flagged: "james <pr>:<thread>"
FINAL = 'final '  # tick.json key prefix for a stalled final-look handoff already flagged
STALL_FINAL = timedelta(minutes=30)
HANDOFF = 'handoff '  # tick.json key prefix for a ready draft already flagged as missing its handoff
STALL_HANDOFF = timedelta(minutes=30)
POLICY = 'policy '  # tick.json key prefix for a reviewed draft whose checks passed, already flagged
DESC = 'desc '  # tick.json key prefix for a description edited outside the tooling, already flagged
HANDOFF_TIME = re.compile(r'(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})')
DURATION = re.compile(r'\b\d+[mh]\b')
OPEN_ASK = re.compile(r'- \[open\] (\w+): (.+)')
ASK_ENTRY = re.compile(r'\bid: ([\w.-]+)')  # an ask's work entry, as work.txt names it: "id: batch-trusted-pool"


def _check_lines(found):
    """`ai team check`'s problems and each member's live activity, from `team.survey`."""
    problems = [f"check: {found['note']}"] if found['note'] else []
    for member, entry in found['members'].items():
        if not entry['row']:
            problems.append(f'check: {member} has no session')
        problems += [f'check: {member}: {item}' for item in entry['drift']]
    problems += [f"check: stale {row['id']} ({row['stale']})" for row in found['extras'] if row.get('stale')]
    return problems, {member: entry['activity'] for member, entry in found['members'].items()}


def open_asks(path):
    """(owner name, text) for each `- [open] Owner: text` line under the state file's James's asks heading."""
    try:
        text = Path(path).read_text(encoding='utf-8')
    except OSError as error:
        return [('?', f'could not read {path}: {error.strerror}')]
    section = text.partition(f'\n{ASKS}\n')[2].split('\n## ')[0]
    return [match.groups() for line in section.splitlines() if (match := OPEN_ASK.fullmatch(line.strip()))]


def ask_owner(owner, text, headers):
    """Whom an open ask waits on: when it names its work entry (`id: <entry>`) and that WIP is active, the live
    header's owner, or None while the header says `State: waiting`; otherwise the owner the ask names."""
    named = ASK_ENTRY.search(text)
    header = headers.get(named[1]) if named else None
    if header is None:
        return owner
    return None if header.get('State') == 'waiting' else header.get('Owner') or owner


def last_turn(path):
    """When the session's newest turn ended, from its events.jsonl, or None."""
    times = [event['timestamp'] for event in team_watchdog.session_events(path, 'assistant.turn_end')]
    return team.event_time(max(times)) if times else None


def stalled(member, jobs, row, root, now):
    """A line when a member who owns active jobs, and whose live session is idle, has had no turn for `STALL`; an
    unreadable session history is unknown, never a stall."""
    path = root / row['id'] / 'events.jsonl'
    try:
        path.stat()
    except OSError as error:
        return f'stalled: {member} unknown: could not read her session history ({error.strerror or error})'
    last = last_turn(path)
    if last and now - last < STALL:
        return None
    return f"stalled: {member} idle {_quiet(now, last, 'all day')} with {', '.join(jobs)}"


def _quiet(now, last, never=None):
    """Whole minutes since `last`, such as "31m", or `never` when there is no `last`."""
    return f'{int((now - last).total_seconds() // 60)}m' if last else never


def presence(member, row, channels, root, now, idle, acted=None):  # pylint: disable=too-many-arguments
    """A line when the member's mode no longer follows James, by `team_watchdog.wanted_mode`. James is present when he
    wrote, or took a James-only action on a team PR (`acted`), within `idle`."""
    last = max(filter(None, [team_watchdog.james_last(row, channels, root), acted]), default=None)
    mode = row.get('mode')
    want = team_watchdog.wanted_mode(mode, last, team_watchdog.away_since(root / row['id'] / 'events.jsonl'), now,
                                     idle)
    if mode not in ('interactive', 'autopilot') or want == mode:
        return None
    if want == 'autopilot':
        return f"presence: James idle {_quiet(now, last, 'all day')}: set {member} to autopilot"
    how = 'acted on a PR' if acted and last == acted else 'wrote'
    return f'presence: James back ({how} {last.astimezone():%H:%M}): set {member} interactive and greet him'


def last_send(path, targets):
    """When the session last sent a message to one of the `targets` session IDs, or None."""
    last = None
    try:
        with path.open(encoding='utf-8', errors='replace') as stream:
            for line in stream:
                if '"tool.execution_start"' not in line or not any(target in line for target in targets):
                    continue
                try:
                    event = json.loads(line)
                    data = event['data']
                    arguments = data.get('arguments') or {}
                    target = str(arguments.get('session_id') or arguments.get('target') or '')
                    if (data.get('toolName') in ('send_session_message', 'send_message')
                            and any(session in target for session in targets)):
                        last = team.event_time(event['timestamp'])
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
    except OSError:
        return None
    return last


def last_relayed(path, channels):
    """When a `channels` session (his relay) last relayed James's words into this session: her messages not headed with
    her name, or None."""
    newest = None
    for event in team_watchdog.session_events(path, 'user.message'):
        data = event.get('data') or {}
        name = channels.get(str(data.get('source') or '').removeprefix('agent-'))
        if name and not str(data.get('content', '')).startswith(f'{name}:'):
            newest = max(newest or team.event_time(event['timestamp']), team.event_time(event['timestamp']))
    return newest


def proxy_line(state, member, row, channels, root, now):  # pylint: disable=too-many-arguments
    """While the state file's `Proxy:` line says on, a line when `member` last wrote to a `channels` session (his
    relay, named by her roster name) 5 or more minutes ago, or never in her current session."""
    try:
        match = PROXY.search(Path(state).read_text(encoding='utf-8-sig'))
    except OSError as error:
        return f'proxy: unknown: could not read {state}: {error.strerror}'
    if not match or match[1] != 'on':
        return None
    relay = ' or '.join(sorted(set(channels.values())))
    heard = last_relayed(root / row['id'] / 'events.jsonl', channels)
    if heard is None or now - heard >= PROXY_QUIET:
        return (f"proxy: James quiet {_quiet(now, heard, 'all session')} through {relay}, so the call has ended (every "
                'call ends after 10 quiet minutes): set Proxy: off in state.md')
    last = last_send(root / row['id'] / 'events.jsonl', list(channels))
    if last is None:
        return f'proxy: on, and {member} has sent James nothing through {relay} in this session; send him an update'
    if now - last < PROXY_GAP:
        return None
    return (f'proxy: on, and {member} last wrote to James through {relay} {_quiet(now, last)} ago; send him an '
            'update (at least every 5m)')


def runner_problem(members, found, caller, keepalive=False):
    """Why `caller` may not run the scheduled tick, or None. Only the scheduled member's live session consumes the
    hold record, so a host left running after a cutover can't take its lines or its hourly line; with `keepalive`,
    only the keepalive's own run does."""
    if keepalive:
        return None if caller == KEEPALIVE else (f"the keepalive runs the scheduled tick (ai.teamTick keepalive); "
                                                 f"stop the 5-minute automation in session {caller or 'unknown'}")
    if caller == KEEPALIVE:
        return 'the keepalive runs the tick only with ai.teamTick keepalive'
    runners = [member for member, spec in members.items() if spec.get('scheduled')]
    if len(runners) != 1:
        return f'{len(runners)} roster members are scheduled; exactly one runs the tick'
    row = (found['members'].get(runners[0]) or {}).get('row')
    if not row:
        return f'{runners[0]} has no live session to run the tick'
    if caller != row['id']:
        return (f"session {caller or 'unknown'} is not {runners[0]}'s live session {row['id']}"
                + ('' if caller else f' ({RUNNER_ENV} is unset)'))
    return None


def workable(lists):
    """Each owner's active entries, as `work_check.active_owners` maps them, without those whose WIP header says
    `State: waiting` or whose ledger entry has a `- Waiting on:` line: an item gated on someone else is not work she
    can be stalled on."""
    owners, _ = work_check.active_owners(lists)
    waiting = {entry for path, kind in lists.items() if kind == 'work'
               for entry, header, _ in team_downtime.active_wips(path) if header and header.get('State') == 'waiting'}
    waiting |= {entry for path, kind in lists.items() if kind == 'ledger' for entry in work_check.ledger_waiting(path)}
    return {name: [entry for entry in entries if entry not in waiting] for name, entries in owners.items()}


def tick(members, options, agents, lists, github, now, found=None, acted=None):  # pylint: disable=too-many-arguments
    """Return the action lines: team check problems, work check findings, idle members with no job, idle owners whose
    jobs have stalled, open James asks whose owner is idle, and presence."""
    if found is None:
        try:
            found = team.live_survey(members, github, agents)
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            return [f'check: failed: {error}']
    lines, activity = _check_lines(found)
    lines += [f'work: {finding}' for finding in work_check.check(lists)]
    owners = workable(lists)
    names = {spec['name'].casefold(): member for member, spec in members.items()}
    rows = {member: entry['row'] for member, entry in found['members'].items()}
    for member, spec in members.items():
        jobs = owners.get(spec['name'].casefold())
        if activity.get(member) != 'idle' or any(spec.get(flag) for flag in team.MEMBER_FLAGS):
            continue
        lines.append(stalled(member, jobs, rows[member], team.session_root(), now) if jobs
                     else f'idle with no job: {member}')
    headers = {entry: header or {} for path, kind in lists.items() if kind == 'work'
               for entry, header, _ in team_downtime.active_wips(path)}
    for owner, text in open_asks(options['state']):
        owner = ask_owner(owner, text, headers)
        if owner is None:
            continue
        member = names.get(owner.casefold())
        if member is None or activity.get(member) == 'idle':
            lines.append(f"ask: open, {owner} {'idle' if member else 'is not on the roster'}: {text}")
    row = rows.get(options['presence'])
    if row:
        channels = {rows[name]['id']: members[name]['name'] for name in options.get('via', []) if rows.get(name)}
        lines.append(presence(options['presence'], row, channels, team.session_root(), now,
                              timedelta(minutes=options.get('idleMinutes', 30)), acted))
    return [line for line in lines if line]


def _work_wips(lists):
    """The active WIPs of the configured work list, as `team_downtime.active_wips` yields them; none without one."""
    paths = [path for path, kind in lists.items() if kind == 'work']
    return team_downtime.active_wips(paths[0]) if paths else ()


def james_lines(lists, dev, since=None):
    """({"<pr>:<thread>": line} for each open thread James opened on an open PR that an active WIP lists, the PR IDs
    it could not read, a line for each read that failed, and when James last took a James-only action on one of those
    PRs, including PRs closed at or after `since`). A PR two WIPs list is read once."""
    found, failed, unknown, reads, actions = {}, set(), [], {}, []
    for entry, header, text in _work_wips(lists):
        if header is None:
            continue
        try:
            links = work_check._linked_prs(text)  # pylint: disable=protected-access
        except ValueError as error:
            unknown.append(f'james: unknown: {entry}: {error}')
            continue
        for link in links:
            pr_id = link[3]
            if pr_id not in reads:
                try:
                    reads[pr_id] = team_downtime.read_threads(dev, *link, closed_since=since)
                    if reads[pr_id] and (stamp := team_downtime.james_action(*reads[pr_id])):
                        actions.append(stamp)
                except (OSError, ValueError, KeyError, TypeError) as error:
                    reads[pr_id] = None
                    failed.add(pr_id)
                    unknown.append(f'james: unknown: !{pr_id}: {error}')
            if not reads[pr_id] or reads[pr_id][0].get('status', 'active') != 'active':
                continue
            for thread in team_downtime.james_threads(*reads[pr_id]):
                first = ' '.join((thread['comments'][0].get('content') or '').split())[:100]
                found[f"{pr_id}:{thread['id']}"] = (f"james: new thread {thread['id']} on !{pr_id} for "
                                                    f"{header['Owner']} ({entry}): {first}")
    return found, failed, unknown, max(actions, default=None)


def policy_lines(lists, dev):
    """(lines, {"<pr>:<head>": line}) that wake an owner once her PR's checks have all passed
    (`team_downtime.policies_done`): a `policy done:` line for each WIP waiting on `policy` whose open PRs all passed,
    repeated while the WIP still says so; one, flagged once per head, for each open draft of a WIP in review that
    passed with no handoff or Ready line for its head; and an unknown line for each WIP whose PRs it could not read."""
    lines, once = [], {}
    for entry, header, text in _work_wips(lists):
        waiting = bool(header) and header['State'] == 'waiting' and header.get('Waiting on', '').startswith('policy')
        reviewing = bool(header) and header['State'] == 'review' and not header.get('Waiting on')
        if not (waiting or reviewing):
            continue
        try:
            done = []
            for link in work_check._linked_prs(text):  # pylint: disable=protected-access
                read = team_downtime.read_pr(dev, *link)
                if read:
                    pr, iterations, _, evaluations = read
                    done.append((link[3], pr, team_downtime.policies_done(
                        evaluations, team_downtime.read_statuses(dev, *link), iterations)))
        except (OSError, ValueError, KeyError, TypeError) as error:
            lines.append(f'policy: unknown: {entry}: {error}')
            continue
        if waiting and done and all(passed for *_, passed in done):
            finished = max(passed[1] for *_, passed in done).astimezone()
            what = '; '.join(f'!{pr_id} {passed[0]}' for pr_id, _, passed in done)
            lines.append(f"policy done: {entry} ({header['Owner']}): {what} succeeded at {finished:%H:%M}")
        for pr_id, pr, passed in done if reviewing else ():
            head = (pr.get('lastMergeSourceCommit') or {}).get('commitId', '')
            if passed and head and pr.get('isDraft') and team_downtime.review_stage(text, pr_id, pr)[0] == 'review':
                once[f'{pr_id}:{head[:10]}'] = (f"policy done: {entry} ({header['Owner']}): !{pr_id} {passed[0]} "
                                                f"succeeded at {passed[1].astimezone():%H:%M}, no handoff since")
    return lines, once


def desc_lines(lists, dev):
    """{"<pr>:<fingerprint>": line} for each open PR an active WIP lists whose live description matches neither the
    tooling's last write to it nor one it is making (`pr_descriptions.written`). The team writes under James's
    account, so such an edit is his. A PR the tooling never wrote, or that can't be read, is skipped; `james_lines`
    reports unread PRs."""
    found, seen = {}, set()
    for entry, header, text in _work_wips(lists):
        try:
            links = work_check._linked_prs(text) if header else []  # pylint: disable=protected-access
        except ValueError:
            continue
        for link in links:
            if link[3] in seen:
                continue
            seen.add(link[3])
            try:
                ours = pr_descriptions.written(link[0], link[3])
                read = team_downtime.read_threads(dev, *link) if ours else None
                # Read again after the live PR: a tooling write that landed between the two reads recorded its
                # in-flight fingerprint before it wrote, so only this second read is sure to see it.
                ours, titled = pr_descriptions.written(link[0], link[3]), pr_descriptions.titles(link[0], link[3])
            except (OSError, ValueError, KeyError, TypeError):
                continue
            live = pr_descriptions.fingerprint(read[0].get('description')) if read else None
            if live and live not in ours:
                found[f'{link[3]}:{live[:12]}'] = (f"desc edited by James: !{link[3]} ({entry}, {header['Owner']}), "
                                                   "no longer the tooling's last write; once reviewed, run dev pr "
                                                   f'desc --id {link[3]} --reviewed {live[:12]}')
            title = pr_descriptions.fingerprint(read[0].get('title')) if read and titled else None
            if title and title not in titled:
                found[f'{link[3]}:title:{title[:12]}'] = (f"title edited by James: !{link[3]} ({entry}, "
                                                          f"{header['Owner']}), no longer the tooling's last write; "
                                                          f'once reviewed, run dev pr desc --id {link[3]} --reviewed '
                                                          f'{title[:12]}')
    return found


def _flag_once(found, saved, now, prefix, held=()):
    """(the found lines not flagged before, the record entries to keep under `prefix`). A flagged key stays flagged
    while it is found again, or while it is in `held` (its source could not be read); once it is gone it is
    forgotten, so it flags again if it comes back."""
    flagged = {key[len(prefix):]: stamp for key, stamp in saved.items() if key.startswith(prefix)}
    keep = {key: flagged.get(key, now.isoformat()) for key in found}
    keep.update({key: stamp for key, stamp in flagged.items() if key in held})
    new = [line for key, line in found.items() if key not in flagged]
    return new, {prefix + key: stamp for key, stamp in keep.items()}


def final_look_lines(lists, now, dev=None):
    """{"<entry>:<handoff line>": line} for each active WIP whose Review coverage section's last "Handed to ... for
    ... final look" line has no later `Ready for James:` line and is over STALL_FINAL old, or carries no readable
    time, so a new handoff after re-review is a new item. When the section's PR still waits on something before the
    final look (a policy that needs a run, an unanswered thread), the line names who it waits on instead, under its
    own key, so the final-look line still flags once that clears."""
    found = {}
    for entry, header, text in _work_wips(lists):
        if header is None:
            continue
        for start, end in work_check._coverage_sections(text):  # pylint: disable=protected-access
            section = text[start:end]
            handoffs = list(work_check.HANDED_OFF.finditer(section))
            if not handoffs:
                continue
            last = handoffs[-1]
            line = section[section.rfind('\n', 0, last.start()) + 1:].split('\n', 1)[0]
            if team_downtime.READY.search(section, last.start()) or _ready_at(line, section, text):
                continue
            stamp = HANDOFF_TIME.search(line)
            when = datetime.strptime(' '.join(stamp.groups()), '%Y-%m-%d %H:%M').astimezone() if stamp else None
            if when and now - when < STALL_FINAL:
                continue
            since = f'since {when:%m-%d %H:%M}' if when else 'time unknown'
            key = f'{entry}:{line.strip()}'
            kind, detail = _held(text, section, dev, header['Owner'])
            if kind == 'held':
                found[f'{key}:held'] = f'final look: {entry} handed off {since}, held: {detail}'
            else:
                found[key] = (f"final look: {entry} ({header['Owner']}) handed off for the final look {since}, no "
                              f"result{f' (checks unknown: {detail})' if kind == 'unknown' else ''}")
    return found


def _ready_at(handoff, section, text):
    """Whether a Ready line in this section, or outside every coverage section, names the head the handoff line
    pins, wherever it sits: a look can be recorded before the handoff line is written."""
    pinned = team_downtime.HEAD.search(handoff)
    if not pinned:
        return False
    outside = team_downtime._outside_coverage(text)  # pylint: disable=protected-access
    readies = team_downtime.READY.findall(section) + team_downtime.READY.findall(outside)
    return any(sha.startswith(pinned.group(1)) or pinned.group(1).startswith(sha) for sha in readies)


def _held(text, section, dev, owner):
    """("held", "!<pr> <reason>: <who>") when the section's open PR still waits on something before its final look,
    ("unknown", error) when it cannot be read, else (None, None): it waits on nothing else, is closed, or the section
    names no one PR."""
    try:
        links = work_check._linked_prs(text)  # pylint: disable=protected-access
    except ValueError:
        return None, None
    first = section.splitlines()[0]
    links = [link for link in links if str(link[3]) in first] or (links if len(links) == 1 else [])
    if len(links) != 1:
        return None, None
    try:
        read = team_downtime.read_pr(dev, *links[0])
    except (OSError, ValueError, KeyError, TypeError) as error:
        return 'unknown', str(error)
    if not read:
        return None, None
    pr, _, threads, evaluations = read
    waits, reason = team_downtime.waits_on(pr, threads, evaluations, owner)
    return (None, None) if waits == 'review' else ('held', f'!{links[0][3]} {reason}: {waits}')


def handoff_lines(lists, dev, now):
    """({"<pr>:<head>": line} for each open draft an active WIP lists whose checks are green with no unanswered
    thread, whose coverage passes at its current head, and which has no final-look handoff or Ready line for that head,
    once it has not moved for STALL_HANDOFF; and a line for each read that failed). A WIP with a Waiting on line is
    skipped, since that wait is its gate."""
    found, unknown = {}, []
    for entry, header, text in _work_wips(lists):
        if header is None or header.get('Waiting on'):
            continue
        try:
            links = work_check._linked_prs(text)  # pylint: disable=protected-access
        except ValueError:
            continue  # james_lines reports the WIP
        for link in links:
            pr_id = link[3]
            try:
                read = team_downtime.read_pr(dev, *link)
            except (OSError, ValueError, KeyError, TypeError) as error:
                unknown.append(f'handoff: unknown: !{pr_id}: {error}')
                continue
            if not read or not read[0].get('isDraft'):
                continue
            pr, iterations, threads, evaluations = read
            idle = now - team_downtime.last_progress(pr, iterations, threads)
            if (idle < STALL_HANDOFF or team_downtime.waits_on(pr, threads, evaluations, header['Owner'])[0] != 'review'
                    or not team_downtime.handoff_due(text, pr_id, pr)):
                continue
            head = pr['lastMergeSourceCommit']['commitId'][:10]
            quiet = team_downtime._duration(idle)  # pylint: disable=protected-access
            found[f'{pr_id}:{head}'] = (f"handoff: !{pr_id} ({entry}) passes every cell at head {head} with green "
                                        f"checks, idle {quiet}, but has no final-look handoff: "
                                        f"{header['Owner']}")
    return found, unknown


def hourly_line(lists, dev, now):
    """The `hourly:` line: the three tasks `ai team downtime` finds idle longest, or why it could not measure them."""
    paths = [path for path, kind in lists.items() if kind == 'work']
    if not paths:
        return 'hourly: downtime unknown: no work list'
    try:
        rows = team_downtime.tasks(paths[0], dev, now)
    except (OSError, ValueError, KeyError, TypeError) as error:
        return f'hourly: downtime unknown: {error}'
    worst = [' '.join(line.split()) for line in team_downtime.report([row for row in rows if row[0] is not None])
             if not line.startswith('waiting:')][:3]
    unknown = sum(row[1] == '?' for row in rows)
    tail = [f'{unknown} unknown'] if unknown else []
    return 'hourly: downtime worst: ' + '; '.join((worst or ['no idle task']) + tail)


def hourly_lines(hourly, now):
    """The tick's fallback for James's hourly update: send it itself when none was recorded in the last 65 minutes
    and the team isn't at EOD. `hourly()` returns the `team_hourly.Hourly` that drafts and sends it."""
    try:
        updater = hourly()
        if not team_hourly.due(now) or updater.at_eod():
            return []
        sent, detail = updater.send(now)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return [f'hourly update: NOT sent: {error}']
    return [f"hourly update: {'sent by the tick' if sent else 'NOT sent'}: {detail}"]


def _hour(moment):
    return moment.astimezone().replace(minute=0, second=0, microsecond=0)


def _saved(path):
    """The record the last scheduled tick saved, empty when it can't be read."""
    try:
        record = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _last_hourly(saved):
    """When the scheduled tick last printed its hourly line, None when the record has none."""
    try:
        return datetime.fromisoformat(saved[HOURLY])
    except (ValueError, TypeError, KeyError):
        return None


def fresh(lines, now, path, sticky=()):
    """(the lines not printed within `REPEAT`, the hold record to save). A line is held by its text with durations
    masked, so "idle 31m" and "idle 36m" are the same item. A line that disappears is forgotten, so it prints at once
    if it comes back, unless its key is in `sticky`, which keeps it held for the rest of its hour; an unreadable record
    prints everything."""
    try:
        seen = {key: datetime.fromisoformat(stamp)
                for key, stamp in json.loads(path.read_text(encoding='utf-8')).items()}
    except (OSError, ValueError, TypeError, AttributeError):
        seen = {}
    keys = {line: DURATION.sub('#', line) for line in lines}
    shown = [line for line in lines
             if line.startswith(UNHELD) or keys[line] not in seen or now - seen[keys[line]] >= REPEAT]
    record = {keys[line]: (now if line in shown else seen[keys[line]]).isoformat() for line in lines}
    record.update({key: stamp.isoformat() for key, stamp in seen.items()
                   if key in sticky and key not in record and now - stamp < REPEAT})
    return shown, record


def remember(record, path):
    """Save the hold record; a line saying why when it can't be."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, indent=2), encoding='utf-8')
    except OSError as error:
        return f'tick: could not record what it printed ({error.strerror}); the next tick repeats these lines'
    return None


def main(roster, options, agents, work_lists, expand, arguments=(), dev=None, metrics=None, hourly=None):  # pylint: disable=too-many-arguments
    """Run `ai team tick` from the `ai.team` roster and `ai.teamTick` options; exit 1 when it printed anything. `dev`
    reads the PRs behind the James thread lines and the scheduled run's hourly downtime line."""
    parser = argparse.ArgumentParser(prog='ai team tick', description='One line per team item that needs action.')
    parser.add_argument('--new', action='store_true', help='Hold back lines printed within the last hour, print '
                                                            'the hourly line once per clock hour, and record what it '
                                                            'prints (for the scheduled check)')
    args = parser.parse_args(list(arguments))
    lines, _ = run(roster, options, agents, work_lists, expand, args.new, os.environ.get(RUNNER_ENV), dev, metrics,
                   hourly)
    for line in lines:
        print(line)
    return 1 if lines else 0


def valid_options(options, members):
    """Raise unless `ai.teamTick` is valid for the roster's `members`."""
    if not (isinstance(options, dict)
            and set(options) <= {'state', 'presence', 'via', 'idleMinutes', 'keepalive', 'offHoursScope'}
            and isinstance(options.get('state'), str) and options.get('presence') in members
            and isinstance(options.get('via', []), list) and set(options.get('via', [])) <= set(members)
            and isinstance(options.get('idleMinutes', 30), int) and isinstance(options.get('keepalive', False), bool)
            and options.get('offHoursScope', 'p1-in-flight') in ('p1-in-flight', 'queue')):
        raise ValueError('ai.teamTick must be {"state": path, "presence": member, "via": [members], '
                         '"idleMinutes": minutes, "keepalive": true|false, "offHoursScope": "p1-in-flight"|"queue"}.')


def run(roster, options, agents, work_lists, expand, new=False, caller=None, dev=None, metrics=None,  # pylint: disable=too-many-arguments,too-many-locals
        hourly=None, found=None):
    """(the tick's lines, James's newest James-only PR action or None). With `new`, the scheduled run: only its
    `caller` (`runner_problem`) consumes the hold record; `found` is a `team.live_survey` the caller already has."""
    members = team.members(roster, agents, list(team.roster(roster)))
    valid_options(options, members)
    now = datetime.now(timezone.utc)
    lists = work_check.configured(work_lists or {}, expand)
    github = app_bridge.github_command()
    if new:
        try:
            found = found or team.live_survey(members, github, agents)
            problem = runner_problem(members, found, caller, options.get('keepalive', False))
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            problem = f'could not verify the runner: {error}'
        if problem:
            team_watchdog.log_refusal(now, caller, problem)
            return [f'tick: refused, nothing consumed: {problem}'], None
    idle = timedelta(minutes=options.get('idleMinutes', 30))
    dev = team_downtime.ReadOnce(dev)
    threads, unread, unknown, acted = james_lines(lists, dev, now - idle)
    lines = tick(members, {**options, 'state': expand(options['state'])}, agents, lists, github, now, found, acted)
    finals = final_look_lines(lists, now, dev)
    handoffs, missing = handoff_lines(lists, dev, now)
    policies, passed = policy_lines(lists, dev)
    descs = desc_lines(lists, dev)
    lines += unknown + missing + policies
    record, path = None, team_watchdog.state_dir() / 'tick.json'
    if new:
        saved = _saved(path)
        last = _last_hourly(saved)
        owners = workable(lists)
        # A member with no job who takes a turn (a review, a reply) and goes idle again is no news within the hour.
        jobless = {f'idle with no job: {member}' for member, spec in members.items()
                   if not owners.get(spec['name'].casefold())}
        lines, record = fresh(lines, now, path, jobless)
        # A James thread stays flagged while its PR can't be read, so it doesn't flag again when the read recovers.
        unread_threads = {key[len(JAMES):] for key in saved
                          if key.startswith(JAMES) and int(key[len(JAMES):].split(':')[0]) in unread}
        for items, prefix, held in ((threads, JAMES, unread_threads), (finals, FINAL, ()), (handoffs, HANDOFF, ()),
                                    (passed, POLICY, ()), (descs, DESC, ())):
            new, flagged = _flag_once(items, saved, now, prefix, held)
            lines += new
            record.update(flagged)
        if last is None or _hour(last) != _hour(now):
            lines.append(hourly_line(lists, dev, now))
            if metrics:
                lines.append('hourly: metrics: ' + '; '.join(metrics(now)))
            lines += team_order.lines_for_tick(expand(options['state']), lists, dev)
            last = now
        record[HOURLY] = last.isoformat()
        lines += team_box.tick_lines()
        if hourly:
            lines += hourly_lines(hourly, now)
    else:
        lines += [*threads.values(), *finals.values(), *handoffs.values(), *passed.values(), *descs.values()]
    failed = record is not None and remember(record, path)
    return lines + ([failed] if failed else []), acted

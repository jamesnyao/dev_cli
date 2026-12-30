"""`ai work-monitor`: the deterministic part of the team's 5-minute check. It reads the team's state and prints one line
per item that needs action, so nothing is printed when all is well, including a `<user>:` line (`user.key`) for
each open thread the user opened on an open PR an active WIP lists, and a line for each change on a published one until
it completes (`watch_lines`). `status` prints them for anyone. `run`, the scheduled pass, holds back a line it printed
within the last hour, so an unchanged item wakes no one again until it is an hour old, flags each thread and change
once (again only if it clears and returns), and always prints one `hourly:` line on its first run in each clock hour,
so its caller wakes at least hourly; its one write is that hold record."""

import argparse
from datetime import datetime, timedelta, timezone
import html
import json
import os
from pathlib import Path
import re
import subprocess

from dev_cli.ai import teammate
# Imported here, not when the hourly is due, so a run that spans an install never mixes versions.
from dev_cli.ai import status_update
from dev_cli.ai import app
from dev_cli.ai import blocked
from dev_cli.ai import pop
from dev_cli.ai import stats_downtime
from dev_cli.core import user
from dev_cli.ai import _session_runtime as session_runtime
from dev_cli.dev import work
from dev_cli.dev.pr import descriptions

ASKS = "## {user}'s asks"  # with the user's name
REPEAT = timedelta(hours=1)
STALL = timedelta(hours=1)
HOURLY = 'hourly'
# The Copilot runtime names the session whose tool shell runs a command.
RUNNER_ENV = 'COPILOT_AGENT_SESSION_ID'
HEARTBEAT = 'session-heartbeat'  # the caller when the heartbeat runs the work monitor (ai.teamTick keepalive)
# tick.json key prefix for one of the user's threads already flagged: "<user.key> <pr>:<thread>".
FINAL = 'final '  # tick.json key prefix for a stalled final-look handoff already flagged
STALL_FINAL = timedelta(minutes=30)
HANDOFF = 'handoff '  # tick.json key prefix for a ready draft already flagged as missing its handoff
STALL_HANDOFF = timedelta(minutes=30)
POLICY = 'policy '  # tick.json key prefix for a reviewed draft whose checks passed, already flagged
DESC = 'desc '  # tick.json key prefix for a description edited outside the tooling, already flagged
WATCH = 'watch '  # tick.json key prefix for a change on a published PR already flagged (`watch_lines`)
CLOSED = timedelta(hours=1)  # how long a merge or abandon stays news, so a run sees it across a short outage
TAG = re.compile(r'<[^>]+>')  # an HTML tag in a comment, as the AI code review wraps its text in styled spans
HANDOFF_TIME = re.compile(r'(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})')
DURATION = re.compile(r'\b\d+[mh]\b')
OPEN_ASK = re.compile(r'- \[open\] (\w+): (.+)')
ASK_ENTRY = re.compile(r'\bid: ([\w.-]+)')  # an ask's work entry, as work.txt names it: "id: batch-trusted-pool"


def _check_lines(found):
    """`ai teammate check`'s problems and each member's live activity, from `team.survey`."""
    problems = [f"check: {found['note']}"] if found['note'] else []
    for member, entry in found['members'].items():
        if not entry['row'] and entry['activity'] != 'offline':
            problems.append(f'check: {member} has no session')
        problems += [f'check: {member}: {item}' for item in entry['drift']]
    problems += [f"check: stale {row['id']} ({row['stale']})" for row in found['extras'] if row.get('stale')]
    return problems, {member: entry['activity'] for member, entry in found['members'].items()}


def open_asks(path):
    """(owner name, text) for each `- [open] Owner: text` line under the state file's `<user>'s asks` heading."""
    try:
        text = Path(path).read_text(encoding='utf-8')
    except OSError as error:
        return [('?', f'could not read {path}: {error.strerror}')]
    section = text.partition(f"\n{ASKS.format(user=user.name())}\n")[2].split('\n## ')[0]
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
    times = [event['timestamp'] for event in session_runtime.session_events(path, 'assistant.turn_end')]
    return teammate.event_time(max(times)) if times else None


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
    """A line when the member's mode no longer follows the user, by `session_runtime.wanted_mode`. The user is present
    when they wrote, or took an action only they take on a team PR (`acted`), within `idle`."""
    last = max(filter(None, [session_runtime.user_last(row, channels, root), acted]), default=None)
    mode = row.get('mode')
    want = session_runtime.wanted_mode(mode, last, session_runtime.away_since(root / row['id'] / 'events.jsonl'), now,
                                       idle)
    if mode not in ('interactive', 'autopilot') or want == mode:
        return None
    if want == 'autopilot':
        return f"presence: {user.name()} idle {_quiet(now, last, 'all day')}: set {member} to autopilot"
    how = 'acted on a PR' if acted and last == acted else 'wrote'
    return (f'presence: {user.name()} back ({how} {last.astimezone():%H:%M}): set {member} interactive and '
            'greet them')


def runner_problem(members, found, caller, keepalive=False):
    """Why `caller` may not run the work monitor's scheduled pass, or None. Only the scheduled member's live session
    consumes the hold record, so a host left running after a cutover can't take its lines or its hourly line; with
    `keepalive` (ai.teamTick), only the session heartbeat's own run does."""
    if keepalive:
        return None if caller == HEARTBEAT else ('the session heartbeat runs the work monitor (ai.teamTick keepalive); '
                                                 f"use ai work-monitor status here (caller {caller or 'unknown'})")
    if caller == HEARTBEAT:
        return 'the session heartbeat runs the work monitor only with ai.teamTick keepalive'
    runners = [member for member, spec in members.items() if spec.get('scheduled')]
    if len(runners) != 1:
        return f'{len(runners)} roster members are scheduled; exactly one runs the work monitor'
    row = (found['members'].get(runners[0]) or {}).get('row')
    if not row:
        return f'{runners[0]} has no live session to run the work monitor'
    if caller != row['id']:
        return (f"session {caller or 'unknown'} is not {runners[0]}'s live session {row['id']}"
                + ('' if caller else f' ({RUNNER_ENV} is unset)'))
    return None


def workable(lists):
    """Each owner's active entries, as `work.active_owners` maps them, without those gated on someone else, which
    she can't be stalled on: a WIP whose header says `State: waiting`, waits on its rollout (`State: shipped`, or
    waiting on `rollout (...)`), or has a PR sitting with the user (`<user> waits:`) in any state but `active`, where
    other work goes on; and a ledger entry with a `- Waiting on:` line."""
    owners, _ = work.active_owners(lists)
    waits = work.waits_field()
    works = [path for path, kind in lists.items() if kind == 'work']
    waiting = {entry for path in works for entry, header, _ in stats_downtime.active_wips(path)
               if header and (header.get('State') == 'waiting'
                              or (waits in header and header.get('State') != 'active'))}
    waiting |= {entry for path in works for entry in work.rollout_waits(path)}
    waiting |= {entry for path, kind in lists.items() if kind == 'ledger' for entry in work.ledger_waiting(path)}
    return {name: [entry for entry in entries if entry not in waiting] for name, entries in owners.items()}


def tick(members, options, agents, lists, github, now, found=None, acted=None):  # pylint: disable=too-many-arguments
    """Return the action lines: team check problems, work check findings, idle members with no job, idle owners whose
    jobs have stalled, the user's open asks whose owner is idle, and presence."""
    if found is None:
        try:
            found = teammate.live_survey(members, github, agents)
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            return [f'check: failed: {error}']
    lines, activity = _check_lines(found)
    lines += [f'work: {finding}' for finding in work.check(lists)]
    owners = workable(lists)
    names = {spec['name'].casefold(): member for member, spec in members.items()}
    rows = {member: entry['row'] for member, entry in found['members'].items()}
    for member, spec in members.items():
        jobs = owners.get(spec['name'].casefold())
        if activity.get(member) != 'idle' or any(spec.get(flag) for flag in teammate.MEMBER_FLAGS):
            continue
        lines.append(stalled(member, jobs, rows[member], teammate.session_root(), now) if jobs
                     else f'idle with no job: {member}')
    headers = {entry: header or {} for path, kind in lists.items() if kind == 'work'
               for entry, header, _ in stats_downtime.active_wips(path)}
    for owner, text in open_asks(options['state']):
        owner = ask_owner(owner, text, headers)
        if owner is None:
            continue
        member = names.get(owner.casefold())
        if member is None or activity.get(member) == 'idle':
            lines.append(f"ask: open, {owner} {'idle' if member else 'is not on the roster'}: {text}")
    row = rows.get(options['presence'])
    if row:
        channels = session_runtime.user_channels(rows, members, options.get('via', []))
        lines.append(presence(options['presence'], row, channels, teammate.session_root(), now,
                              timedelta(minutes=options.get('idleMinutes', 30)), acted))
    return [line for line in lines if line]


# The lines `tick` writes about how the team stands now, which a later `tick` can re-check (`states`).
STATES = ('check:', 'work:', 'idle with no job:', 'stalled:', 'ask:')


def states(roster, options, agents, work_lists, expand, found, now):  # pylint: disable=too-many-arguments
    """`tick`'s lines now, from the live survey `found`: a held `STATES` line still holds only while one of these
    matches it but for its durations."""
    members = teammate.members(roster, agents, list(teammate.roster(roster)))
    lists = work.configured(work_lists or {}, expand)
    return tick(members, {**options, 'state': expand(options['state'])}, agents, lists, app.github_command(), now,
                found)


def _work_wips(lists):
    """The active WIPs of the configured work list, as `stats_downtime.active_wips` yields them; none without one."""
    paths = [path for path, kind in lists.items() if kind == 'work']
    return stats_downtime.active_wips(paths[0]) if paths else ()


def user_lines(lists, dev, since=None):
    """({"<pr>:<thread>": line} for each open thread the user opened on an open PR that an active WIP lists, the PR IDs
    it could not read, a line for each read that failed, and when the user last took an action only they take on one
    of those PRs, including PRs closed at or after `since`). A PR two WIPs list is read once."""
    found, failed, unknown, reads, actions, key = {}, set(), [], {}, [], user.key()
    for entry, header, text in _work_wips(lists):
        if header is None:
            continue
        try:
            links = work.linked_prs(text)
        except ValueError as error:
            unknown.append(f'{key}: unknown: {entry}: {error}')
            continue
        for link in links:
            pr_id = link[3]
            if pr_id not in reads:
                try:
                    reads[pr_id] = stats_downtime.read_threads(dev, *link, closed_since=since)
                    if reads[pr_id] and (stamp := stats_downtime.user_action(*reads[pr_id])):
                        actions.append(stamp)
                except (OSError, ValueError, KeyError, TypeError) as error:
                    reads[pr_id] = None
                    failed.add(pr_id)
                    unknown.append(f'{key}: unknown: !{pr_id}: {error}')
            if not reads[pr_id] or reads[pr_id][0].get('status', 'active') != 'active':
                continue
            for thread in stats_downtime.user_threads(*reads[pr_id]):
                first = ' '.join((thread['comments'][0].get('content') or '').split())[:100]
                found[f"{pr_id}:{thread['id']}"] = (f"{key}: new thread {thread['id']} on !{pr_id} for "
                                                    f"{header['Owner']} ({entry}): {first}")
    return found, failed, unknown, max(actions, default=None)


def watch_lines(lists, dev, now):
    """{key: line} for each change on a published PR an active WIP lists, naming the WIP's owner, from its publish
    until it completes: an open thread someone outside the team opened (`outside_threads`: a reviewer, or a bot such
    as the AI code review that comments a few minutes after a publish), as "<pr>:<thread>"; a blocking check that
    failed, or whose pass ADO no longer accepts, as "<pr>:failed:<check>" or "<pr>:expired:<check>"; and its merge or
    abandon, which ends the watch, as "<pr>:closed" for CLOSED after it. A PR that can't be read is skipped;
    `user_lines` reports it."""
    found, seen = {}, set()
    for entry, header, text in _work_wips(lists):
        try:
            links = work.linked_prs(text) if header else []
        except ValueError:
            continue
        for link in links:
            if link[3] in seen:
                continue
            seen.add(link[3])
            pr_id, owner = link[3], f"for {header['Owner']} ({entry})"
            try:
                read = stats_downtime.read_threads(dev, *link, closed_since=now - CLOSED)
                if not read or read[0].get('isDraft'):
                    continue
                if read[0].get('status') != 'active':
                    found[f'{pr_id}:closed'] = (f"{'merged' if read[0].get('status') == 'completed' else 'abandoned'}: "
                                                f'!{pr_id} {owner}')
                    continue
                evaluations = stats_downtime.read_evaluations(dev, link[0], read[0])
            except (OSError, ValueError, KeyError, TypeError):
                continue
            for thread in stats_downtime.outside_threads(*read):
                first = stats_downtime.first_text(thread)
                # Quoted as its author's words, escaped, so an outside comment reads as data in the monitor's line.
                said = json.dumps(' '.join(html.unescape(TAG.sub(' ', first.get('content') or '')).split())[:100],
                                  ensure_ascii=False)
                where = (thread.get('threadContext') or {}).get('filePath')
                found[f"{pr_id}:{thread['id']}"] = (
                    f"comment: new thread {thread['id']} on !{pr_id}{f' {where}' if where else ''} {owner}: "
                    f"{(first.get('author') or {}).get('displayName') or 'someone'} wrote {said}")
            for kind, names in (('failed', stats_downtime.policies(evaluations, stats_downtime.FAILED)),
                                ('expired', stats_downtime.policies(evaluations, ('approved', 'queued'), stale=True))):
                found.update({f'{pr_id}:{kind}:{name}': f'policy {kind}: !{pr_id} {name} {owner}' for name in names})
    return found


def policy_lines(lists, dev):
    """(lines, {"<pr>:<head>": line}) that wake an owner once her PR's checks have all passed
    (`stats_downtime.policies_done`): a `policy done:` line for each WIP waiting on `policy` whose open PRs all passed,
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
            for link in work.linked_prs(text):
                read = stats_downtime.read_pr(dev, *link)
                if read:
                    pr, iterations, _, evaluations = read
                    done.append((link[3], pr, stats_downtime.policies_done(
                        evaluations, stats_downtime.read_statuses(dev, *link), iterations)))
        except (OSError, ValueError, KeyError, TypeError) as error:
            lines.append(f'policy: unknown: {entry}: {error}')
            continue
        if waiting and done and all(passed for *_, passed in done):
            finished = max(passed[1] for *_, passed in done).astimezone()
            what = '; '.join(f'!{pr_id} {passed[0]}' for pr_id, _, passed in done)
            lines.append(f"policy done: {entry} ({header['Owner']}): {what} succeeded at {finished:%H:%M}")
        for pr_id, pr, passed in done if reviewing else ():
            head = (pr.get('lastMergeSourceCommit') or {}).get('commitId', '')
            if passed and head and pr.get('isDraft') and stats_downtime.review_stage(text, pr_id, pr)[0] == 'review':
                once[f'{pr_id}:{head[:10]}'] = (f"policy done: {entry} ({header['Owner']}): !{pr_id} {passed[0]} "
                                                f"succeeded at {passed[1].astimezone():%H:%M}, no handoff since")
    return lines, once


def desc_lines(lists, dev):
    """{"<pr>:<fingerprint>": line} for each open PR an active WIP lists whose live description matches neither the
    tooling's last write to it nor one it is making (`pr_descriptions.written`). The team writes under the
    user's account, so such an edit is theirs. A PR the tooling never wrote, or that can't be read, is skipped;
    `user_lines` reports unread PRs."""
    found, seen = {}, set()
    for entry, header, text in _work_wips(lists):
        try:
            links = work.linked_prs(text) if header else []
        except ValueError:
            continue
        for link in links:
            if link[3] in seen:
                continue
            seen.add(link[3])
            try:
                ours = descriptions.written(link[0], link[3])
                read = stats_downtime.read_threads(dev, *link) if ours else None
                # Read again after the live PR: a tooling write that landed between the two reads recorded its
                # in-flight fingerprint before it wrote, so only this second read is sure to see it.
                ours, titled = descriptions.written(link[0], link[3]), descriptions.titles(link[0], link[3])
            except (OSError, ValueError, KeyError, TypeError):
                continue
            live = descriptions.fingerprint(read[0].get('description')) if read else None
            if live and live not in ours:
                found[f'{link[3]}:{live[:12]}'] = (f"desc edited by {user.name()}: !{link[3]} ({entry}, "
                                                   f"{header['Owner']}), no longer the tooling's last write; once "
                                                   f'reviewed, run dev pr desc --id {link[3]} --reviewed {live[:12]}')
            title = descriptions.fingerprint(read[0].get('title')) if read and titled else None
            if title and title not in titled:
                found[f'{link[3]}:title:{title[:12]}'] = (f"title edited by {user.name()}: !{link[3]} ({entry}, "
                                                          f"{header['Owner']}), no longer the tooling's last write; "
                                                          f'once reviewed, run dev pr desc --id {link[3]} --reviewed '
                                                          f'{title[:12]}')
    return found


def _unread(saved, prefix, unread):
    """The "<pr>:<thread>" keys flagged under `prefix` whose PR is in `unread`, this run's PRs it could not read."""
    return {key[len(prefix):] for key in saved
            if key.startswith(prefix) and int(key[len(prefix):].split(':')[0]) in unread}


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
    ... final look" line has no later `Ready for <user>:` line and is over STALL_FINAL old, or carries no readable
    time, so a new handoff after re-review is a new item. When the section's PR still waits on something before the
    final look (a policy that needs a run, an unanswered thread), the line names who it waits on instead, under its
    own key, so the final-look line still flags once that clears."""
    found = {}
    for entry, header, text in _work_wips(lists):
        if header is None:
            continue
        for start, end in work.coverage_sections(text):
            section = text[start:end]
            handoffs = list(work.HANDED_OFF.finditer(section))
            if not handoffs:
                continue
            last = handoffs[-1]
            line = section[section.rfind('\n', 0, last.start()) + 1:].split('\n', 1)[0]
            ready = user.pattern(stats_downtime.READY, re.IGNORECASE)
            if ready.search(section, last.start()) or _ready_at(line, section, text):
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
    pinned = stats_downtime.HEAD.search(handoff)
    if not pinned:
        return False
    outside = stats_downtime.outside_coverage(text)
    ready = user.pattern(stats_downtime.READY, re.IGNORECASE)
    readies = ready.findall(section) + ready.findall(outside)
    return any(sha.startswith(pinned.group(1)) or pinned.group(1).startswith(sha) for sha in readies)


def _held(text, section, dev, owner):
    """("held", "!<pr> <reason>: <who>") when the section's open PR still waits on something before its final look,
    ("unknown", error) when it cannot be read, else (None, None): it waits on nothing else, is closed, or the section
    names no one PR."""
    try:
        links = work.linked_prs(text)
    except ValueError:
        return None, None
    first = section.splitlines()[0]
    links = [link for link in links if str(link[3]) in first] or (links if len(links) == 1 else [])
    if len(links) != 1:
        return None, None
    try:
        read = stats_downtime.read_pr(dev, *links[0])
    except (OSError, ValueError, KeyError, TypeError) as error:
        return 'unknown', str(error)
    if not read:
        return None, None
    pr, _, threads, evaluations = read
    waits, reason = stats_downtime.waits_on(pr, threads, evaluations, owner)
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
            links = work.linked_prs(text)
        except ValueError:
            continue  # user_lines reports the WIP
        for link in links:
            pr_id = link[3]
            try:
                read = stats_downtime.read_pr(dev, *link)
            except (OSError, ValueError, KeyError, TypeError) as error:
                unknown.append(f'handoff: unknown: !{pr_id}: {error}')
                continue
            if not read or not read[0].get('isDraft'):
                continue
            pr, iterations, threads, evaluations = read
            idle = now - stats_downtime.last_progress(pr, iterations, threads)
            waiting = stats_downtime.waits_on(pr, threads, evaluations, header['Owner'])[0]
            if idle < STALL_HANDOFF or waiting != 'review' or not stats_downtime.handoff_due(text, pr_id, pr):
                continue
            head = pr['lastMergeSourceCommit']['commitId'][:10]
            quiet = stats_downtime.duration(idle)
            found[f'{pr_id}:{head}'] = (f"handoff: !{pr_id} ({entry}) passes every cell at head {head} with green "
                                        f"checks, idle {quiet}, but has no final-look handoff: "
                                        f"{header['Owner']}")
    return found, unknown


def hourly_line(lists, dev, now):
    """The `hourly:` line: the three tasks `ai stats downtime` finds idle longest, or why it could not measure them."""
    paths = [path for path, kind in lists.items() if kind == 'work']
    if not paths:
        return 'hourly: downtime unknown: no work list'
    try:
        rows = stats_downtime.tasks(paths[0], dev, now)
    except (OSError, ValueError, KeyError, TypeError) as error:
        return f'hourly: downtime unknown: {error}'
    worst = [' '.join(line.split()) for line in stats_downtime.report([row for row in rows if row[0] is not None])
             if not line.startswith('waiting:')][:3]
    unknown = sum(row[1] == '?' for row in rows)
    tail = [f'{unknown} unknown'] if unknown else []
    return 'hourly: downtime worst: ' + '; '.join((worst or ['no idle task']) + tail)


def hourly_lines(hourly, now):
    """The work monitor's fallback for the user's hourly update: send it itself when none was recorded in the last 45
    minutes and the team isn't at EOD. `hourly()` returns the `status_update.Hourly` that drafts and sends it."""
    try:
        updater = hourly()
        if not status_update.due(now) or updater.at_eod():
            return []
        sent, detail = updater.send(now)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return [f'hourly update: NOT sent: {error}']
    return [f"hourly update: {'sent by the work monitor' if sent else 'NOT sent'}: {detail}"]


def _hour(moment):
    return moment.astimezone().replace(minute=0, second=0, microsecond=0)


def _saved(path):
    """The record the last scheduled run saved, empty when it can't be read."""
    try:
        record = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _last_hourly(saved):
    """When the scheduled run last printed its hourly line, None when the record has none."""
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
             if keys[line] not in seen or now - seen[keys[line]] >= REPEAT]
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
        return f'work-monitor: could not record what it printed ({error.strerror}); the next run repeats these lines'
    return None


def main(roster, options, agents, work_lists, expand, arguments=(), dev=None, metrics=None, hourly=None):  # pylint: disable=too-many-arguments
    """Run `ai work-monitor run|status` from the `ai.team` roster and `ai.teamTick` options; exit 1 when it printed
    anything. `dev` reads the PRs behind the user's thread lines and the scheduled run's hourly downtime line."""
    parser = argparse.ArgumentParser(prog='ai work-monitor', description='One line per team item that needs action.')
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('run', help='The scheduled pass: hold back lines printed within the last hour, print the hourly '
                                   'line once per clock hour, and record what it prints (the heartbeat runs it)')
    actions.add_parser('status', help='Print every line that needs action now, recording nothing')
    args = parser.parse_args(list(arguments))
    lines, _ = run(roster, options, agents, work_lists, expand, args.action == 'run', os.environ.get(RUNNER_ENV),
                   dev, metrics, hourly)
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
    """(the work monitor's lines, the user's newest PR action that only they take, or None). With `new`, the
    scheduled run: only its `caller` (`runner_problem`) consumes the hold record; `found` is a `team.live_survey` the
    caller already has."""
    members = teammate.members(roster, agents, list(teammate.roster(roster)))
    valid_options(options, members)
    now = datetime.now(timezone.utc)
    lists = work.configured(work_lists or {}, expand)
    github = app.github_command()
    if new:
        try:
            found = found or teammate.live_survey(members, github, agents)
            problem = runner_problem(members, found, caller, options.get('keepalive', False))
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            problem = f'could not verify the runner: {error}'
        if problem:
            session_runtime.log_refusal(now, caller, problem)
            return [f'work-monitor: refused, nothing consumed: {problem}'], None
    idle = timedelta(minutes=options.get('idleMinutes', 30))
    dev = stats_downtime.ReadOnce(dev)
    threads, unread, unknown, acted = user_lines(lists, dev, now - idle)
    lines = tick(members, {**options, 'state': expand(options['state'])}, agents, lists, github, now, found, acted)
    finals = final_look_lines(lists, now, dev)
    handoffs, missing = handoff_lines(lists, dev, now)
    policies, passed = policy_lines(lists, dev)
    descs = desc_lines(lists, dev)
    watched = watch_lines(lists, dev, now)
    lines += unknown + missing + policies
    record, path = None, session_runtime.state_dir() / 'tick.json'
    if new:
        saved = _saved(path)
        last = _last_hourly(saved)
        owners = workable(lists)
        # A member with no job who takes a turn (a review, a reply) and goes idle again is no news within the hour.
        jobless = {f'idle with no job: {member}' for member, spec in members.items()
                   if not owners.get(spec['name'].casefold())}
        lines, record = fresh(lines, now, path, jobless)
        # A thread stays flagged while its PR can't be read, so it doesn't flag again when the read recovers.
        mine = f'{user.key()} '
        for items, prefix, held in ((threads, mine, _unread(saved, mine, unread)), (finals, FINAL, ()),
                                    (handoffs, HANDOFF, ()), (passed, POLICY, ()), (descs, DESC, ()),
                                    (watched, WATCH, _unread(saved, WATCH, unread))):
            new, flagged = _flag_once(items, saved, now, prefix, held)
            lines += new
            record.update(flagged)
        if last is None or _hour(last) != _hour(now):
            lines.append(hourly_line(lists, dev, now))
            if metrics:
                lines.append('hourly: metrics: ' + '; '.join(metrics(now)))
            lines += blocked.lines_for_tick(expand(options['state']), lists, dev)
            last = now
        record[HOURLY] = last.isoformat()
        lines += pop.tick_lines()
        if hourly:
            lines += hourly_lines(hourly, now)
    else:
        lines += [*threads.values(), *watched.values(), *finals.values(), *handoffs.values(), *passed.values(),
                  *descs.values()]
    failed = record is not None and remember(record, path)
    return lines + ([failed] if failed else []), acted

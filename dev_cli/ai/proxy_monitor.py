"""`ai proxy-monitor`: compares the relay guard's call log with what proxy posted to the user's chat.

On a call, a teammate speaking to another sends proxy one message and the identical text straight to each addressee,
headed "🟧 P to 🟨 C, 17:42:", so the group chat and the replies that follow can be checked. The relay guard (rcfiles
cloud-relay-guard) appends a fingerprint of each headed send to calls.jsonl: when, the sending session, the speaker its
header names, the target session, and a sha256 of the text and of the text after its header, never the text.
`mismatches` reads proxy's chat and reports, without text, each logged message she never posted or posted altered, each
group message she posted that no teammate logged, and each header whose speaker isn't the sending session's member.
Entries younger than two minutes wait for the next run; checked ones are pruned. Each run also keeps the fingerprints of
the posts it read for an hour (calls.shown.json), since the app keeps only proxy's last few minutes of chat when she's
busy, and a post can leave it before its send is old enough to check.
"""

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time

from dev_cli.ai import app
from dev_cli.ai import _commands as commands

SETTLE = timedelta(minutes=2)
# Older entries may have left the 100 messages the app prints, so they are dropped unchecked, with a line.
HORIZON = timedelta(hours=1)
NEAR = timedelta(minutes=3)
# Proxy's reply line, `*reply* 🟦 A — *9:41 PM*`, or on a call `*reply* 🟦 A — *9:41 PM — cc* 🟥 L, 🟪 R` with the
# post's other recipients and its header dropped; the dash is a long one, a hyphen in an earlier form, and absent in
# the oldest, `*reply* 🟦 A *9:41 PM*`.
REPLY = re.compile(r'\*reply\* \S+ ?([A-Z]) (?:[-—] )?\*(\d{1,2}:\d{2} [AP]M)(?:\*| [-—] cc\* (\S.*))')
# Where a post's text ends: the next status or reply line (one message can carry several), or the next turn.
BREAK = re.compile(r'(?m)^(?:\*\w+\* .*\*\d{1,2}:\d{2} [AP]M(?:\*| [-—] cc\* .+)|User:|Assistant:)$')
HEADED = re.compile(r'\S+\s*[A-Z]\s+to\s+.+?,\s*\d{1,2}:\d{2}\s*:')


def log_path():
    return Path(os.environ.get('TEAM_CALLS_LOG') or
                Path.home() / '.dev_temp' / 'dev_cli' / 'team-watchdog' / 'calls.jsonl')


def fingerprint(text):
    """The guard's sha256: the text with line endings and outer whitespace aside."""
    return hashlib.sha256(text.replace('\r\n', '\n').strip().encode('utf-8')).hexdigest()


def words(text):
    """The guard's `wordsSha256`: the words alone, so a post proxy laid out with another blank line still matches."""
    return hashlib.sha256(' '.join(text.split()).encode('utf-8')).hexdigest()


def posts(github, proxy_session, now):
    """Proxy's reply posts in her last 100 messages, oldest first: {speaker, at, sha256, words, headed}. Only her own
    turns count: a reply line quoted in a message to her, such as the user's, is not a post. A post is headed (a group
    message) when it opens with a call header or its reply line names others as cc."""
    result = subprocess.run([github, 'session', 'log', '--json', '--last', '100', proxy_session], capture_output=True,
                            text=True, encoding='utf-8', errors='replace', timeout=60, check=False)
    if result.returncode:
        raise ValueError(f'github session log {proxy_session} failed: {(result.stderr or result.stdout).strip()}')
    transcript = json.loads(result.stdout).get('transcript', '')
    marks = list(BREAK.finditer(transcript))
    found, turn = [], None
    for mark, following in zip(marks, marks[1:] + [None]):
        if mark[0] in ('User:', 'Assistant:'):
            turn = mark[0]
            continue
        match = REPLY.fullmatch(mark[0])
        if not match or turn != 'Assistant:':
            continue
        local = now.astimezone()
        clock = datetime.strptime(match[2], '%I:%M %p')
        at = local.replace(hour=clock.hour, minute=clock.minute, second=0, microsecond=0)
        body = transcript[mark.end():following.start() if following else len(transcript)]
        found.append({'speaker': match[1], 'at': at - timedelta(days=1) if at > local + timedelta(minutes=1) else at,
                      'sha256': fingerprint(body), 'words': words(body),
                      'headed': bool(match[3] or HEADED.match(body.strip()))})
    return found


def _entries(*files):
    """The entries in `files`, once each: a run that stopped early leaves its lines in both."""
    lines = []
    for file in files:
        try:
            lines += file.read_text(encoding='utf-8').splitlines()
        except FileNotFoundError:
            continue
    found = []
    for line in dict.fromkeys(lines):
        try:
            entry = json.loads(line)
            found.append({**entry, 'line': line, 'at': datetime.fromisoformat(entry['at'].replace('Z', '+00:00'))})
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return found


def _take(log, checking):
    """Move the log aside so the guard starts a fresh one; a file left by a run that stopped early is read first."""
    if checking.exists():
        return
    for attempt in range(3):
        try:
            os.replace(log, checking)
            return
        except FileNotFoundError:
            return
        except PermissionError:
            # The guard holds the file only while it appends a line.
            if attempt == 2:
                raise
            time.sleep(0.05)


def _write(file, text):
    spare = file.with_name(file.name + '.tmp')
    spare.write_text(text, encoding='utf-8')
    os.replace(spare, file)


def _hashes(entry):
    return {entry['sha256'], entry.get('bodySha256'), entry.get('wordsSha256'), entry.get('bodyWordsSha256')} - {None}


def _post_hashes(post):
    return {post['sha256'], post.get('words')} - {None}


def _key(post):
    return f"{post['speaker']}|{post['at']:%H:%M}|{post['sha256']}"


def _known(file, shown, now):
    """The posts this run read, with those earlier runs read within HORIZON of first reading them. The app keeps only
    proxy's last few minutes of chat when it's busy, so a post can leave the transcript before its send is old enough
    to check."""
    try:
        kept = json.loads(file.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        kept = []
    known = {}
    for post in kept if isinstance(kept, list) else []:
        try:
            post = {**post, 'at': datetime.fromisoformat(post['at']), 'read': datetime.fromisoformat(post['read'])}
        except (KeyError, TypeError, ValueError):
            continue
        if now - post['read'] <= HORIZON:
            known[_key(post)] = post
    for post in shown:
        known.setdefault(_key(post), {**post, 'read': now})
    return sorted(known.values(), key=lambda post: post['at'])


def mismatches(github, proxy_session, now, log=None, settings=app.settings, unlogged=frozenset()):  # pylint: disable=too-many-arguments
    """One line per mismatch between the call log and proxy's chat, with no message text; prunes what it checked.
    A group post from an `unlogged` speaker (an occasional member, whose sends log on her own machine) can't be
    checked here, so it is never flagged."""
    log = Path(log or log_path())
    checking, pending = log.with_name(log.name + '.checking'), log.with_name(log.name + '.pending')
    seen_file, shown_file = log.with_name('calls.posts.json'), log.with_name('calls.shown.json')
    shown = _known(shown_file, posts(github, proxy_session, now), now)
    _take(log, checking)
    entries = _entries(pending, checking)
    due = [entry for entry in entries if now - entry['at'] >= SETTLE]
    stale = [entry for entry in due if now - entry['at'] > HORIZON]
    due = [entry for entry in due if entry not in stale]
    try:
        seen = set(json.loads(seen_file.read_text(encoding='utf-8')))
        first = False
    except (OSError, ValueError, TypeError):
        seen, first = set(), True
    lines = [f'call: {len(stale)} logged message(s) over an hour old were not checked'] if stale else []

    # Entries match any post, even one already counted, so a run that stopped early can check them again. Proxy posts
    # a group message without its header, which the guard fingerprints apart as `bodySha256`, and may lay it out with
    # other blank lines, which its words hashes (`wordsSha256`, `bodyWordsSha256`) leave aside. A post can't precede
    # its send, so a short body sent again ("Done.") never matches a post kept from earlier in the hour; NEAR allows
    # for proxy writing her reply time by hand, a few minutes early at times.
    unmatched = list(shown)
    missing = []
    for entry in (entry for entry in due if entry.get('to') == [proxy_session]):
        match = next((post for post in unmatched
                      if _post_hashes(post) & _hashes(entry) and post['at'] >= entry['at'] - NEAR), None)
        if match:
            unmatched.remove(match)
            seen.add(_key(match))
        else:
            missing.append(entry)
    logged = {digest for entry in entries for digest in _hashes(entry)}
    extra = [post for post in unmatched
             if post['headed'] and _key(post) not in seen and not _post_hashes(post) & logged
             and post['speaker'] not in unlogged and now - post['at'] >= SETTLE]
    for entry in missing:
        when = entry['at'].astimezone()
        near = next((post for post in extra
                     if post['speaker'] == entry.get('speaker') and abs(post['at'] - when) <= NEAR), None)
        if near:
            extra.remove(near)
            seen.add(_key(near))
            lines.append(f"call: {entry.get('speaker')}'s {when:%H:%M} message reached the user's chat with different "
                         f"text at {near['at']:%H:%M}")
        else:
            lines.append(f"call: {entry.get('speaker')}'s {when:%H:%M} message never reached the user's chat")
    for post in extra:
        seen.add(_key(post))
        if not first:
            lines.append(f"call: proxy posted a group message from {post['speaker']} at {post['at']:%H:%M} that no "
                         'teammate logged sending her')

    agents = {session: spec.get('agent') for session, spec in settings(sorted({e['from'] for e in due})).items()}
    for sender, speaker in sorted({(entry['from'], entry.get('speaker')) for entry in due}):
        agent = agents.get(sender)
        if not agent or agent[0].upper() != speaker:
            runs = f'runs {agent}' if agent else ('runs no agent' if sender in agents else "isn't in the app")
            lines.append(f'call: a message headed {speaker} came from session {sender}, which {runs}')

    # The checked lines go only after the posts they matched are counted, so a stop between leaves nothing misread.
    waiting = [entry['line'] for entry in entries if entry not in due and entry not in stale]
    _write(pending, ''.join(line + '\n' for line in waiting))
    _write(seen_file, json.dumps(sorted(seen & {_key(post) for post in shown})))
    _write(shown_file, json.dumps([{**post, 'at': post['at'].isoformat(), 'read': post['read'].isoformat()}
                                   for post in shown]))
    checking.unlink(missing_ok=True)
    return lines


def proxy_chat(roster):
    """The cloud member's pinned chat in the `ai.team` roster, which posts to the user's chat, or None."""
    return next((spec['session'] for spec in (roster or {}).values()
                 if isinstance(spec, dict) and spec.get('location') == 'cloud' and spec.get('session')), None)


def unlogged_speakers(roster):
    """The initials of occasional members, as the guard derives them from agent IDs; their sends log on their own
    machine, which this computer can't read."""
    return frozenset(member[:1].upper() for member, spec in (roster or {}).items()
                     if isinstance(spec, dict) and spec.get('occasional'))


def main(config, arguments, github=None, now=None):
    """`ai proxy-monitor run|status`. `run`, the scheduled pass the heartbeat makes every 5 minutes, prints a line per
    mismatch and prunes what it checked; `status` counts what waits, read-only."""
    parser = argparse.ArgumentParser(prog='ai proxy-monitor',
                                     description='Checks that what the user saw on a call matches what was sent.')
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('run', help='The scheduled pass: report each mismatch and prune what it checked (the '
                                   'heartbeat runs it)')
    actions.add_parser('status', help='Count the logged sends waiting for a check, recording nothing')
    args = parser.parse_args(list(arguments))
    now = now or datetime.now(timezone.utc)
    log = log_path()
    if args.action == 'status':
        waiting = _entries(log, log.with_name(log.name + '.checking'), log.with_name(log.name + '.pending'))
        settling = sum(1 for entry in waiting if now - entry['at'] < SETTLE)
        print(f'{len(waiting)} logged send(s) waiting for a check, {settling} still settling (under '
              f'{int(SETTLE.total_seconds() // 60)} minutes old)')
        return 0
    refused = commands.refuse_session('proxy-monitor')
    if refused:
        raise ValueError(refused)
    team = (config.get('ai') or {}).get('team')
    session = proxy_chat(team)
    if not session:
        raise ValueError('proxy-monitor needs a cloud member with a pinned session in ai.team')
    lines = mismatches(github or app.github_command(), session, now, unlogged=unlogged_speakers(team))
    for line in lines:
        print(line)
    return 1 if lines else 0

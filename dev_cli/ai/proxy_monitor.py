"""`ai proxy-monitor`: compares the relay guard's call log with what proxy posted to the user's chat.

On a call, a teammate speaking to another sends proxy one message and the identical text straight to each addressee,
headed "🟧 P to 🟨 C, 17:42:", so the group chat and the replies that follow can be checked. The relay guard (rcfiles
cloud-relay-guard) appends a fingerprint of each headed send to calls.jsonl: when, the sending session, the speaker its
header names, the target session, and a sha256 of the text and of the text after its header, never the text.
`mismatches` reads proxy's chat and reports, without text, each logged message she never posted or posted altered, each
group message she posted that no teammate logged, and each header whose speaker isn't the sending session's member.
Entries younger than two minutes wait for the next run; checked ones are pruned. Each run also keeps the fingerprints of
the posts it read for an hour (calls.shown.json), since the app keeps only proxy's last few minutes of chat when she's
busy, and a post can leave it before its send is old enough to check. It also folds proxy's joined and left lines into
the call roster (calls.roster.json), which `ai call` shows and corrects and the relay guard reads.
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
from dev_cli.ai import _session_runtime as session_runtime
from dev_cli.ai import teammate
from dev_cli.core import user as core_user

SETTLE = timedelta(minutes=2)
# Older entries may have left the 100 messages the app prints, so they are dropped unchecked, with a line.
HORIZON = timedelta(hours=1)
NEAR = timedelta(minutes=3)
# Proxy's reply line, `*reply* 🟦 A — *9:41 PM*`, or on a call `*reply* 🟦 A — *9:41 PM — cc* 🟥 L, 🟪 R` with the
# post's other recipients and its header dropped; the dash is a long one, a hyphen in an earlier form, and absent in
# the oldest, `*reply* 🟦 A *9:41 PM*`.
REPLY = re.compile(r'\*reply\* \S+ ?([A-Z]) (?:[-—] )?\*(\d{1,2}:\d{2} [AP]M)(?:\*| [-—] cc\* (\S.*))')
# Her relay line for what one teammate on a call says to another, with its header dropped: `*relay* 🟥 L to 🟧 P —
# *9:47 AM*`. It's a group message, shown apart from a reply to the user.
RELAY = re.compile(r'\*relay\* \S+ ?([A-Z]) to .+? (?:[-—] )?\*(\d{1,2}:\d{2} [AP]M)\*')
# Her joined and left lines, which start, change and end a call: `*joined* 🟥 L 🟧 P — *12:24 PM*`. One the user
# asked for carries his words: `*left* 🟦 A (User: remove A) — *2:11 PM*`.
CALL_LINE = re.compile(r'\*(joined|left)\* (.+?) (?:[-—] )?\*(\d{1,2}:\d{2} [AP]M)\*')
ASKED = re.compile(r'\s*\(([^():]+):[^()]*\)\s*$')
# What she may post as her own text, outside status lines: the hourly and code messages passed through, word for word,
# and her own line, which answers the message before it.
PASSED = ('Here\'s where the team stands at', 'Watchdog:', 'session-heartbeat:', 'session-heartbeat-pager:',
          'work-monitor:', 'proxy-monitor:', 'pop:', 'teammate:')
# The code's routing line to proxy: who the user removed, the remote members' chats, and the pair that conducts.
ROUTING = session_runtime.ROUTING
OWN = re.compile(r'^(?:\u2601\ufe0f?\s*)?proxy:', re.IGNORECASE)
# Her status line for a status update on a call, with the time it reached her: `*status* 🟥 L — *2:43 PM*`.
STATUS = re.compile(r'\*status\* \S+ ?[A-Z] (?:[-—] )?\*(\d{1,2}:\d{2} [AP]M)\*')
# A status's own time, in its opening: "Here's where the team stands at 2:43 PM."
STANDS = re.compile(r"Here's where the team stands at (\d{1,2}:\d{2} [AP]M)")
LATE = timedelta(minutes=2)
# Where a post's text ends: the next status or reply line (one message can carry several), or the next turn.
BREAK = re.compile(r'(?m)^(?:\*\w+\* .*\*\d{1,2}:\d{2} [AP]M(?:\*| [-—] cc\* .+)|User:|Assistant:)$')
HEADED = re.compile(r'\S+\s*[A-Z]\s+to\s+.+?,\s*\d{1,2}:\d{2}\s*:')
# A call with no joined, left or group post for this long reads as over, so a missed left line can't hold it open.
LIVE = timedelta(hours=12)


def log_path():
    return Path(os.environ.get('TEAM_CALLS_LOG') or
                Path.home() / '.dev_temp' / 'dev_cli' / 'team-watchdog' / 'calls.jsonl')


def routing_on(file=None):
    """Whether the lead turned the routing line on (`ai call routing on`), once the relay's profile knows it."""
    try:
        return json.loads(Path(file or log_path().with_name('routing-on.json')).read_text(encoding='utf-8')) is True
    except (OSError, ValueError):
        return False


def roster_path():
    """Who's on the user's call (`read_roster`), beside the call log, where the relay guard reads it."""
    return log_path().with_name('calls.roster.json')


def fingerprint(text):
    """The guard's sha256: the text with line endings and outer whitespace aside."""
    return hashlib.sha256(text.replace('\r\n', '\n').strip().encode('utf-8')).hexdigest()


def words(text):
    """The guard's `wordsSha256`: the words alone, so a post proxy laid out with another blank line still matches."""
    return hashlib.sha256(' '.join(text.split()).encode('utf-8')).hexdigest()


def _clock(text, now):
    """`now`'s local day at the 12-hour time `text` names, or the day before when that's over a minute ahead."""
    local = now.astimezone()
    clock = datetime.strptime(text, '%I:%M %p')
    at = local.replace(hour=clock.hour, minute=clock.minute, second=0, microsecond=0)
    return at - timedelta(days=1) if at > local + timedelta(minutes=1) else at


def chat(github, proxy_session, now):
    """(posts, call lines) in proxy's last 100 messages, oldest first. Only her own turns count: a line quoted in a
    message to her, such as the user's, is not hers. A post is {speaker, at, sha256, words, headed}, headed (a group
    message) when it's a relay, opens with a call header, or its reply line names others as cc. A call line is
    {kind: joined or left, members: [initials], at, line, asked: who asked for it, from its own words, or None}.
    Her own text in a turn, outside status lines, comes third, as {text, after: the message it answers}, and the status
    updates she posted fourth, as {words, at: when it reached her, from her status line, or None outside a call}."""
    result = subprocess.run([github, 'session', 'log', '--json', '--last', '100', proxy_session], capture_output=True,
                            text=True, encoding='utf-8', errors='replace', timeout=60, check=False)
    if result.returncode:
        raise ValueError(f'github session log {proxy_session} failed: {(result.stderr or result.stdout).strip()}')
    transcript = json.loads(result.stdout).get('transcript', '')
    marks = list(BREAK.finditer(transcript))
    found, calls, loose, statuses, turn, asked = [], [], [], [], None, ''
    for mark, following in zip(marks, marks[1:] + [None]):
        after = transcript[mark.end():following.start() if following else len(transcript)].strip()
        if mark[0] in ('User:', 'Assistant:'):
            turn = mark[0]
            if turn == 'User:':
                asked = after
            elif after.startswith(session_runtime.HOURLY_OPENING):
                statuses.append({'words': words(after), 'text': after, 'at': None})
            elif after:
                loose.append({'text': after, 'after': asked})
            continue
        if turn != 'Assistant:':
            continue
        if status := STATUS.fullmatch(mark[0]):
            body = transcript[mark.end():following.start() if following else len(transcript)].strip()
            statuses.append({'words': words(body), 'text': body, 'at': _clock(status[1], now)})
            continue
        if call := CALL_LINE.fullmatch(mark[0]):
            by = ASKED.search(call[2])
            named = call[2][:by.start()] if by else call[2]
            calls.append({'kind': call[1], 'members': re.findall(r'(?<![A-Za-z])[A-Z](?![A-Za-z])', named),
                          'at': _clock(call[3], now), 'line': mark[0], 'asked': by[1].strip() if by else None})
            continue
        match = REPLY.fullmatch(mark[0]) or RELAY.fullmatch(mark[0])
        if not match:
            continue
        body = transcript[mark.end():following.start() if following else len(transcript)]
        relay = match.re is RELAY
        found.append({'speaker': match[1], 'at': _clock(match[2], now), 'sha256': fingerprint(body),
                      'words': words(body), 'headed': relay or bool(match[3] or HEADED.match(body.strip())),
                      'relay': relay})
    return found, calls, loose, statuses


def status_problems(statuses, sent, now):
    """A line for each status she posted that no status sent matches word for word (relabeled or cut), or that reached
    her chat over LATE after it was sent (James, December 30 11:32: never held). `sent` is the status sender's log,
    [{at, words}]; a post older than the log's first entry can't be judged."""
    logged = [(at, entry['words']) for entry in sent if isinstance(entry, dict)
              and (at := _time(entry.get('at'))) and isinstance(entry.get('words'), str)]
    if not logged:
        return []
    first, lines = min(at for at, _ in logged), []
    for status in statuses:
        stands = STANDS.match(status['text'])
        own = _clock(stands[1], now) if stands else None
        if own is None or own < first - timedelta(minutes=1):
            continue
        match = next((at for at, hashed in logged if hashed == status['words']), None)
        if match is None:
            lines.append(f"call: proxy posted a {own.astimezone():%H:%M} status that matches none sent, word for "
                         'word (relabeled or cut)')
        elif status['at'] and status['at'] - match > LATE:
            lines.append(f"call: the {match.astimezone():%H:%M} status reached the user's chat "
                         f"{_minutes(status['at'] - match)} min late, at {status['at'].astimezone():%H:%M}")
    return lines


def _minutes(span):
    return int(span.total_seconds() // 60)


def narrated(loose):
    """Her own text that isn't hers to post: anything but the hourly or a code message passed through, or her own
    line answering a message from the user (any but a teammate's headed one or the code's), such as her readings."""
    flagged = []
    for item in loose:
        text, after = item['text'], item['after']
        if text.startswith(PASSED):
            continue
        teammate_or_code = bool(HEADED.match(after)) or after.startswith((*PASSED, ROUTING))
        if OWN.match(text) and after and not teammate_or_code:
            continue
        flagged.append(text)
    return flagged


def read_roster(file=None):
    """The call roster: {members: {initial: since}, active: when the call last showed activity, sessions: {session:
    initial}, lead: the initial of the team's lead, on any live call, source: what set it last, setAt: when `ai call`
    last set or cleared it, applied: the call lines already folded in, removed: the initials the user took off the
    call, who stay off until he adds them back, remote: the initials of remote members, mirror: the pair whose
    messages to each other also go through the relay, while one conducts}. Missing or unreadable, it's empty: no
    call."""
    try:
        data = json.loads(Path(file or roster_path()).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        data = {}
    data = data if isinstance(data, dict) else {}
    return {'members': data.get('members') if isinstance(data.get('members'), dict) else {},
            'active': _text(data, 'active'), 'lead': _text(data, 'lead'), 'setAt': _text(data, 'setAt'),
            'sessions': data.get('sessions') if isinstance(data.get('sessions'), dict) else {},
            'source': str(data.get('source') or ''),
            'applied': [line for line in data.get('applied') or [] if isinstance(line, str)],
            **{key: [item for item in data.get(key) or [] if isinstance(item, str)]
               for key in ('removed', 'remote', 'mirror')}}


def _text(data, key):
    return data[key] if isinstance(data.get(key), str) and data[key] else None


def _time(text):
    try:
        return datetime.fromisoformat(text) if text else None
    except ValueError:
        return None


def on_call(roster, now):
    """The initials on the call, the lead's included whenever anyone is on it (the relay sends her the user's words),
    or none when it has shown no activity within LIVE."""
    active = _time(roster['active'])
    members = set(roster['members']) | ({roster['lead']} if roster['members'] and roster['lead'] else set())
    return members if active and now - active <= LIVE else set()


def _write_roster(file, roster):
    Path(file).parent.mkdir(parents=True, exist_ok=True)
    _write(Path(file), json.dumps(roster, indent=1, ensure_ascii=False))


def _fold(file, calls, shown, now, sessions=None, lead=None, routing=None):  # pylint: disable=too-many-arguments,too-many-locals
    """Fold proxy's call lines the roster hasn't seen into it, in order, and record the call's last activity: a call
    line, or a group post other than a relay, which the guard makes members send, so a missed left line can't keep a
    call live by itself. A roster that has gone stale starts empty, so later activity can't revive it, and a call line
    from before `ai call` last set or cleared it is skipped. A left line the user asked for (`asked`) marks its members
    removed, and one he asked for joining clears it. `sessions` ({session: initial}, from the live survey), `lead` (the
    lead's initial) and `routing` ({remote, mirror}) replace the saved ones when given. Returns a line for each joined
    line that brought back a member the user removed without his asking."""
    roster = read_roster(file)
    applied = set(roster['applied'])
    members = dict(roster['members']) if on_call(roster, now) else {}
    removed, problems = set(roster['removed']), []
    user_name = core_user.name().casefold()
    cut = _time(roster['setAt'])
    cut = cut.replace(second=0, microsecond=0) if cut else None
    counted = []
    for call in calls:
        if call['line'] in applied:
            continue
        applied.add(call['line'])
        if cut and call['at'] < cut:
            continue
        counted.append(call)
        by_user = (call.get('asked') or '').casefold() == user_name
        for initial in call['members']:
            if call['kind'] == 'joined':
                members.setdefault(initial, call['at'].isoformat())
                if by_user:
                    removed.discard(initial)
                elif initial in removed:
                    problems.append(f"call: proxy added {initial} at {call['at'].astimezone():%H:%M}, whom "
                                    f"{core_user.name()} removed, without his asking")
            else:
                members.pop(initial, None)
                if by_user:
                    removed.add(initial)
        roster['source'] = f"proxy's {call['kind']} line at {call['at']:%H:%M}"
    stamps = [call['at'] for call in counted] + [post['at'] for post in shown
                                                 if post['headed'] and not post.get('relay')]
    active = max([*filter(None, [_time(roster['active'])]), *stamps], default=None)
    _write_roster(file, {**roster, 'members': members, 'active': active.isoformat() if active else None,
                         'sessions': sessions if sessions is not None else roster['sessions'],
                         'lead': lead or roster['lead'], 'removed': sorted(removed),
                         **{key: list((routing or {}).get(key, roster[key])) for key in ('remote', 'mirror')},
                         'applied': sorted(applied & {call['line'] for call in calls})})
    return problems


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


def expected(entry, roster):
    """Whether a logged send to proxy belongs in the user's chat: one to him or the group, one a remote member sends or
    gets, or one between the pair that conducts (`mirror`). Two members at the same location otherwise talk directly,
    so the relay keeps their copy out of his chat. An entry from before the guard logged its addressees counts."""
    heads = entry.get('heads')
    if not isinstance(heads, list) or not heads or any(len(str(head)) != 1 for head in heads):
        return True
    pair = {entry.get('speaker'), *heads}
    mirror = set(roster['mirror'])
    return bool(pair & set(roster['remote'])) or (len(mirror) == 2 and pair <= mirror)


def mismatches(github, proxy_session, now, log=None, settings=app.settings, unlogged=frozenset(),  # pylint: disable=too-many-arguments,too-many-locals
               sessions=None, lead=None, routing=None):
    """One line per mismatch between the call log and proxy's chat, with no message text; prunes what it checked.
    A group post from an `unlogged` speaker (a remote member, whose sends log on her own machine) can't be
    checked here, so it is never flagged. It also folds proxy's joined and left lines into the call roster beside the
    log (`read_roster`), with `sessions` ({session: initial}) and the `lead`'s initial when given, for the relay
    guard."""
    log = Path(log or log_path())
    checking, pending = log.with_name(log.name + '.checking'), log.with_name(log.name + '.pending')
    seen_file, shown_file = log.with_name('calls.posts.json'), log.with_name('calls.shown.json')
    found, calls, loose, statuses = chat(github, proxy_session, now)
    shown = _known(shown_file, found, now)
    problems = _fold(log.with_name('calls.roster.json'), calls, shown, now, sessions, lead, routing)
    roster = read_roster(log.with_name('calls.roster.json'))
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
    lines += problems + _narrations(log.with_name('calls.narrated.json'), loose)
    lines += _once(log.with_name('calls.statuses.json'), status_problems(statuses, _sent_log(log), now))

    # Entries match any post, even one already counted, so a run that stopped early can check them again. Proxy posts
    # a group message without its header, which the guard fingerprints apart as `bodySha256`, and may lay it out with
    # other blank lines, which its words hashes (`wordsSha256`, `bodyWordsSha256`) leave aside. A post can't precede
    # its send, so a short body sent again ("Done.") never matches a post kept from earlier in the hour; NEAR allows
    # for proxy writing her reply time by hand, a few minutes early at times.
    unmatched = list(shown)
    missing = []
    for entry in (entry for entry in due if entry.get('to') == [proxy_session] and expected(entry, roster)):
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
    _keep(shown_file, shown)
    checking.unlink(missing_ok=True)
    return lines


def _keep(file, shown):
    _write(file, json.dumps([{**post, 'at': post['at'].isoformat(), 'read': post['read'].isoformat()}
                             for post in shown]))


def _sent_log(log):
    try:
        return json.loads(log.with_name('status-sent.json').read_text(encoding='utf-8')).get('sent') or []
    except (OSError, ValueError, TypeError, AttributeError):
        return []


def _once(file, lines):
    """`lines` not told in the last run that also had them, so each is told once while it lasts."""
    try:
        told = set(json.loads(file.read_text(encoding='utf-8')))
    except (OSError, ValueError, TypeError):
        told = set()
    _write(file, json.dumps(sorted(lines)))
    return [line for line in lines if line not in told]


def _narrations(file, loose):
    """A line for each of proxy's own posts that isn't hers to make (`narrated`), once each while it stays in her
    chat's window."""
    flagged = {hashlib.sha256(text.encode('utf-8')).hexdigest(): text for text in narrated(loose)}
    try:
        told = set(json.loads(file.read_text(encoding='utf-8')))
    except (OSError, ValueError, TypeError):
        told = set()
    _write(file, json.dumps(sorted(flagged)))
    return [f'call: proxy posted text of her own that answers no message, such as a note on one she kept out of '
            f'the chat: "{" ".join(text.split())[:80]}"' for key, text in flagged.items() if key not in told]


def fold_calls(github, proxy_session, now, routing=None):
    """Fold proxy's joined and left lines into the call roster (`read_roster`) without the call check, for the
    heartbeat's minutes between its full runs, with `routing` ({remote, mirror}) when given. It also keeps the posts it
    read for the next check, since a long message can push a post out of her chat's window within minutes (12-30
    15:49: two posts left it before the 5-minute check read them, and read as never reaching the user)."""
    found, calls, _, _ = chat(github, proxy_session, now)
    _fold(roster_path(), calls, [], now, routing=routing)
    shown_file = log_path().with_name('calls.shown.json')
    _keep(shown_file, _known(shown_file, found, now))


def proxy_chat(roster):
    """The cloud member's pinned chat in the `ai.team` roster, which posts to the user's chat, or None."""
    return next((spec['session'] for spec in (roster or {}).values()
                 if isinstance(spec, dict) and spec.get('location') == 'cloud' and spec.get('session')), None)


def unlogged_speakers(roster):
    """The initials of remote members (`teammate.remote`: a workspace location neither this computer's nor cloud), as
    the guard derives them from agent IDs; their sends log on their own machine, which this computer can't read."""
    return frozenset(member[:1].upper() for member, spec in (roster or {}).items()
                     if isinstance(spec, dict) and teammate.remote(spec))


def call_sessions(roster, rows):
    """{session: initial} of the members' live sessions (`rows`, member to her session row), as the guard derives an
    initial from an agent ID; the cloud member, who relays the call, is left out."""
    return {row['id']: member[:1].upper() for member, row in rows.items()
            if row and row.get('id') and ((roster or {}).get(member) or {}).get('location') != 'cloud'}


def call_lead(config):
    """The initial of the team's lead (`ai.teamTick.presence`), on any live call: the relay sends her the user's
    words. None without one."""
    lead = ((config.get('ai') or {}).get('teamTick') or {}).get('presence')
    return lead[:1].upper() if isinstance(lead, str) and lead else None


def call_main(config, arguments, now=None):  # pylint: disable=too-many-locals
    """`ai call status|set|clear`: who's on the user's call, which the heartbeat folds in each minute from proxy's
    joined and left lines, and a manual seed or correction; a call line from before the last set or clear is
    skipped. The relay guard reads it to decide which messages between members go through the relay, so the user sees
    them, and which go directly."""
    parser = argparse.ArgumentParser(prog='ai call', description="Who's on your call, from proxy's joined and left "
                                                                 'lines; set or clear it to seed or correct it.')
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('status', help="Print who's on the call, since when and from what, recording nothing")
    setter = actions.add_parser('set', help="Replace who's on the call now, to seed or correct it")
    setter.add_argument('members', nargs='+', help='their initials, with or without markers: L P M or 🟥 L 🟧 P')
    actions.add_parser('clear', help='Record that no call is live')
    routing = actions.add_parser('routing', help="Turn the heartbeat's routing line to the relay on or off")
    routing.add_argument('state', choices=('on', 'off'))
    for verb, text in (('remove', "Take members off the call at the user's word; they stay off until added back"),
                       ('add', "Put members back on the call at the user's word, clearing a removal")):
        actions.add_parser(verb, help=text).add_argument('members', nargs='+', help='their initials, as for set')
    args = parser.parse_args(list(arguments))
    now = now or datetime.now(timezone.utc)
    if args.action == 'routing':
        _write(log_path().with_name('routing-on.json'), json.dumps(args.state == 'on'))
        print(f"routing line {args.state}")
        return 0
    team = {member[:1].upper(): spec.get('color', '') for member, spec in ((config.get('ai') or {}).get('team') or {}
                                                                          ).items()
            if isinstance(spec, dict) and spec.get('location') != 'cloud'}
    file, roster = roster_path(), read_roster()
    roster['lead'] = call_lead(config) or roster['lead']
    clock = f'{now.astimezone():%H:%M}'
    named = []
    if args.action in ('set', 'remove', 'add'):
        named = [part.upper() for part in ' '.join(args.members).split() if re.fullmatch('[A-Za-z]', part)]
        unknown = sorted(set(named) - set(team))
        if not named or unknown:
            raise ValueError(f"ai call {args.action} needs members' initials; not on the team: "
                             f"{', '.join(unknown) or 'none given'}")
    if args.action == 'set':
        roster.update(members={part: now.isoformat() for part in named}, active=now.isoformat(),
                      setAt=now.isoformat(), source=f'ai call set at {clock}')
    elif args.action == 'remove':
        roster.update(members={initial: at for initial, at in roster['members'].items() if initial not in named},
                      removed=sorted(set(roster['removed']) | set(named)), source=f'ai call remove at {clock}')
    elif args.action == 'add':
        live = on_call(roster, now) and roster['members']
        roster.update(members={**(roster['members'] if live else {}), **{part: now.isoformat() for part in named}},
                      removed=sorted(set(roster['removed']) - set(named)), active=now.isoformat(),
                      source=f'ai call add at {clock}')
    elif args.action == 'clear':
        roster.update(members={}, active=None, setAt=now.isoformat(), source=f'ai call clear at {clock}')
    if args.action != 'status':
        _write_roster(file, roster)
    live = on_call(roster, now)
    if live:
        def entry(initial):
            at = roster['members'].get(initial)
            when = f'since {datetime.fromisoformat(at).astimezone():%H:%M}' if at else '(the lead)'
            return ' '.join(filter(None, [team.get(initial), initial, when]))
        print(f"on the call: {', '.join(entry(initial) for initial in sorted(live))} (from {roster['source']}; last "
              f"activity {datetime.fromisoformat(roster['active']).astimezone():%H:%M})")
        if roster['removed']:
            print(f"removed until added back: {', '.join(roster['removed'])}")
    else:
        last = f" (last: {roster['source']})" if roster['source'] else ''
        print(f'no call live{last}')
    return 0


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

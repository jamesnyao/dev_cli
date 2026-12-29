"""PR description rules a tool can apply exactly, and the record of what the team's tooling last wrote.

`problems` returns (refusals, warnings) for a description: refusals break a rule outright (an em or en dash, bold, an
emoji, a work-item link or ID, local validation, a version chain such as `!12 (1.2.0)`, a `Test run:` that is the
PR's own policy run, or more than one `Test run:`, `Motivating build:` or `Parent:` line); warnings are judgment calls
(length, a PR URL where `!id` belongs, prose naming more than one PR).
`remember` and `written` keep a fingerprint of each description the tooling wrote, and of one it is about to write,
so a later change made outside the tooling shows as a mismatch while its own write in flight doesn't.
"""

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

RECORD = Path.home() / '.dev_temp' / 'dev_cli' / 'pr-descriptions.json'
MAX_WORDS = 250
FENCED = re.compile(r'```.*?```', re.S)
INLINE = re.compile(r'`[^`\n]*`')
DASH = re.compile('[\u2013\u2014]')
BOLD = re.compile(r'\*\*')
EMOJI = re.compile('[\U0001F300-\U0001FAFF\u2600-\u27BF\u2B50]')
WORK_ITEM = re.compile(r'_workitems/edit/\d+|\bAB#\d+|(?<![\w&])#\d{6,}\b', re.I)
LOCAL = re.compile(r'\blocal validation\b|^\s*[-*]\s*tests?:|\b\d+\s+(?:tests?\s+)?passed\b'
                   r'|\b(?:pylint|lint)\b[^\n]{0,30}?\d+(?:\.\d+)?/10\b', re.I | re.M)
LINK_LINE = re.compile(r'^\s*(?:[-*]\s*)?([A-Za-z][A-Za-z ]{0,30}?):\s*(?:https?://\S+|!\d+)\s*(?:\(.*\))?\s*$')
TEST_RUN = re.compile(r'^\s*(?:[-*]\s*)?test run:\s*(\S+)', re.I | re.M)
BUILD_ID = re.compile(r'[?&]buildId=(\d+)')
PR_URL = re.compile(r'https://\S+/pullrequest/(\d+)')
VERSION_CHAIN = re.compile(r'!\d+\s*\(v?\d+\.\d+(?:\.\d+)?\)')
MENTION = re.compile(r'(?<![\w&])!(\d+)\b')
PLAN = re.compile(r"\bI(?:'|\u2019)ll\b|\bI will\b")
COUNTED = ('test run', 'motivating build', 'parent')
TITLE_WIDTH = 72
AREA_TAG = re.compile(r'^\s*\[[^\]]*\]\s*')
TITLE_JOIN = re.compile(r',| and ')


def words(text):
    """The description's words, outside fenced code and link lines such as `Motivating build: <url>`."""
    prose = FENCED.sub(' ', text or '')
    return sum(len(line.split()) for line in prose.splitlines() if not LINK_LINE.match(line))


def problems(text, own_run=None):
    """(refusals, warnings) for a description. `own_run(build_id)` says whether a build is one of the PR's own policy
    runs: True, False, or None when it can't tell; without it, `Test run:` links aren't checked."""
    prose = INLINE.sub(' ', FENCED.sub(' ', text or ''))
    refusals, warnings = [], []
    for pattern, what in ((DASH, 'an em or en dash'), (BOLD, 'bold'), (EMOJI, 'an emoji'),
                          (WORK_ITEM, 'a work-item link or ID; the native link is enough'),
                          (LOCAL, 'local validation (test counts, lint scores, a Tests: line)'),
                          (VERSION_CHAIN, 'a version chain; name only the immediate parent, on a Parent: line')):
        if match := pattern.search(prose):
            refusals.append(f'{what}: "{match[0].strip()}"')
    kinds = Counter(match[1].strip().lower() for line in prose.splitlines() if (match := LINK_LINE.match(line)))
    refusals += [f'{kinds[kind]} "{kind}" lines; keep one' for kind in COUNTED if kinds[kind] > 1]
    for url in TEST_RUN.findall(prose):
        build = BUILD_ID.search(url)
        if own_run and build:
            own = own_run(int(build[1]))
            if own is None:
                warnings.append(f'test run {build[1]}: could not tell whether it is one of the PR\'s own policy runs')
            elif own:
                refusals.append(f'test run {build[1]} is one of the PR\'s own policy runs; its policies already '
                                'show it')
    if (count := words(text)) > MAX_WORDS:
        warnings.append(f'{count} words; keep it under about {MAX_WORDS}')
    warnings += [f'a link to PR {pr_id}; write !{pr_id}' for pr_id in dict.fromkeys(PR_URL.findall(prose))]
    named = dict.fromkeys(pr_id for line in prose.splitlines() if not LINK_LINE.match(line)
                          for pr_id in MENTION.findall(line))
    plan = next((line.strip() for line in prose.splitlines() if not LINK_LINE.match(line) and PLAN.search(line)), None)
    if plan:
        warnings.append(f'a plan in the prose ("{plan[:60]}"); plans and enablement steps live in the WIP')
    if len(named) > 1:
        warnings.append(f"the prose names {len(named)} PRs ({', '.join(f'!{pr_id}' for pr_id in named)}); keep "
                        'stack order and other PRs out of it')
    return refusals, warnings


def title_warnings(title):
    """Warnings for a title that lists changes instead of naming the one that matters most, or runs long."""
    warnings = []
    if match := TITLE_JOIN.search(AREA_TAG.sub('', title or '')):
        warnings.append(f'the title joins changes ("{match[0].strip()}"); name the one change that matters most and '
                        'let the description carry the rest')
    if len((title or '').strip()) > TITLE_WIDTH:
        warnings.append(f'the title is {len(title.strip())} characters; keep it within {TITLE_WIDTH}')
    return warnings


# The GitOps PR Assistant appends its own summary to a published description: a `----` rule, an `#### AI description`
# heading and its block, with its user-agent marker as the last line. It isn't an edit by the user, so a fingerprint
# leaves it out; an edit above it, or anything after its marker, still changes the fingerprint.
ASSISTANT_BLOCK = re.compile(r'\n-{3,}[ \t]*\n#### AI description\b.*\n<!-- GitOpsUserAgent=[^>\n]*pullrequestcopilot'
                             r'[^>\n]*-->\Z', re.S)


def fingerprint(text):
    """sha256 of a description as ADO stores it, with line endings and trailing spaces normalized and without the
    GitOps PR Assistant's appended summary (`ASSISTANT_BLOCK`)."""
    lines = [line.rstrip() for line in (text or '').replace('\r\n', '\n').split('\n')]
    return hashlib.sha256(ASSISTANT_BLOCK.sub('', '\n'.join(lines).strip()).strip().encode('utf-8')).hexdigest()


def _key(org, pr_id):
    return f'{org.lower()}/{pr_id}'


def _read(path):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f'{path} is not a JSON object')
    return data


def remember(org, pr_id, text, path=None, now=None, pending=False, title=None):  # pylint: disable=too-many-arguments
    """Record the fingerprint of the description, and the title when given, that the tooling just wrote to PR
    `pr_id`; with `pending`, of ones it is about to write, which count as its own alongside the last write until
    that write is recorded."""
    path = Path(path or RECORD)
    data = _read(path)
    key = _key(org, pr_id)
    if pending:
        entry = data.get(key) if isinstance(data.get(key), dict) else {}
        data[key] = {**entry, 'pending': fingerprint(text),
                     **({'pendingTitle': fingerprint(title)} if title is not None else {})}
    else:
        data[key] = {'sha256': fingerprint(text),
                     **({'title': fingerprint(title)} if title is not None else {}),
                     'at': (now or datetime.now(timezone.utc)).isoformat(timespec='seconds')}
    _write(path, data)


def reviewed(org, pr_id, description=None, title=None, path=None, now=None):  # pylint: disable=too-many-arguments
    """Record a description and/or title edited outside the tooling, which a reviewer has reviewed, as the tooling's
    own from now on, so the team's check flags only later edits; whichever isn't given keeps its recorded
    fingerprint."""
    path = Path(path or RECORD)
    data = _read(path)
    key = _key(org, pr_id)
    entry = data.get(key) if isinstance(data.get(key), dict) else {}
    if description is not None:
        entry['sha256'] = fingerprint(description)
    if title is not None:
        entry['title'] = fingerprint(title)
    data[key] = {**entry, 'reviewedAt': (now or datetime.now(timezone.utc)).isoformat(timespec='seconds')}
    _write(path, data)


def _write(path, data):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=Path(path).parent, delete=False) as stream:
        json.dump(data, stream, indent=1, sort_keys=True)
    os.replace(stream.name, path)


def written(org, pr_id, path=None):
    """The fingerprints the tooling counts as its own for PR `pr_id`: its last recorded write and any write it is
    about to make; empty until one write has been recorded."""
    entry = _read(path or RECORD).get(_key(org, pr_id))
    if not isinstance(entry, dict) or not entry.get('sha256'):
        return set()
    return {entry['sha256'], *([entry['pending']] if entry.get('pending') else [])}


def titles(org, pr_id, path=None):
    """The title fingerprints the tooling counts as its own for PR `pr_id`, like `written`; empty until a write
    recorded the title."""
    entry = _read(path or RECORD).get(_key(org, pr_id))
    if not isinstance(entry, dict) or not entry.get('title'):
        return set()
    return {entry['title'], *([entry['pendingTitle']] if entry.get('pendingTitle') else [])}

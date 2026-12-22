"""`ai blocked`: the lead's ranked queue for the user, the `## Review order` section of the team state file.

Only the section's numbered `N. ` item lines and its `Done by <user>:` line are read and written (`user` names
the user); every other line stays as written. Items are numbered from 0 (FIRST) after each change, whichever item left;
`move` reorders item texts across the item lines, so the lines between them stay put. An item may start with the tag of
where the user acts on it, `[PC]`, `[browser]` or `[decide]`, which `todo` groups by. `todo` holds back an item asking
the user to publish a PR until the PR's live head is one a `Ready for <user>:` line in its WIP names, its merge status
is succeeded, and every blocking build and status check passed and is still accepted; anything it can't read is held
too. Every item ends with ` (blocks: <step>)`, the current step that can't move without the user, which `todo` shows
as the item's why. `check` reports every untagged item, every item that names no step it blocks, every active WIP
waiting on the user that the section never mentions (by PR ID or WIP ID), and every item naming a PR that is no longer
active.
"""

import argparse
from contextlib import redirect_stderr
from datetime import datetime
import io
import re
import sys

from dev_cli.ai import stats_downtime
from dev_cli.core import user as core_user
from dev_cli.dev import work as dev_work

HEADING = '## Review order'
ITEM = re.compile(r'^(\d+)\. (.*)$')
WITHDRAWN = 'Withdrawn:'
FIRST = 0  # the top item's number, kept whichever item leaves, so `add --at 0` always names the top
PR_ID = re.compile(r'(?<![\w.])1\d{7}(?![\w])')
# Where the user acts on an item: its tag, and its to-do heading.
PLACES = {'pc': ('PC', "Act at the PC, in the lead's chat"), 'browser': ('browser', 'Act in the browser'),
          'decide': ('decide', 'Decide')}
TAG = re.compile(r'^\[(PC|browser|decide)\] ')
URL = re.compile(r'\]\((\S+)\)$')
BLOCKS = re.compile(r' \(blocks: (.+)\)$')  # an item's last part: the step that can't move without the user
# An item asking the user to publish a PR: its gate, or, for items added before gates, its first word.
PUBLISH = re.compile(r'^Publish\b|\(gate: publish\)')
PUSH = '(gate: push-to-published)'
BATCH = 3  # PRs the user's to-do hands over at a time
READY_LINE = r'Ready for {user}:([^\n]*)'  # with `user.pattern`, re.IGNORECASE
ORG = re.compile(r'https://dev\.azure\.com/([^/]+)/')
# What makes a `<user>-decision` the user's call: their own request, quoted, or the rule that gives it to them.
AUTHORITY = re.compile(r'"[^"]{3,}"|\u201c[^\u201d]{3,}\u201d|\b(?:rule|AGENTS\.md|preferences|skill|PA-\d+)\b',
                       re.IGNORECASE)


def done_line():
    """The line done items move to: `Done by <user>:`."""
    return f'Done by {core_user.name()}:'


def decision_gate():
    """The gate for a decision only the user can make: `<user key>-decision`."""
    return f'{core_user.key()}-decision'


def gates():
    """Why an item needs the user: an item comes to them only through one of these gates."""
    return {'publish': 'publish (activate) a PR', 'complete': 'complete a PR',
            'push-to-published': 'a push to a published PR', 'prod-or-security': 'a Prod or security approval',
            'new-deliverable': 'a new Deliverable', 'pipeline-outside-grant': 'a pipeline run outside a standing grant',
            'importance': 'importance guidance on new work',
            decision_gate(): f'a decision only {core_user.name()} can make (--why and --authority)'}


def gated(text, gate, why=None, authority=None):
    """`text` with its gate recorded, as ` (gate: <gate>)`; raises ValueError naming every gate when it has none. A
    `decision_gate` also records its why and its authority, which the lead judges; this only checks one is named."""
    why, authority = ' '.join((why or '').split()), ' '.join((authority or '').split())
    user, decision = core_user.name(), decision_gate()
    if gate not in gates():
        listed = '\n'.join(f'  {name}: {meaning}' for name, meaning in gates().items())
        raise ValueError(f"an item needs {user} only through a gate; give --gate with one of:\n{listed}\n"
                         f'Anything else is decided by the team, not brought to {user}.')
    if gate == decision and not why:
        raise ValueError(f'--gate {decision} needs --why: the one line saying why only {user} can decide it')
    if gate == decision and not AUTHORITY.search(authority):
        raise ValueError(f'--gate {decision} needs --authority: {user}\'s own request, quoted ("..."), or the rule '
                         'that makes it their call (a named rule, AGENTS.md, the preferences, a skill, or a PA '
                         'decision)')
    return f"{text} (gate: {gate}{f': {why}' if why else ''}{f'; authority: {authority}' if authority else ''})"


def blocking(text, step):
    """`text` ending with ` (blocks: <step>)`, replacing any step it named; raises ValueError without a step, since an
    item comes to the user only while a current step can't move without them."""
    step = ' '.join((step or '').split())
    if not step:
        raise ValueError(f"name the current step that can't move without {core_user.name()}; an item that blocks "
                         'nothing waits until something does')
    return f'{split_blocks(text)[0]} (blocks: {step})'


def split_blocks(text):
    """(the item's text without its blocks part, the step it blocks or None)."""
    match = BLOCKS.search(text)
    return (text[:match.start()], match[1]) if match else (text, None)


def split_section(text):
    """(lines before the section's body, the section's lines, lines after) of the state file."""
    lines = text.split('\n')
    start = next((index for index, line in enumerate(lines) if line.rstrip('\r') == HEADING), None)
    if start is None:
        raise ValueError(f'the state file has no "{HEADING}" section')
    end = next((index for index in range(start + 1, len(lines)) if lines[index].startswith('## ')), len(lines))
    return lines[:start + 1], lines[start + 1:end], lines[end:]


def items(section):
    """(index in the section, number, text) for each numbered item."""
    return [(index, int(match[1]), match[2].rstrip('\r')) for index, line in enumerate(section)
            if (match := ITEM.match(line))]


def _renumber(section):
    found = items(section)
    first = FIRST
    for offset, (index, _, text) in enumerate(found):
        ending = '\r' if section[index].endswith('\r') else ''
        section[index] = f'{first + offset}. {text}{ending}'
    return section


def add(section, text, at=None):
    """Insert `text` as item `at` (default: last), before the item now holding that number."""
    found = items(section)
    ending = '\r' if any(line.endswith('\r') for line in section) else ''
    if not found:
        section[1:1] = [f'{FIRST}. {text}{ending}']
        return _renumber(section)
    numbers = [number for _, number, _ in found]
    if at is None or at > numbers[-1]:
        index = found[-1][0] + 1
    elif at < numbers[0]:
        raise ValueError(f'item {at} is before the first item, {numbers[0]}')
    else:
        index = found[numbers.index(at)][0]
    section.insert(index, f'{numbers[0]}. {text}{ending}')
    return _renumber(section)


def _item(section, number):
    found = {num: (index, text) for index, num, text in items(section)}
    if number not in found:
        raise ValueError(f'no item {number} in the Review order')
    return found[number]


def place(text):
    """Where an item says the user acts on it (`pc`, `browser` or `decide`), else None."""
    tag = TAG.match(text)
    return next(key for key, (name, _) in PLACES.items() if name == tag[1]) if tag else None


def where(section, number, spot):
    """Tag item `number` with `spot`, replacing any tag it had."""
    index, text = _item(section, number)
    ending = '\r' if section[index].endswith('\r') else ''
    section[index] = f'{number}. [{PLACES[spot][0]}] {TAG.sub("", text, count=1)}{ending}'
    return section


def set_blocks(section, number, step):
    """Record the step item `number` blocks, replacing any it named."""
    index, text = _item(section, number)
    ending = '\r' if section[index].endswith('\r') else ''
    section[index] = f'{number}. {blocking(text, step)}{ending}'
    return section


def move(section, number, to):
    """Move item `number` to rank `to`, shifting the items between; each item line keeps its place in the section."""
    found = items(section)
    numbers = [num for _, num, _ in found]
    _item(section, number)
    if to not in numbers:
        raise ValueError(f'no item {to} in the Review order')
    texts = [text for _, _, text in found]
    texts.insert(numbers.index(to), texts.pop(numbers.index(number)))
    for (index, _, _), text in zip(found, texts):
        ending = '\r' if section[index].endswith('\r') else ''
        section[index] = f'{numbers[0]}. {text}{ending}'
    return _renumber(section)


def _merge_problem(pr):
    """Why an active PR can't be merged as it stands (its `mergeStatus` isn't `succeeded`), else None."""
    merge = (pr or {}).get('mergeStatus')
    if (pr or {}).get('status') != 'active' or merge in (None, 'succeeded'):
        return None
    return 'has merge conflicts' if merge == 'conflicts' else f'has merge status {merge}'


def publishes(text):
    """Whether an item asks the user to publish a PR."""
    return bool(PUBLISH.search(TAG.sub('', text, count=1)))


def ready_heads(text):
    """The heads a WIP's `Ready for <user>:` lines name, oldest first; one line may name several PRs' heads."""
    return [head.lower() for line in core_user.pattern(READY_LINE, re.IGNORECASE).findall(text)
            for head in stats_downtime.HEAD.findall(line)]


def readiness(pr, evaluations, receipts):
    """Why an active PR isn't ready for the user to publish; empty when it is a draft whose live head starts with one
    of `receipts` (the heads its WIP's `Ready for <user>:` lines name), whose merge status is succeeded, and whose
    blocking builds and status checks all passed with ADO still accepting each pass."""
    reasons = [] if pr.get('isDraft') else ['is already published']
    head = ((pr.get('lastMergeSourceCommit') or {}).get('commitId') or '').lower()
    if not receipts:
        reasons.append(f'has no Ready for {core_user.name()} line in its WIP')
    elif not head or not any(head.startswith(sha) for sha in receipts):
        reasons.append(f"is at head {head[:10] or 'unknown'}, not {receipts[-1]} from its last Ready for "
                       f'{core_user.name()} line')
    merge = pr.get('mergeStatus')
    if merge != 'succeeded':
        reasons.append('has merge conflicts' if merge == 'conflicts' else f"has merge status {merge or 'unknown'}")
    policies = stats_downtime.policies
    running = policies(evaluations, stats_downtime.RUNNING, started=True)
    checks = {'running': running,
              'needing a run': [name for name in policies(evaluations, stats_downtime.RUNNING, started=False)
                                if name not in running],
              'whose pass expired': policies(evaluations, ('approved',), stale=True),
              'that failed': policies(evaluations, stats_downtime.FAILED)}
    reasons += [f"has checks {state}: {', '.join(names)}" for state, names in checks.items() if names]
    return reasons


def publish_hold(work_path, dev):
    """hold(pr_id): why a PR an item asks the user to publish isn't ready (`readiness`), or None when it is. A PR it
    can't judge is held: one no active WIP beside `work_path` links, or one it can't read."""
    linked = {}
    for _, header, text in stats_downtime.active_wips(work_path) if work_path else ():
        try:
            links = dev_work.linked_prs(text) if header else []
        except ValueError:
            links = []
        for link in links:
            linked.setdefault(link[3], []).append((link, text))

    def hold(pr_id):
        if not work_path:
            return 'is unknown: no work list is configured to find its WIP'
        if pr_id not in linked:
            return 'is unknown: no active WIP links it'
        try:
            read = stats_downtime.read_pr(dev, *linked[pr_id][0][0])
        except (OSError, ValueError, KeyError, TypeError) as error:
            return f'is unknown: {error}'
        if read is None:
            return 'is no longer active'
        pr, _, _, evaluations = read
        receipts = [head for _, text in linked[pr_id] for head in ready_heads(text)]
        return '; '.join(readiness(pr, evaluations, receipts)) or None
    return hold


def presence_reader(dev, read_pr):
    """missing(pr_id): why a PR still needs the user's Proof of Presence for its head (`dev._pr_presence`: its status,
    a pass for an older push, or that the PR or its policies couldn't be read), or None when it passed or the PR has
    none, as a draft doesn't yet."""
    def missing(pr_id):
        pr = read_pr(pr_id) or {}
        org = ORG.match(pr.get('url') or '')
        project_id = ((pr.get('repository') or {}).get('project') or {}).get('id')
        if not org or not project_id:
            return "couldn't read the PR"
        head = (pr.get('lastMergeSourceCommit') or {}).get('commitId')
        return dev.pr_presence(org[1], project_id, pr_id, head)
    return missing


def markers(roster):
    """Each teammate's first name to her roster `color`, her identity marker; empty without a roster."""
    return {str(spec.get('name') or member.capitalize()): spec['color']
            for member, spec in (roster or {}).items() if isinstance(spec, dict) and spec.get('color')}


def owner_marker(text, marks):
    """The marker of the one teammate the text names by first name, and a space; '' when it names none or several,
    since an item with no single owner carries no marker."""
    named = {name for name in marks or {} if re.search(rf'\b{re.escape(name)}\b', text)}
    return f'{marks[named.pop()]} ' if len(named) == 1 else ''


def _conflicted(pr):
    """Whether an active PR has merge conflicts with its target."""
    return (pr or {}).get('status') == 'active' and pr.get('mergeStatus') == 'conflicts'


def _link_ids(text, links):
    """`text` with each PR ID that `links` resolves (to a `dev pr link` line) written as a link."""
    return PR_ID.sub(lambda match: f'[{match[0]}]({URL.search(links[match[0]])[1]})' if links.get(match[0])
                     else match[0], text)


def todo(section, link, top=3, read_pr=None, hold=None, presence=None, marks=None):  # pylint: disable=too-many-arguments
    """The user's to-do: the top `top` items by rank under one numbered heading per place, in the order of each place's
    first item, naming at most `BATCH` PRs between them, since the user takes PRs a batch at a time; the next item
    waits for the next batch. Each item's PRs come first, one `link(pr_id)` line each, then the item's text with its PR
    IDs linked, then a `Blocks:` line naming the step it blocks (its why), then a `Proof of presence needed` line for
    each of its PRs `presence(pr_id)` says still needs it, since
    only the user can attest it; the last line counts the items not shown. An item naming a PR `read_pr` says has merge
    conflicts is skipped, and the next item takes its place, since a conflicted PR isn't ready and its author resolves
    the conflicts (`dev pr push --conflict-fix`) without the user. So is an item naming more PRs than a batch holds.
    With `hold`, so is an item asking the user to publish, unless `hold(pr_id)` is None for every PR it names. Returns
    (lines, problems): a skipped item with why, an untagged item among the top, a PR `link` couldn't resolve, or one
    `read_pr` says can't be merged as it stands for another reason (except for a push), is a problem. With `marks`,
    each item starts with its owner's marker (`owner_marker`)."""
    found = items(section)
    shown, problems, groups, batch = [], [], {}, set()
    for _, number, text in found:
        if len(shown) == top:
            break
        text, step = split_blocks(text)
        named = list(dict.fromkeys(PR_ID.findall(text)))
        reasons = [f'PR {pr_id} has merge conflicts' for pr_id in named
                   if read_pr and _conflicted(read_pr(int(pr_id)))]
        if not reasons and len(named) > BATCH:
            reasons = [f'it names {len(named)} PRs, more than the {BATCH} {core_user.name()} takes at a time; split it']
        if not reasons and hold and publishes(text):
            reasons = [f'PR {pr_id} {why}' for pr_id in named if (why := hold(int(pr_id)))] or (
                [] if named else ['it names no PR to check'])
        if reasons:
            problems.append(f"item {number} held: {'; '.join(reasons)}")
            continue
        if len(batch | set(named)) > BATCH:
            break
        batch.update(named)
        shown.append((number, text, step))
    for number, text, step in shown:
        spot = place(text)
        if spot is None:
            problems.append(f'item {number} has no place; run ai blocked where {number} pc|browser|decide')
        groups.setdefault(spot, []).append((number, TAG.sub('', text, count=1), step))
    lines, noted = [], set()
    for heading, (spot, rows) in enumerate(groups.items(), 1):
        lines.append(f"{heading}. {PLACES[spot][1] if spot else 'Unplaced'}")
        for number, text, step in rows:
            links = {}
            for pr_id in dict.fromkeys(PR_ID.findall(text)):
                links[pr_id] = link(int(pr_id))
                if links[pr_id] is None:
                    problems.append(f'item {number}: PR {pr_id} could not be resolved')
                else:
                    lines.append(f'   - {links[pr_id]}')
                if read_pr and PUSH not in text and (problem := _merge_problem(read_pr(int(pr_id)))):
                    problems.append(f'item {number}: PR {pr_id} {problem}')
            lines.append(f'   - {owner_marker(text, marks)}Item {number}: {_link_ids(text, links)}')
            if step:
                # A PR the step names is linked too, but isn't one the item asks about: no link line, batch or hold.
                stepped = {pr_id: links[pr_id] if pr_id in links else link(int(pr_id))
                           for pr_id in dict.fromkeys(PR_ID.findall(step))}
                problems += [f'item {number}: PR {pr_id} could not be resolved'
                             for pr_id, found_link in stepped.items() if found_link is None]
                lines.append(f'   - Blocks: {_link_ids(step, stepped)}')
            for pr_id, found_link in links.items():
                if presence and pr_id not in noted and (missing := presence(int(pr_id))):
                    noted.add(pr_id)
                    named = f'[{pr_id}]({URL.search(found_link)[1]})' if found_link else pr_id
                    lines.append(f'   - Proof of presence needed on {named} ({missing})')
    rest = len(found) - len(shown)
    lines.append(f"{rest} more item{'s' if rest != 1 else ''} in the order.")
    return lines, problems


def _record(section, number, label, entry):
    """Move item `number` to the `label` line as `entry(text)`, adding that line after the items if missing."""
    index, text = _item(section, number)
    del section[index]
    entry = entry(TAG.sub('', text, count=1))
    line = next((i for i, value in enumerate(section) if value.startswith(label)), None)
    if line is None:
        last = max((i for i, _, _ in items(section)), default=0)
        ending = '\r' if section[last].endswith('\r') else ''
        section[last + 1:last + 1] = [ending, f'{label} {entry}{ending}']
    else:
        ending = '\r' if section[line].endswith('\r') else ''
        section[line] = f"{section[line].rstrip(chr(13))}; {entry}{ending}"
    return _renumber(section)


def done(section, number, now):
    """Move item `number` to the `Done by <user>:` line with the time."""
    return _record(section, number, done_line(), lambda text: f'{now:%H:%M} {text}')


def drop(section, number, reason, now):
    """Withdraw item `number`, which the user didn't do: move it to the `Withdrawn:` line with the time and `reason`."""
    reason = ' '.join(reason.split())
    if not reason:
        raise ValueError('drop needs a --reason')
    return _record(section, number, WITHDRAWN, lambda text: f'{now:%H:%M} {text} (reason: {reason})')


def _with_user(header):
    return header.get('State') == 'waiting' and header.get('Waiting on', '').startswith(core_user.name())


def _standing(header):
    if 'Waiting on' in header:
        return f"waiting on {header['Waiting on']}"
    return {'review': 'in review'}.get(header['State'], header['State'])


def _waits_on_user(entry, pr_id, headers, parents):
    """Whether the WIP `entry`, or a WIP it nests under (`parents`), waits on the user for PR `pr_id`: its Waiting on
    names them, or its `<user> waits` line names the PR. A parent's line covers its milestones' PRs."""
    seen = set()
    while entry in headers and entry not in seen:
        seen.add(entry)
        if _with_user(headers[entry]) or pr_id in dev_work.user_waits(headers[entry]):
            return True
        entry = parents.get(entry)
    return False


def check(section, work_path, read_pr):
    """Lines for each untagged item, each item that names no step it blocks, each active WIP waiting on the user that
    the section never mentions, each item naming a PR whose active WIP (or a WIP it nests under) doesn't wait on the
    user, and each item naming a PR that `read_pr(pr_id)` says can't be merged as it stands, is completed or abandoned
    (or couldn't read)."""
    text = '\n'.join(line for line in section if not line.startswith(WITHDRAWN))
    mentioned = set(PR_ID.findall(text))
    found = [f'order: item {number} has no place; run ai blocked where {number} pc|browser|decide'
             for _, number, item in items(section) if place(item) is None]
    found += [f"order: item {number} names no step it blocks; run ai blocked blocks {number} \"<the step that can't "
              f'move without {core_user.name()}>\" or drop it'
              for _, number, item in items(section) if split_blocks(item)[1] is None]
    owners, headers = {}, {}
    parents = stats_downtime.nesting(work_path) if work_path else {}
    for entry, header, body in stats_downtime.active_wips(work_path) if work_path else ():
        if not header:
            continue
        headers[entry] = header
        try:
            prs = [str(link[3]) for link in dev_work.linked_prs(body)]
        except ValueError:
            prs = []
        for pr_id in prs:
            owners.setdefault(pr_id, []).append((entry, header))
        if _with_user(header) and entry not in text and not mentioned.intersection(prs):
            found.append(f"order: {entry} waits on {header['Waiting on']} but the Review order doesn't name it"
                         + (f" or its PRs ({', '.join(prs)})" if prs else ''))
        unnamed = [pr_id for pr_id in dev_work.user_waits(header) if pr_id not in mentioned]
        if unnamed:
            found.append(f"order: {entry} says {dev_work.waits_field()} on {', '.join(unnamed)} but the Review order "
                         "doesn't name it")
    statuses = {}
    for _, number, item in items(section):
        for pr_id in dict.fromkeys(PR_ID.findall(split_blocks(item)[0])):
            # A nested WIP inherits its parent's State but not its Waiting on, so it can't say who it waits on.
            owning = [(entry, header) for entry, header in owners.get(pr_id, [])
                      if header['State'] != 'waiting' or 'Waiting on' in header]
            if owning and not any(_waits_on_user(entry, pr_id, headers, parents) for entry, _ in owning):
                entry, header = owning[0]
                found.append(f'order: item {number} names PR {pr_id}, but {entry} is {_standing(header)}, not '
                             f'waiting on {core_user.name()}; set its Waiting on: {core_user.name()} (or, while '
                             f'other work goes on, {dev_work.waits_field()}: <PR> since <time>) or drop the item')
            if pr_id not in statuses:
                statuses[pr_id] = read_pr(int(pr_id))
            pr = statuses[pr_id]
            if not pr:
                found.append(f'order: unknown: item {number} names PR {pr_id}, which could not be read')
            elif pr.get('status') in ('completed', 'abandoned'):
                found.append(f"order: item {number} names PR {pr_id}, which is {pr['status']}; move it to Done or "
                             'drop it')
            elif problem := _merge_problem(pr):
                found.append(f'order: item {number}: PR {pr_id} {problem}')
    return found


def pr_reader(dev):
    """read(pr_id): the PR as `dev` resolves it, or None when it can't be read; each PR is read once."""
    reads = {}

    def read(pr_id):
        if pr_id not in reads:
            lookup = argparse.Namespace(id=pr_id, resolved_pr=None)
            try:
                with redirect_stderr(io.StringIO()):
                    dev.resolve_pr_context(lookup)
            except (OSError, ValueError, KeyError, TypeError):
                lookup.resolved_pr = None
            reads[pr_id] = lookup.resolved_pr
        return reads[pr_id]
    return read


def _work_path(work_lists, expand):
    """The configured `work` list's path, whose folder holds the WIPs, or None."""
    lists = dev_work.configured(work_lists, expand) if work_lists else {}
    work = [path for path, kind in lists.items() if kind == 'work']
    return work[0] if work else None


def lines_for_tick(state, lists, dev):
    """`check`'s lines for the work monitor's hourly pass; one unknown line when the state file can't be read."""
    try:
        with open(state, encoding='utf-8-sig') as stream:
            _, section, _ = split_section(stream.read())
    except (OSError, ValueError) as error:
        return [f'order: unknown: {error}']
    work = [path for path, kind in lists.items() if kind == 'work']
    return check(section, work[0] if work else None, pr_reader(dev))


def main(options, work_lists, expand, arguments, dev, roster=None):  # pylint: disable=too-many-arguments
    """Run `ai blocked list|add|where|blocks|move|done|drop|todo|check` on the `ai.teamTick` state file. Items print
    after their owner's marker from the `ai.team` roster."""
    parser = argparse.ArgumentParser(prog='ai blocked', description="The user's ranked Review order in the state file.")
    actions = parser.add_subparsers(dest='action')
    actions.add_parser('list', help='Print the numbered items')
    adding = actions.add_parser('add', help='Insert an item and renumber')
    adding.add_argument('text')
    adding.add_argument('--at', type=int, help='Its number (default: last)')
    adding.add_argument('--where', choices=PLACES, help='Where the user acts on it')
    user, decision = core_user.name(), decision_gate()
    adding.add_argument('--gate', metavar='GATE', help=f"Why it needs {user}: {', '.join(gates())}")
    adding.add_argument('--why', help=f'For --gate {decision}: why only {user} can decide it')
    adding.add_argument('--authority', help=f"For --gate {decision}: {user}'s request, quoted, or the rule that "
                                            'makes it their call')
    adding.add_argument('--blocks', metavar='STEP', help=f"Required: the current step that can't move without {user}")
    placing = actions.add_parser('where', help='Tag an item with where the user acts on it')
    placing.add_argument('number', type=int)
    placing.add_argument('spot', choices=PLACES, metavar='pc|browser|decide')
    stepping = actions.add_parser('blocks', help=f"Record the step an item blocks: what can't move without {user}")
    stepping.add_argument('number', type=int)
    stepping.add_argument('step')
    moving = actions.add_parser('move', help='Move an item to another rank and renumber')
    moving.add_argument('number', type=int)
    moving.add_argument('--to', type=int, required=True, help='Its new number')
    listing = actions.add_parser('todo', help="Print the user's to-do: the top items grouped by where they act, "
                                              'holding back a publish item until its PR is ready')
    listing.add_argument('--top', type=int, default=3, help='How many items (default 3)')
    finishing = actions.add_parser('done', help=f'Move an item to the "{done_line()}" line with the time')
    finishing.add_argument('number', type=int)
    dropping = actions.add_parser('drop', help='Withdraw an item the user didn\'t do, to the "Withdrawn:" line with '
                                               'the time and reason')
    dropping.add_argument('number', type=int)
    dropping.add_argument('--reason', required=True)
    actions.add_parser('check', help='Flag WIPs waiting on the user that the order misses, items with no place or '
                                     'no step they block, and items whose PR closed')
    args = parser.parse_args(list(arguments))
    if not isinstance(options, dict) or not isinstance(options.get('state'), str):
        raise ValueError('ai blocked needs ai.teamTick.state, the team state file.')
    path = expand(options['state'])
    with open(path, encoding='utf-8-sig', newline='') as stream:
        text = stream.read()
    head, section, tail = split_section(text)
    action, marks = args.action or 'list', markers(roster)
    if action == 'list':
        for _, number, item in items(section):
            print(f'{number}. {owner_marker(split_blocks(item)[0], marks)}{item}')
        return 0
    if action == 'todo':
        hold = publish_hold(_work_path(work_lists, expand), dev)
        read_pr = pr_reader(dev)
        lines, problems = todo(section, dev.pr_link, args.top, read_pr, hold, presence_reader(dev, read_pr), marks)
        for line in lines:
            print(line)
        for problem in problems:
            print(f'ai blocked todo: {problem}', file=sys.stderr)
        return 1 if problems else 0
    if action == 'check':
        found = check(section, _work_path(work_lists, expand), pr_reader(dev))
        for line in found:
            print(line)
        print(f"{len(found)} finding{'s' if len(found) != 1 else ''}")
        return 1 if found else 0
    if action == 'add':
        try:
            text = blocking(gated(args.text, args.gate, args.why, args.authority), args.blocks)
        except ValueError as error:
            print(f'ai blocked add: {error}', file=sys.stderr)
            return 2
        section = add(section, f'[{PLACES[args.where][0]}] {text}' if args.where else text, args.at)
    elif action == 'where':
        section = where(section, args.number, args.spot)
    elif action == 'blocks':
        try:
            section = set_blocks(section, args.number, args.step)
        except ValueError as error:
            print(f'ai blocked blocks: {error}', file=sys.stderr)
            return 2
    elif action == 'move':
        section = move(section, args.number, args.to)
    elif action == 'drop':
        section = drop(section, args.number, args.reason, datetime.now())
    else:
        section = done(section, args.number, datetime.now())
    with open(path, 'w', encoding='utf-8', newline='') as stream:
        stream.write('\n'.join([*head, *section, *tail]))
    for _, number, item in items(section):
        print(f'{number}. {owner_marker(split_blocks(item)[0], marks)}{item[:100]}')
    return 0

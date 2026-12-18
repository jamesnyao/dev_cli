"""`ai team order`: the lead's ranked queue for James, the `## Review order` section of the team state file.

Only the section's numbered `N. ` item lines and its `Done by James:` line are read and written; every other line
stays as written. Items are numbered from 0 (FIRST) after each change, whichever item left; `move` reorders item
texts across the item lines, so the lines between them stay put. An item may start with the tag of where James acts
on it, `[PC]`, `[browser]` or `[decide]`, which `todo` groups by. `check` reports every untagged item, every active
WIP waiting on James that the section never mentions (by PR ID or WIP ID), and every item naming a PR that is no
longer active.
"""

import argparse
from contextlib import redirect_stderr
from datetime import datetime
import io
import re
import sys

import team_downtime
import work_check

HEADING = '## Review order'
ITEM = re.compile(r'^(\d+)\. (.*)$')
DONE = 'Done by James:'
WITHDRAWN = 'Withdrawn:'
FIRST = 0  # the top item's number, kept whichever item leaves, so `add --at 0` always names the top
PR_ID = re.compile(r'(?<![\w.])1\d{7}(?![\w])')
# Where James acts on an item: its tag, and its to-do heading.
PLACES = {'pc': ('PC', "Act at the PC, in the lead's chat"), 'browser': ('browser', 'Act in the browser'),
          'decide': ('decide', 'Decide')}
TAG = re.compile(r'^\[(PC|browser|decide)\] ')
URL = re.compile(r'\]\((\S+)\)$')
# Why an item needs James: an item comes to him only through one of these gates.
GATES = {'publish': 'publish (activate) a PR', 'complete': 'complete a PR',
         'push-to-published': 'a push to a published PR', 'prod-or-security': 'a Prod or security approval',
         'new-deliverable': 'a new Deliverable', 'pipeline-outside-grant': 'a pipeline run outside a standing grant',
         'importance': 'importance guidance on new work',
         'james-decision': 'a decision only James can make (--why and --authority)'}
# What makes a james-decision his call: his own request, quoted, or the rule that gives it to him.
AUTHORITY = re.compile(r'"[^"]{3,}"|\u201c[^\u201d]{3,}\u201d|\b(?:rule|AGENTS\.md|preferences|skill|PA-\d+)\b',
                       re.IGNORECASE)


def gated(text, gate, why=None, authority=None):
    """`text` with its gate recorded, as ` (gate: <gate>)`; raises ValueError naming every gate when it has none. A
    james-decision also records its why and its authority, which the lead judges; this only checks one is named."""
    why, authority = ' '.join((why or '').split()), ' '.join((authority or '').split())
    if gate not in GATES:
        listed = '\n'.join(f'  {name}: {meaning}' for name, meaning in GATES.items())
        raise ValueError(f"an item needs James only through a gate; give --gate with one of:\n{listed}\n"
                         'Anything else is decided by the team, not brought to James.')
    if gate == 'james-decision' and not why:
        raise ValueError('--gate james-decision needs --why: the one line saying why only James can decide it')
    if gate == 'james-decision' and not AUTHORITY.search(authority):
        raise ValueError('--gate james-decision needs --authority: James\'s own request, quoted ("..."), or the rule '
                         'that makes it his call (a named rule, AGENTS.md, the preferences, a skill, or a PA decision)')
    return f"{text} (gate: {gate}{f': {why}' if why else ''}{f'; authority: {authority}' if authority else ''})"


def _split(text):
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
    """Where an item says James acts on it (`pc`, `browser` or `decide`), else None."""
    tag = TAG.match(text)
    return next(key for key, (name, _) in PLACES.items() if name == tag[1]) if tag else None


def where(section, number, spot):
    """Tag item `number` with `spot`, replacing any tag it had."""
    index, text = _item(section, number)
    ending = '\r' if section[index].endswith('\r') else ''
    section[index] = f'{number}. [{PLACES[spot][0]}] {TAG.sub("", text, count=1)}{ending}'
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


def todo(section, link, top=3, read_pr=None):
    """James's to-do: the top `top` items by rank under one numbered heading per place, in the order of each place's
    first item. Each item's PRs come first, one `link(pr_id)` line each, then the item's text with its PR IDs linked;
    the last line counts the items not shown. Returns (lines, problems): an untagged item among the top, a PR `link`
    couldn't resolve, or one `read_pr` says can't be merged as it stands, is a problem."""
    found = items(section)
    shown, problems, groups = found[:top], [], {}
    for _, number, text in shown:
        spot = place(text)
        if spot is None:
            problems.append(f'item {number} has no place; run ai team order where {number} pc|browser|decide')
        groups.setdefault(spot, []).append((number, TAG.sub('', text, count=1)))
    lines = []
    for heading, (spot, rows) in enumerate(groups.items(), 1):
        lines.append(f"{heading}. {PLACES[spot][1] if spot else 'Unplaced'}")
        for number, text in rows:
            links = {}
            for pr_id in dict.fromkeys(PR_ID.findall(text)):
                links[pr_id] = link(int(pr_id))
                if links[pr_id] is None:
                    problems.append(f'item {number}: PR {pr_id} could not be resolved')
                else:
                    lines.append(f'   - {links[pr_id]}')
                if read_pr and (problem := _merge_problem(read_pr(int(pr_id)))):
                    problems.append(f'item {number}: PR {pr_id} {problem}')
            why = PR_ID.sub(lambda match, links=links: f'[{match[0]}]({URL.search(links[match[0]])[1]})'
                            if links.get(match[0]) else match[0], text)
            lines.append(f'   - Item {number}: {why}')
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
    """Move item `number` to the `Done by James:` line with the time."""
    return _record(section, number, DONE, lambda text: f'{now:%H:%M} {text}')


def drop(section, number, reason, now):
    """Withdraw item `number`, which James didn't do: move it to the `Withdrawn:` line with the time and `reason`."""
    reason = ' '.join(reason.split())
    if not reason:
        raise ValueError('drop needs a --reason')
    return _record(section, number, WITHDRAWN, lambda text: f'{now:%H:%M} {text} (reason: {reason})')


def _with_james(header):
    return header.get('State') == 'waiting' and header.get('Waiting on', '').startswith('James')


def _standing(header):
    if 'Waiting on' in header:
        return f"waiting on {header['Waiting on']}"
    return {'review': 'in review'}.get(header['State'], header['State'])


def check(section, work_path, read_pr):
    """Lines for each active WIP waiting on James that the section never mentions, each item naming a PR whose
    active WIP doesn't wait on James, and each item naming a PR that `read_pr(pr_id)` says can't be merged as it stands,
    is completed or
    abandoned (or couldn't read)."""
    text = '\n'.join(line for line in section if not line.startswith(WITHDRAWN))
    mentioned = set(PR_ID.findall(text))
    found = [f'order: item {number} has no place; run ai team order where {number} pc|browser|decide'
             for _, number, item in items(section) if place(item) is None]
    owners = {}
    for entry, header, body in team_downtime.active_wips(work_path) if work_path else ():
        if not header:
            continue
        try:
            prs = [str(link[3]) for link in work_check._linked_prs(body)]  # pylint: disable=protected-access
        except ValueError:
            prs = []
        for pr_id in prs:
            owners.setdefault(pr_id, []).append((entry, header))
        if _with_james(header) and entry not in text and not mentioned.intersection(prs):
            found.append(f"order: {entry} waits on {header['Waiting on']} but the Review order doesn't name it"
                         + (f" or its PRs ({', '.join(prs)})" if prs else ''))
        unnamed = [pr_id for pr_id in work_check.james_waits(header) if pr_id not in mentioned]
        if unnamed:
            found.append(f"order: {entry} says James waits on {', '.join(unnamed)} but the Review order doesn't "
                         'name it')
    statuses = {}
    for _, number, item in items(section):
        for pr_id in dict.fromkeys(PR_ID.findall(item)):
            # A nested WIP inherits its parent's State but not its Waiting on, so it can't say who it waits on.
            owning = [(entry, header) for entry, header in owners.get(pr_id, [])
                      if header['State'] != 'waiting' or 'Waiting on' in header]
            if owning and not any(_with_james(header) or pr_id in work_check.james_waits(header)
                                  for _, header in owning):
                entry, header = owning[0]
                found.append(f'order: item {number} names PR {pr_id}, but {entry} is {_standing(header)}, not '
                             'waiting on James; set its Waiting on: James (or, while other work goes on, James '
                             'waits: <PR> since <time>) or drop the item')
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


def _pr_reader(dev):
    """read(pr_id): the PR as `dev` resolves it, or None when it can't be read; each PR is read once."""
    reads = {}

    def read(pr_id):
        if pr_id not in reads:
            lookup = argparse.Namespace(id=pr_id, resolved_pr=None)
            try:
                with redirect_stderr(io.StringIO()):
                    dev._resolve_pr_context(lookup)  # pylint: disable=protected-access
            except (OSError, ValueError, KeyError, TypeError):
                lookup.resolved_pr = None
            reads[pr_id] = lookup.resolved_pr
        return reads[pr_id]
    return read


def lines_for_tick(state, lists, dev):
    """`check`'s lines for the tick's hourly pass; one unknown line when the state file can't be read."""
    try:
        with open(state, encoding='utf-8-sig') as stream:
            _, section, _ = _split(stream.read())
    except (OSError, ValueError) as error:
        return [f'order: unknown: {error}']
    work = [path for path, kind in lists.items() if kind == 'work']
    return check(section, work[0] if work else None, _pr_reader(dev))


def main(options, work_lists, expand, arguments, dev):
    """Run `ai team order list|add|where|move|done|drop|todo|check` on the `ai.teamTick` state file."""
    parser = argparse.ArgumentParser(prog='ai team order', description="James's ranked Review order in the state file.")
    actions = parser.add_subparsers(dest='action')
    actions.add_parser('list', help='Print the numbered items')
    adding = actions.add_parser('add', help='Insert an item and renumber')
    adding.add_argument('text')
    adding.add_argument('--at', type=int, help='Its number (default: last)')
    adding.add_argument('--where', choices=PLACES, help='Where James acts on it')
    adding.add_argument('--gate', metavar='GATE', help=f"Why it needs James: {', '.join(GATES)}")
    adding.add_argument('--why', help='For --gate james-decision: why only James can decide it')
    adding.add_argument('--authority', help="For --gate james-decision: James's request, quoted, or the rule that "
                                            'makes it his call')
    placing = actions.add_parser('where', help='Tag an item with where James acts on it')
    placing.add_argument('number', type=int)
    placing.add_argument('spot', choices=PLACES, metavar='pc|browser|decide')
    moving = actions.add_parser('move', help='Move an item to another rank and renumber')
    moving.add_argument('number', type=int)
    moving.add_argument('--to', type=int, required=True, help='Its new number')
    listing = actions.add_parser('todo', help="Print James's to-do: the top items grouped by where he acts")
    listing.add_argument('--top', type=int, default=3, help='How many items (default 3)')
    finishing = actions.add_parser('done', help='Move an item to the "Done by James:" line with the time')
    finishing.add_argument('number', type=int)
    dropping = actions.add_parser('drop', help='Withdraw an item James didn\'t do, to the "Withdrawn:" line with the '
                                               'time and reason')
    dropping.add_argument('number', type=int)
    dropping.add_argument('--reason', required=True)
    actions.add_parser('check', help='Flag WIPs waiting on James that the order misses, and items whose PR closed')
    args = parser.parse_args(list(arguments))
    if not isinstance(options, dict) or not isinstance(options.get('state'), str):
        raise ValueError('ai team order needs ai.teamTick.state, the team state file.')
    path = expand(options['state'])
    with open(path, encoding='utf-8-sig', newline='') as stream:
        text = stream.read()
    head, section, tail = _split(text)
    action = args.action or 'list'
    if action == 'list':
        for _, number, item in items(section):
            print(f'{number}. {item}')
        return 0
    if action == 'todo':
        lines, problems = todo(section, dev.pr_link, args.top, _pr_reader(dev))
        for line in lines:
            print(line)
        for problem in problems:
            print(f'ai team order todo: {problem}', file=sys.stderr)
        return 1 if problems else 0
    if action == 'check':
        lists = work_check.configured(work_lists, expand) if work_lists else {}
        work = [p for p, kind in lists.items() if kind == 'work']
        found = check(section, work[0] if work else None, _pr_reader(dev))
        for line in found:
            print(line)
        print(f"{len(found)} finding{'s' if len(found) != 1 else ''}")
        return 1 if found else 0
    if action == 'add':
        try:
            text = gated(args.text, args.gate, args.why, args.authority)
        except ValueError as error:
            print(f'ai team order add: {error}', file=sys.stderr)
            return 2
        section = add(section, f'[{PLACES[args.where][0]}] {text}' if args.where else text, args.at)
    elif action == 'where':
        section = where(section, args.number, args.spot)
    elif action == 'move':
        section = move(section, args.number, args.to)
    elif action == 'drop':
        section = drop(section, args.number, args.reason, datetime.now())
    else:
        section = done(section, args.number, datetime.now())
    with open(path, 'w', encoding='utf-8', newline='') as stream:
        stream.write('\n'.join([*head, *section, *tail]))
    for _, number, item in items(section):
        print(f'{number}. {item[:100]}')
    return 0

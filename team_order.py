"""`ai team order`: the lead's ranked queue for James, the `## Review order` section of the team state file.

Only the section's numbered `N. ` item lines and its `Done by James:` line are read and written; every other line
stays as written. Items renumber from the first item's number after each change. `check` reports every active WIP
waiting on James that the section never mentions (by PR ID or WIP ID), and every item naming a PR that is no longer
active.
"""

import argparse
from contextlib import redirect_stderr
from datetime import datetime
import io
import re

import team_downtime
import work_check

HEADING = '## Review order'
ITEM = re.compile(r'^(\d+)\. (.*)$')
DONE = 'Done by James:'
PR_ID = re.compile(r'(?<![\w.])1\d{7}(?![\w])')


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
    first = found[0][1] if found else 1
    for offset, (index, _, text) in enumerate(found):
        ending = '\r' if section[index].endswith('\r') else ''
        section[index] = f'{first + offset}. {text}{ending}'
    return section


def add(section, text, at=None):
    """Insert `text` as item `at` (default: last), before the item now holding that number."""
    found = items(section)
    ending = '\r' if any(line.endswith('\r') for line in section) else ''
    if not found:
        section[1:1] = [f'1. {text}{ending}']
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


def done(section, number, now):
    """Move item `number` to the `Done by James:` line with the time, adding that line after the items if missing."""
    found = {num: (index, text) for index, num, text in items(section)}
    if number not in found:
        raise ValueError(f'no item {number} in the Review order')
    index, text = found[number]
    del section[index]
    entry = f'{now:%H:%M} {text}'
    line = next((i for i, value in enumerate(section) if value.startswith(DONE)), None)
    if line is None:
        last = max((i for i, _, _ in items(section)), default=0)
        ending = '\r' if section[last].endswith('\r') else ''
        section[last + 1:last + 1] = [ending, f'{DONE} {entry}{ending}']
    else:
        ending = '\r' if section[line].endswith('\r') else ''
        section[line] = f"{section[line].rstrip(chr(13))}; {entry}{ending}"
    return _renumber(section)


def _with_james(header):
    return header.get('State') == 'waiting' and header.get('Waiting on', '').startswith('James')


def _standing(header):
    if 'Waiting on' in header:
        return f"waiting on {header['Waiting on']}"
    return {'review': 'in review'}.get(header['State'], header['State'])


def check(section, work_path, read_status):
    """Lines for each active WIP waiting on James that the section never mentions, each item naming a PR whose
    active WIP doesn't wait on James, and each item naming a PR that `read_status(pr_id)` says is completed or
    abandoned (or couldn't read)."""
    text = '\n'.join(section)
    mentioned = set(PR_ID.findall(text))
    found, owners = [], {}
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
                statuses[pr_id] = read_status(int(pr_id))
            status = statuses[pr_id]
            if status is None:
                found.append(f'order: unknown: item {number} names PR {pr_id}, which could not be read')
            elif status in ('completed', 'abandoned'):
                found.append(f'order: item {number} names PR {pr_id}, which is {status}; move it to Done or drop it')
    return found


def _status_reader(dev):
    def read(pr_id):
        lookup = argparse.Namespace(id=pr_id, resolved_pr=None)
        try:
            with redirect_stderr(io.StringIO()):
                dev._resolve_pr_context(lookup)  # pylint: disable=protected-access
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return (lookup.resolved_pr or {}).get('status')
    return read


def lines_for_tick(state, lists, dev):
    """`check`'s lines for the tick's hourly pass; one unknown line when the state file can't be read."""
    try:
        with open(state, encoding='utf-8-sig') as stream:
            _, section, _ = _split(stream.read())
    except (OSError, ValueError) as error:
        return [f'order: unknown: {error}']
    work = [path for path, kind in lists.items() if kind == 'work']
    return check(section, work[0] if work else None, _status_reader(dev))


def main(options, work_lists, expand, arguments, dev):
    """Run `ai team order list|add|done|check` on the `ai.teamTick` state file."""
    parser = argparse.ArgumentParser(prog='ai team order', description="James's ranked Review order in the state file.")
    actions = parser.add_subparsers(dest='action')
    actions.add_parser('list', help='Print the numbered items')
    adding = actions.add_parser('add', help='Insert an item and renumber')
    adding.add_argument('text')
    adding.add_argument('--at', type=int, help='Its number (default: last)')
    finishing = actions.add_parser('done', help='Move an item to the "Done by James:" line with the time')
    finishing.add_argument('number', type=int)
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
    if action == 'check':
        lists = work_check.configured(work_lists, expand) if work_lists else {}
        work = [p for p, kind in lists.items() if kind == 'work']
        found = check(section, work[0] if work else None, _status_reader(dev))
        for line in found:
            print(line)
        print(f"{len(found)} finding{'s' if len(found) != 1 else ''}")
        return 1 if found else 0
    section = add(section, args.text, args.at) if action == 'add' else done(section, args.number, datetime.now())
    with open(path, 'w', encoding='utf-8', newline='') as stream:
        stream.write('\n'.join([*head, *section, *tail]))
    for _, number, item in items(section):
        print(f'{number}. {item[:100]}')
    return 0

"""Reconcile local work entries with the current Azure DevOps cycle, read-only."""

from datetime import date
import json
import os
import re
import shutil
import subprocess
import urllib.parse

from dev_cli.core import ado_client
from dev_cli.dev import work
from dev_cli.dev.work import ENTRY_ID, KEBAB, PRIORITY, WORK_HEADINGS


_ITEM_LINK = re.compile(r'https://(?:dev\.azure\.com/([^/\s]+)/'
                        r'|([a-z0-9-]+)\.visualstudio\.com/(?:DefaultCollection/)?)'
                        r'([^/\s]+)/_workitems/(?:edit/)?(\d+)\b', re.IGNORECASE)
_PRIMARY = re.compile(r'^[ \t]*(?:- )?(?:Primary work item|Work item|Deliverable|Bug|Task):',
                      re.IGNORECASE)
_LINK_SECTION = re.compile(r'^#{3,5} Work items and PRs[ \t]*\n(.*?)(?=^#{1,6} |\Z)', re.MULTILINE | re.DOTALL)
_TERMINAL_STATES = {'closed', 'completed', 'done', 'removed', 'resolved'}


def _az(*args, output='json'):
    command = [shutil.which('az') or 'az', *args, '--output', output, '--only-show-errors']
    try:
        result = subprocess.run(command, capture_output=True, encoding='utf-8', timeout=60, check=False)
    except subprocess.TimeoutExpired as error:
        raise ValueError(f'Azure CLI timed out: {" ".join(args[:3])}') from error
    if result.returncode:
        raise ValueError(f'Azure CLI {" ".join(args[:3])} failed (exit {result.returncode}): {result.stderr.strip()}')
    return json.loads(result.stdout) if output == 'json' else result.stdout.strip()


def _current_cycle(tree, project, today):
    def contains_today(node):
        children = node.get('children') or []
        if children:
            return any(contains_today(child) for child in children)
        attributes = node.get('attributes') or {}
        start, finish = attributes.get('startDate'), attributes.get('finishDate')
        return bool(start and finish and date.fromisoformat(start[:10]) <= today <= date.fromisoformat(finish[:10]))

    if not isinstance(tree, dict) or tree.get('name', '').casefold() != project.casefold():
        raise ValueError('Azure DevOps returned an unexpected iteration root')
    cycles = [cycle['name'] for cycle in (tree.get('children') or [])
              if cycle['name'].casefold() not in ('archive', 'future') and contains_today(cycle)]
    if len(cycles) != 1:
        raise ValueError(f'Expected one dated iteration cycle for {today}; found {len(cycles)}')
    return f'{project}\\{cycles[0]}'


def _wiql_text(value):
    return "'" + value.replace("'", "''") + "'"


def _query(org_url, where):
    result = _az('boards', 'query', '--org', org_url,
                 '--wiql', f'SELECT [System.Id], [System.State], [System.AssignedTo], [System.Parent] '
                           f'FROM WorkItems WHERE {where}')
    rows = {}
    if not isinstance(result, list):
        raise ValueError('Invalid Azure DevOps work-item list')
    for row in result:
        item = row.get('id') if isinstance(row, dict) else None
        if (not isinstance(item, int) or isinstance(item, bool) or item <= 0
                or not isinstance(row.get('fields'), dict) or item in rows):
            raise ValueError('Invalid or duplicate Azure DevOps work item')
        rows[item] = row['fields']
    return rows


def _work_ids(text):
    all_ids, active_ids = set(), set()
    active = False
    for line in text.splitlines():
        if line.startswith('# '):
            active = line[2:].startswith(WORK_HEADINGS[0])
        elif (priority := PRIORITY.match(line)) and priority[2].strip() == 'Backlog':
            active = False
        ids = {value for value in ENTRY_ID.findall(line) if KEBAB.fullmatch(value)}
        all_ids.update(ids)
        if active:
            active_ids.update(ids)
    return all_ids, active_ids


def item_ids(text, org, project):
    definitions = dict(re.findall(r'^\[([^]\n]+)\]:[ \t]*(\S+)', text, re.MULTILINE))

    def ids(lines):
        expanded = lines + '\n' + '\n'.join(definitions.get(label, '')
                                              for label in re.findall(r'\]\[([^]\n]+)\]', lines))
        return {int(number) for new, old, target, number in _ITEM_LINK.findall(expanded)
                if (new or old).casefold() == org.casefold()
                and urllib.parse.unquote(target).casefold() == project.casefold()}

    section = _LINK_SECTION.search(text)
    primary = '\n'.join(line for line in (section[1] if section else text).splitlines() if _PRIMARY.match(line))
    return ids(section[1] if section else primary), ids(primary)


def _tracked_items(path, text, org, project):
    all_ids, active_ids = _work_ids(text)
    tracked, primaries, rollout = set(), {}, set()
    for entry_id in sorted(all_ids):
        wip = path.parent / 'wip' / f'wip-{entry_id}.md'
        document = wip if wip.exists() else path.parent / f'{entry_id}.md'
        if document.exists():
            text = document.read_text(encoding='utf-8-sig')
            links, primary = item_ids(text, org, project)
            tracked.update(links)
            if entry_id in active_ids and len(primary) == 1:
                primaries[entry_id] = primary.pop()
            try:
                if work.awaits_rollout(work.tracking_header(text)):
                    rollout.add(entry_id)
            except ValueError:
                pass  # The WIP checks report a malformed header.
    return tracked, primaries, rollout


def _login():
    """The Azure CLI's signed-in user: from its profile when readable, so no az process starts, else from
    `az account show`."""
    account = ado_client.az_account()
    return account[0] if account else _az('account', 'show', '--query', 'user.name', output='tsv')


def check(path, text, board, login):
    """Return board discrepancies, raising before sync when the read cannot be verified."""
    org, separator, project = board.partition('/') if isinstance(board, str) else ('', '', '')
    if not (org and separator and project and '/' not in project and isinstance(login, str) and login.strip()):
        raise ValueError('workBoard needs ORG/PROJECT and identity.creatorEmail')
    if os.environ.get('AZURE_DEVOPS_EXT_PAT') or _login().casefold() != login.casefold():
        raise ValueError('Cannot verify Azure CLI uses the configured work-board identity')
    org_url = ado_client.project_url(org)
    try:
        tree = _az('boards', 'iteration', 'project', 'list', '--org', org_url, '--project', project, '--depth', '5')
        cycle = _current_cycle(tree, project, date.today())
    except (AttributeError, KeyError, TypeError) as error:
        raise ValueError('Invalid Azure DevOps iteration response') from error
    board_rows = _query(org_url, f'[System.TeamProject] = {_wiql_text(project)} AND [System.AssignedTo] = @Me '
                                 f'AND [System.IterationPath] UNDER {_wiql_text(cycle)} AND '
                                 "(([System.WorkItemType] IN ('Deliverable', 'Task') "
                                 "AND [System.State] = 'Started') OR "
                                 "([System.WorkItemType] IN ('Bug', 'Measure') AND [System.State] = 'Active'))")
    for fields in board_rows.values():
        assigned = fields.get('System.AssignedTo')
        if not isinstance(assigned, dict) or str(assigned.get('uniqueName', '')).casefold() != login.casefold():
            raise ValueError('Azure DevOps board item did not match the configured identity')
    tracked, primaries, rollout = _tracked_items(path, text, org, project)
    findings = [f'{path}: BOARD work item {item} has no tracked entry'
                for item, fields in sorted(board_rows.items())
                if item not in tracked and fields.get('System.Parent') not in tracked]
    missing = set(primaries.values()) - board_rows.keys()
    if not missing:
        return findings
    item_list = ', '.join(map(str, sorted(missing)))
    outside = _query(org_url, f'[System.TeamProject] = {_wiql_text(project)} AND [System.Id] IN ({item_list})')
    if not missing <= outside.keys():
        raise ValueError('Could not verify the state of all primary items outside the board')
    for entry_id, item in primaries.items():
        if item not in missing:
            continue
        fields = outside[item]
        state = fields.get('System.State')
        assigned = fields.get('System.AssignedTo')
        assignee = assigned.get('uniqueName') if isinstance(assigned, dict) else None
        if not isinstance(state, str) or assigned is not None and not isinstance(assignee, str):
            raise ValueError(f'Could not verify state or assignee of primary item {item}')
        if entry_id in rollout and state.casefold() == work.ROLLOUT_STATE:
            continue
        if state.casefold() in _TERMINAL_STATES:
            findings.append(f'{path}: BOARD {entry_id} primary item {item} is {state}')
        elif assignee and assignee.casefold() != login.casefold():
            findings.append(f'{path}: BOARD {entry_id} primary item {item} is assigned elsewhere')
    return findings

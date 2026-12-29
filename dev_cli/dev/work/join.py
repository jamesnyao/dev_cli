"""Join local tracking (work.txt rows and WIPs) with Azure DevOps facts, read-only.

WIPs own each effort's short ID, primary work item, owner and intent; ADO owns item type, state, iteration and
native PR links. `check` reports where they disagree, and reports UNKNOWN instead of passing when a read fails.
"""

from datetime import date
from pathlib import Path
import re
import urllib.parse
from dev_cli.core import dev_config
from dev_cli.core.config import expand_config_path
from dev_cli.dev import work
from dev_cli.dev.work import board as work_board

NESTED_UNDER = re.compile(r'^Nested under ([a-z0-9]+(?:-[a-z0-9]+)*)\b', re.MULTILINE)
# A deliberate stack across efforts: the upper effort's WIP names the effort whose PRs it is stacked on.
STACKED_ON = re.compile(r'^Stacked on ([a-z0-9]+(?:-[a-z0-9]+)*)\b', re.MULTILINE)
TRACKED = re.compile(r'^## Work tracking\s*$', re.MULTILINE)
# Native states per type: what each work.txt section accepts, and which states are shipped.
ACTIVE_STATES = {'deliverable': {'started'}, 'task': {'started'}, 'bug': {'active'}}
BACKLOG_STATES = {'deliverable': {'proposed', 'committed'}, 'task': {'proposed', 'committed'}, 'bug': {'active'}}
DONE_STATES = {'deliverable': {'completed'}, 'task': {'completed'}, 'bug': {'closed'}}
TERMINAL_STATES = {'completed', 'cut', 'closed', 'removed'}
# At most this many fix-squad PRs (the researcher's proactive finds) are open at once.
FIX_SQUAD_CAP = 5


def _rows(text):
    """(line, id, section) for each work.txt row; section is active, backlog or done."""
    rows, section = [], None
    for number, line in enumerate(text.splitlines(), 1):
        if line.startswith('# '):
            heading = line[2:]
            section = ('active' if heading.startswith(work.WORK_HEADINGS[0])
                       else 'done' if heading.startswith(work.WORK_HEADINGS[1]) else None)
            continue
        priority = work.PRIORITY.match(line)
        if section == 'active' and priority and priority[2].strip() == 'Backlog':
            section = 'backlog'
            continue
        entry = work.ENTRY_ID.search(line)
        if section and entry and work.KEBAB.fullmatch(entry[1]):
            rows.append((number, entry[1], section))
    return rows


class Effort:  # pylint: disable=too-many-instance-attributes
    """One work.txt row and the WIP documents (its own and any nested ones) that describe it."""

    def __init__(self, line, entry_id, section, document):
        self.line, self.id, self.section, self.document = line, entry_id, section, document
        self.owner = self.primary = self.kind = None
        self.rollout = False
        self.prs, self.stacked_on = set(), set()


def load(report, work_path, org, project):
    """Local side of the join: efforts by ID, and each listed PR's owning effort IDs. Reports local problems."""
    text = work_path.read_bytes().decode('utf-8-sig')
    wip_dir = work_path.parent / 'wip'
    efforts, owners = {}, {}
    for line, entry_id, section in _rows(text):
        if entry_id in efforts:
            report.add(work_path, line, 'ROW', f'{entry_id} appears in more than one work.txt row')
            continue
        wip = wip_dir / f'wip-{entry_id}.md'
        document = wip if wip.exists() else work_path.parent / f'{entry_id}.md'
        efforts[entry_id] = Effort(line, entry_id, section, document)
    nested = {}
    for entry_id, path, folder in work.wip_paths(work_path):
        if entry_id in efforts and not folder:
            continue
        text = _read(report, path) or ''
        parent = NESTED_UNDER.search(text)
        if parent or folder:
            nested[entry_id] = (path, parent[1] if parent else folder)
        elif not TRACKED.search(text):
            report.add(path, 0, 'UNCLASSIFIED', 'headerless WIP with no work.txt row and no "Nested under <id>" line')
    for entry_id, (path, parent) in nested.items():
        target, seen = parent, {entry_id}
        while target in nested and target not in seen:
            seen.add(target)
            target = nested[target][1]
        if target not in efforts:
            report.add(path, 0, 'NESTED', f'parent {parent} does not lead to a work.txt row (missing or cyclic)')
            continue
        _read_effort(report, efforts[target], path, org, project, nested=True)
    for effort in efforts.values():
        if effort.document.exists():
            _read_effort(report, effort, effort.document, org, project)
        elif effort.section != 'done':
            report.add(work_path, effort.line, 'ROW', f'{effort.id} has no WIP or promoted document')
    for effort in efforts.values():
        for key in effort.prs:
            owners.setdefault(key, set()).add(effort.id)
    primaries = {}
    for effort in efforts.values():
        if effort.primary and effort.section != 'done':
            primaries.setdefault(effort.primary, []).append(effort.id)
    for item, ids in sorted(primaries.items()):
        if len(ids) > 1:
            report.add(work_path, 0, 'PRIMARY', f'item {item} is the primary of {", ".join(sorted(ids))}; '
                                                'one effort owns it (nest the others under it)')
    return efforts, owners


def _read(report, path):
    try:
        return path.read_text(encoding='utf-8-sig')
    except (OSError, UnicodeDecodeError) as error:
        report.add(path, 0, 'ROW', f'could not read: {error}')
        return None


def pr_key(org, project, repo, pr_id):
    """A PR's canonical identity: normalized organization, project and repository, plus its ID."""
    return (*(urllib.parse.unquote(part).casefold() for part in (org, project, repo)), int(pr_id))


def excluded_prs(urls):
    """Canonical keys of the configured `workExcludePRs` URLs: active PRs authored under your account for work
    you don't track, which the PR checks skip."""
    if not isinstance(urls, list):
        raise ValueError('workExcludePRs must be a list of PR URLs')
    keys = set()
    for url in urls:
        match = work.ADO_PR_LINK.fullmatch(url) if isinstance(url, str) else None
        if not match:
            raise ValueError(f'workExcludePRs entry is not an Azure DevOps PR URL: {url!r}')
        org, legacy, project, repo, pr_id = match.groups()
        keys.add(pr_key(org or legacy, project, repo, pr_id))
    return keys


def _read_effort(report, effort, path, org, project, nested=False):
    text = _read(report, path)
    if text is None:
        return
    try:
        effort.prs.update(pr_key(*link) for link in work.linked_prs(text))
    except ValueError as error:
        report.add(path, 0, 'ROW', str(error))
    effort.stacked_on.update(STACKED_ON.findall(text))
    if nested:
        return
    if NESTED_UNDER.search(text):
        report.add(path, 0, 'NESTED', f'{effort.id} has its own work.txt row, so it cannot also be nested')
    try:
        header = work.tracking_header(text)
    except ValueError:
        header = None  # The offline WIP checks already report a malformed header.
    effort.owner, effort.kind = (header or {}).get('Owner'), (header or {}).get('Kind')
    effort.rollout = work.awaits_rollout(header)
    _, primary = work_board.item_ids(text, org, project)
    if len(primary) == 1:
        effort.primary = primary.pop()
    elif effort.section != 'done':
        report.add(path, 0, 'PRIMARY', f'{effort.id} needs exactly one primary work item line; found {len(primary)}')


def _current_leaf(leaves, today):
    current = [path for path, start, finish in leaves if start <= today <= finish]
    return current[0] if len(current) == 1 else None, len(current)


def check(report, work_path, org, project, reads, today=None, excluded=frozenset()):
    """Join the local efforts with ADO; every read failure becomes an UNKNOWN finding, never a pass. Authored PRs
    whose canonical key is in `excluded` are skipped."""
    efforts, owners = load(report, work_path, org, project)
    try:
        authored = [pr for pr in reads.authored_prs()
                    if pr_key(org, project, pr['repository'], pr['id']) not in excluded]
        cohort = reads.cohort()
        leaves = reads.iterations()
        wanted = {effort.primary for effort in efforts.values() if effort.primary} | set(cohort)
        wanted |= {item for pr in authored for item in pr['workItems']}
        items = reads.items(sorted(wanted))
        items.update(reads.items(sorted({fields['parent'] for fields in items.values() if fields.get('parent')}
                                        - items.keys())))
        # An item without its type or state can't be classified, so it counts as unread.
        items = {item: fields for item, fields in items.items() if fields.get('type') and fields.get('state')}
    except (OSError, ValueError, KeyError, TypeError) as error:
        report.add(work_path, 0, 'UNKNOWN', f'could not read ADO, nothing verified live: {error}')
        return
    leaf, matches = _current_leaf(leaves, today or date.today())
    if leaf is None:
        report.add(work_path, 0, 'UNKNOWN', f'{matches} dated iterations contain today; iteration not verified')
    _check_rows(report, work_path, efforts, items, leaf)
    _check_cohort(report, work_path, efforts, cohort, items)
    _check_prs(report, work_path, efforts, owners, authored, items, org, project)
    _check_fix_squad(report, work_path, efforts, owners, authored, org, project)
    _check_stacks(report, work_path, efforts, owners, authored, org, project)
    _check_shared_items(report, work_path, authored, items)
    parents = {items[item].get('parent') for item in wanted if item in items and _kind(items[item])[0] == 'task'}
    _check_descriptions(report, work_path, items, wanted | parents)


# A description this short says what, not why: the symptom, evidence and cause belong in the item.
TERSE_CHARACTERS = 160


def _check_descriptions(report, work_path, items, linked):
    """Open Bugs and Deliverables the work links to need a description beyond one short sentence."""
    for item in sorted(item for item in linked if item in items):
        kind, state = _kind(items[item])
        if kind not in ('bug', 'deliverable') or state in TERMINAL_STATES:
            continue
        text = items[item].get('text') or ''
        sentences = [part for part in re.split(r'(?<=[.!?])\s+', text) if part]
        if text and (len(sentences) > 1 or len(text) >= TERSE_CHARACTERS):
            continue
        where = 'Description or Repro Steps' if kind == 'bug' else 'Description'
        found = f'one short sentence: "{text}"' if text else 'nothing'
        report.add(work_path, 0, 'DESCRIPTION', f'{items[item]["type"]} {item} has {found} in its {where}; '
                                                'add the symptom, evidence and cause (dev ado wi update)')


def _kind(fields):
    return (fields.get('type') or '').casefold(), (fields.get('state') or '').casefold()


def _check_rows(report, work_path, efforts, items, leaf):
    for effort in efforts.values():
        if not effort.primary:
            continue
        fields = items.get(effort.primary)
        if fields is None:
            report.add(work_path, effort.line, 'UNKNOWN', f'{effort.id} primary item {effort.primary} was not readable')
            continue
        kind, state = _kind(fields)
        if effort.section == 'active' and effort.rollout and kind == 'bug' and state == work.ROLLOUT_STATE:
            continue
        allowed = {'active': ACTIVE_STATES, 'backlog': BACKLOG_STATES, 'done': DONE_STATES}[effort.section]
        if kind not in allowed:
            report.add(work_path, effort.line, 'STATE', f'{effort.id} primary item {effort.primary} is a '
                                                        f'{fields["type"]}; expected a Deliverable, Task or Bug')
        elif state not in allowed[kind]:
            report.add(work_path, effort.line, 'STATE', f'{effort.id} is a {effort.section} row but its '
                                                        f'{fields["type"]} {effort.primary} is {fields["state"]}')
        elif effort.section == 'active' and leaf and fields.get('iteration') != leaf:
            report.add(work_path, effort.line, 'ITERATION', f'{effort.id} item {effort.primary} is in '
                                                            f'{fields.get("iteration")}, not the current {leaf}')


def _check_cohort(report, work_path, efforts, cohort, items):
    sections = {}
    for effort in efforts.values():
        if effort.primary:
            sections.setdefault(effort.primary, set()).add(effort.section)
    for item in sorted(cohort):
        if item not in items:
            report.add(work_path, 0, 'UNKNOWN', f'cohort Deliverable {item} was not readable')
            continue
        state = _kind(items[item])[1]
        rows = sections.get(item, set())
        if state == 'proposed' and 'backlog' not in rows:
            report.add(work_path, 0, 'COHORT', f'Proposed Deliverable {item} has no Backlog row')
        elif state == 'started' and 'active' not in rows:
            report.add(work_path, 0, 'COHORT', f'Started Deliverable {item} has no active row')
        elif state == 'committed' and not rows:
            report.add(work_path, 0, 'COHORT', f'Committed Deliverable {item} has no row')


def _link_verdict(refs, primary, items):
    """'valid' when an open Task under an open Deliverable or Bug (the primary one, when the PR has an owning effort)
    or an open Bug (the primary one, likewise) is linked; 'unknown' when only an unreadable parent could make it valid;
    otherwise 'invalid'. Closed historical links beside a valid one don't matter."""
    unknown = False
    for ref in refs:
        kind, state = _kind(items[ref])
        if state in TERMINAL_STATES:
            continue
        if kind == 'bug' and (primary is None or ref == primary):
            return 'valid'
        parent = items[ref].get('parent')
        if kind != 'task' or not parent or (primary is not None and primary not in (parent, ref)):
            continue
        if parent not in items:
            unknown = True
        elif _kind(items[parent])[0] in ('deliverable', 'bug') and _kind(items[parent])[1] not in TERMINAL_STATES:
            return 'valid'
    return 'unknown' if unknown else 'invalid'


def _check_prs(report, work_path, efforts, owners, authored, items, org, project):
    for pr in authored:
        pr_id, refs = pr['id'], pr['workItems']
        owning = sorted(owners.get(pr_key(org, project, pr['repository'], pr_id), ()))
        if not owning:
            report.add(work_path, 0, 'UNLISTED', f'active PR {pr_id} ({pr["repository"]}) is not listed under '
                                                 'Work items and PRs in any WIP')
        elif len(owning) > 1:
            report.add(work_path, 0, 'DUPLICATE', f'active PR {pr_id} is listed by {", ".join(owning)}; '
                                                  'one effort owns it, others cite it outside Work items and PRs')
        primary = efforts[owning[0]].primary if len(owning) == 1 else None
        verdict = 'unknown' if any(ref not in items for ref in refs) else _link_verdict(refs, primary, items)
        if not refs:
            report.add(work_path, 0, 'LINK', f'active PR {pr_id} has no linked work item')
        elif verdict == 'unknown':
            report.add(work_path, 0, 'UNKNOWN',
                       f'active PR {pr_id} links a work item (or parent) that was not readable')
        elif verdict == 'invalid':
            linked = ', '.join(f"{items[ref].get('type')} {ref} ({items[ref].get('state')})" for ref in sorted(refs))
            if all(_kind(items[ref])[1] in TERMINAL_STATES for ref in refs):
                detail = 'links only closed or cut items'
            elif primary:
                kind = items[primary]['type'] if primary in items else 'primary item'
                detail = (f"links neither {owning[0]}'s open Bug {primary} nor a Task under it"
                          if _kind(items.get(primary, {}))[0] == 'bug'
                          else f"links no Task under {owning[0]}'s open {kind} {primary}")
            else:
                detail = 'links no Task under an open Deliverable or Bug, and no open Bug'
            report.add(work_path, 0, 'LINK', f'active PR {pr_id} {detail}; it links {linked}')
        if pr['draft'] and len(owning) == 1 and not efforts[owning[0]].owner:
            report.add(work_path, 0, 'OWNER', f'draft PR {pr_id} has no confirmed owner in {owning[0]}\'s WIP')


def fix_squad(work_path, org, project, reads, excluded=frozenset()):
    """(fix-squad PR IDs, PR IDs of unknown origin) among your active authored PRs, for metrics; a failed ADO read
    raises rather than returning a count."""
    efforts, owners = load(work.Report(), Path(work_path), org, project)
    authored = [pr for pr in reads.authored_prs() if pr_key(org, project, pr['repository'], pr['id']) not in excluded]
    confirmed, unknown, _ = _fix_squad_counts(efforts, owners, authored, org, project)
    return confirmed, unknown


def fix_squad_verdict(confirmed, unknown):
    """OVER CAP when the fix-squad PRs alone exceed the cap, HOLD when they and unknown-origin PRs reach it."""
    if len(confirmed) > FIX_SQUAD_CAP:
        return 'OVER CAP'
    return 'HOLD' if len(confirmed) + len(unknown) >= FIX_SQUAD_CAP else None


def fix_squad_listing(confirmed, unknown, verdict):
    """The open fix-squad PRs, and any of unknown origin, against the cap, as the check and PR creation word it."""
    listed = f"{len(confirmed)} open fix-squad PRs ({', '.join(map(str, sorted(confirmed))) or 'none'})"
    if unknown:
        listed += f" and {len(unknown)} of unknown origin ({', '.join(map(str, sorted(unknown)))})"
    return f"{listed} {'exceed' if verdict == 'OVER CAP' else 'reach'} the cap of {FIX_SQUAD_CAP}"


def new_pr_hold(branch):
    """Why a new PR from `branch` waits for the fix-squad cap, as (origin, problem, until) in plain words, or None
    when it may open. Fix-squad and unclassified work (no open WIP names the branch, or its WIP has no Kind), which
    the cap counts, waits while the open fix-squad PRs reach the cap (FIXSQUAD HOLD or OVER CAP) or while the cap
    can't be read. Without `workBoard` and exactly one work list there's no cap to keep."""
    kinds = None
    try:
        config = dev_config.load_config()
        reader = fix_squad_reader(config)
        lists = work.configured(config['workLists'], expand_config_path) if config.get('workLists') else {}
        works = [Path(path) for path, kind in lists.items() if kind == 'work']
        if reader is None or len(works) != 1:
            return None
        org, _, project = config['workBoard'].partition('/')
        efforts, _ = load(work.Report(), works[0], org, project)
        named = re.compile(rf'(?<![\w.-]){re.escape(branch)}(?![\w/-])')
        kinds = {effort.kind for effort in efforts.values() if effort.section != 'done' and effort.document.exists()
                 and named.search(effort.document.read_text(encoding='utf-8-sig'))}
        if kinds and 'fix-squad' not in kinds and None not in kinds:
            return None
        confirmed, unknown = reader(works[0])
        verdict = fix_squad_verdict(confirmed, unknown)
        if not verdict:
            return None
        problem = f'{fix_squad_listing(confirmed, unknown, verdict)} (dev work check --live: FIXSQUAD {verdict})'
        until = 'No new fix-squad PR opens until one lands.'
    except (OSError, ValueError, KeyError) as error:
        problem, until = f"the fix-squad cap couldn't be read ({error})", 'It opens once the cap reads with room.'
    if kinds is None:
        origin = 'its origin is unread'
    elif not kinds:
        origin = (f"no open WIP names {branch}, so its origin counts as unknown; name the branch in its WIP and set "
                  "that WIP's Kind (fix-squad, team-found or requested) in its Work tracking header")
    elif None in kinds:
        origin = "its WIP has no Kind, so its origin counts as unknown; set Kind in that WIP's Work tracking header"
    else:
        origin = "its WIP's Kind is fix-squad"
    return origin, problem, until


def _fix_squad_counts(efforts, owners, authored, org, project):
    confirmed, unknown, unclassified = set(), set(), set()
    for pr in authored:
        owning = owners.get(pr_key(org, project, pr['repository'], pr['id']), set())
        kinds = {efforts[entry_id].kind for entry_id in owning}
        if 'fix-squad' in kinds:
            confirmed.add(pr['id'])
        elif not owning or None in kinds:
            unknown.add(pr['id'])
            unclassified.update(entry_id for entry_id in owning if efforts[entry_id].kind is None)
    return confirmed, unknown, unclassified


def _check_fix_squad(report, work_path, efforts, owners, authored, org, project):
    """Cap the open fix-squad PRs, drafts and published together, each open child included. A PR whose origin
    isn't classified (unlisted, or its effort has no Kind) counts as unknown, never as a free slot."""
    confirmed, unknown, unclassified = _fix_squad_counts(efforts, owners, authored, org, project)
    for entry_id in sorted(unclassified):
        report.add(efforts[entry_id].document, 0, 'KIND',
                   f"{entry_id} has an active PR but no Kind ({', '.join(work.TRACKING_KINDS)}); "
                   'its PRs count as unknown toward the fix-squad cap')
    verdict = fix_squad_verdict(confirmed, unknown)
    if not verdict:
        return
    report.add(work_path, 0, 'FIXSQUAD', f"{verdict}: {fix_squad_listing(confirmed, unknown, verdict)}; no new "
                                         f'fix-squad proposal until one lands and the confirmed count is below '
                                         f'{FIX_SQUAD_CAP}')


def _check_stacks(report, work_path, efforts, owners, authored, org, project):
    """A native stack (PRs joined by their base PR) whose PRs more than one effort lists, unless each effort but one
    records `Stacked on <id>` for another of them: a design pivot that left records in a second WIP."""
    parent = {}

    def root(pr_id):
        while parent.setdefault(pr_id, pr_id) != pr_id:
            pr_id = parent[pr_id]
        return pr_id

    for pr in authored:
        if pr.get('base'):
            parent[root(pr['id'])] = root(pr['base'])
    stacks = {}
    for pr in authored:
        for entry_id in owners.get(pr_key(org, project, pr['repository'], pr['id']), ()):
            stacks.setdefault(root(pr['id']), {}).setdefault(entry_id, set()).add(pr['id'])
    for listed in stacks.values():
        undeclared = [entry_id for entry_id in listed
                      if not efforts[entry_id].stacked_on & (listed.keys() - {entry_id})]
        # One PR two efforts list is a DUPLICATE; a split stack has different PRs in different efforts.
        if len(undeclared) > 1 and len(set().union(*listed.values())) > 1:
            parts = '; '.join(f"{entry_id} ({', '.join(map(str, sorted(ids)))})"
                              for entry_id, ids in sorted(listed.items()))
            report.add(work_path, 0, 'STACK', f'one native stack is listed by {parts}; one effort owns a stack, or '
                                              'the upper effort records "Stacked on <id>"')


def _check_shared_items(report, work_path, authored, items):
    """An open work item that more than one active PR links: completing either PR completes the item for all of them
    (ADO's "complete associated work items"), so each PR links its own Task or Bug."""
    linked = {}
    for pr in authored:
        for ref in pr['workItems']:
            linked.setdefault(ref, set()).add(pr['id'])
    for item, prs in sorted(linked.items()):
        if len(prs) < 2 or (item in items and _kind(items[item])[1] in TERMINAL_STATES):
            continue
        label = f"{items[item]['type']} {item}" if item in items else f'work item {item} (unread)'
        report.add(work_path, 0, 'SHARED', f"{label} is linked by active PRs {', '.join(map(str, sorted(prs)))}; "
                                           'completing one completes it for all, so give each PR its own Task or Bug')


def fix_squad_reader(config):
    """A `work_path -> (fix-squad PR IDs, unknown-origin PR IDs)` reader for the configured `workBoard`, or None
    without one; a malformed `workExcludePRs` or a failed read raises when it is called."""
    board = config.get('workBoard')
    if board is None:
        return None

    def read(work_path):
        org, _, project = board.partition('/')
        return fix_squad(work_path, org, project, work.WorkReads(org, project, config.get('workBoardArea')),
                         excluded_prs(config.get('workExcludePRs', [])))
    return read

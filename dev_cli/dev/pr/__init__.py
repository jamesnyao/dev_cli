"""`dev pr`: list, create, describe, review, push and manage pull requests."""

import argparse
from collections import Counter
from contextlib import contextmanager, redirect_stdout
from datetime import datetime, timezone
import fnmatch
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import textwrap
import time
import urllib.parse
import urllib.request

from dev_cli.core import user
from dev_cli.core.config import expand_config_path
from dev_cli.dev import md
from dev_cli.core import ado_client
from dev_cli.core import dev_config
from dev_cli.core import terminal
from dev_cli.dev.pr import policies as pr_policies
from dev_cli.core import public_names


def _fetch_pr_threads(org, project, repo, pr_id):
    """Fetch PR comment threads from ADO REST API. Returns list of threads or None."""
    base = f'{ado_client.project_url(org, project)}/_apis/git/repositories'
    data = ado_client.ado_get_json(
        f'{base}/{ado_client.quoted(repo)}/pullrequests/{pr_id}/threads?api-version={ado_client.ADO_API_VERSION}')
    if (not isinstance(data, dict) or not isinstance(data.get('value'), list)
            or not all(isinstance(thread, dict) for thread in data['value'])):
        return None
    return data['value']


def _pr_policy_entry(org, project, record):
    """One included evaluation for `dev pr policy --json`: name, status, whether it blocks, its build definition and
    run, and for a build policy whether its pass expired, whether a newer target merge exists (ADO still accepts
    that pass), and whether it needs a run. `blocksCompletion` is whether this evaluation stops ADO completing the
    PR: a blocking policy that isn't approved (or not applicable), or whose pass expired."""
    status = record.get('status')
    if not isinstance(status, str) or not status.strip():
        raise ValueError('Missing policy status')
    context = record.get('context') or {}
    build_id = context.get('buildId')
    definition_id = (record['configuration'].get('settings') or {}).get('buildDefinitionId')
    blocking = record['configuration'].get('isBlocking') is True
    expired = pr_policies.expired(record) if definition_id else None
    return {'name': next((name for name in pr_policies.pr_policy_names(record) if name), None), 'status': status,
            'blocking': blocking,
            'url': f'{ado_client.project_url(org, project)}/_build/results?buildId={build_id}' if build_id else None,
            'definitionId': definition_id, 'buildId': build_id,
            'expired': expired, 'notCurrent': context.get('buildIsNotCurrent') is True if definition_id else None,
            'needsRun': pr_policies.needs_run(record) if definition_id else None,
            'blocksCompletion': blocking and (status not in ('approved', 'notApplicable') or expired is True)}


def _pr_policy_run_url(org, project, record, exclude):
    """Return an outstanding policy's Azure Pipelines run link, if it has a run."""
    if record.get('status') not in ('queued', 'running', 'rejected', 'broken'):
        return None
    build_id = (record.get('context') or {}).get('buildId')
    if not build_id or not pr_policies.pr_policy_included(record, exclude):
        return None
    return f'{ado_client.project_url(org, project)}/_build/results?buildId={build_id}'


def _pr_policy_summary(org, project_id, pr_id, exclude):
    counts = Counter()
    for record in pr_policies.fetch_pr_policy_evaluations(org, project_id, pr_id):
        if pr_policies.pr_policy_included(record, exclude):
            status = record.get('status')
            if not isinstance(status, str) or not status.strip():
                raise ValueError('Missing policy status')
            if status != 'notApplicable':
                counts[status] += 1
    return dict(sorted(counts.items()))


def cmd_pr_list(args):
    """List all active PRs by the authenticated user in one Azure DevOps project."""
    from dev_cli.dev import pipeline  # pylint: disable=import-outside-toplevel
    try:
        org, project = pipeline.project(args)
        exclude = pr_policies.pr_policy_exclusions()
        entries = discover_authored_prs(org, project)
    except (OSError, ValueError) as error:
        terminal.emit_error(f'Incomplete PR discovery: {error}')
        return 1

    result = 0
    for project_id, entry in entries:
        try:
            entry['policies'] = _pr_policy_summary(org, project_id, entry['id'], exclude)
        except (OSError, ValueError) as error:
            terminal.emit_error(f"PR {entry['id']} policy summary unavailable: {error}")
            entry['policies'] = None
            result = 1
    if args.json:
        print(json.dumps([entry for _, entry in entries], indent=2))
    elif not entries:
        print('No active PRs authored by the authenticated user.')
    else:
        for _, entry in entries:
            state = 'draft' if entry['draft'] else 'active'
            policies = entry['policies']
            summary = 'unavailable' if policies is None else (
                ', '.join(f'{status}={count}' for status, count in policies.items()) or 'no evaluations')
            print(f"{entry['repository']} PR {entry['id']} [{state}] {entry['title']} - "
                  f"{entry['url']} | policies: {summary}")
    return result


def _pr_policy_queue_hold():
    """`pr.policyQueueHold`: build definition IDs or names that `--queue` runs only when selected exactly."""
    hold = (dev_config.load_config().get('pr') or {}).get('policyQueueHold', [])
    if not isinstance(hold, list) or not all(
            (isinstance(item, int) and not isinstance(item, bool)) or (isinstance(item, str) and item.strip())
            for item in hold):
        raise ValueError("pr.policyQueueHold must be a list of build definition IDs or names")
    return {str(item).casefold() for item in hold}


def _pr_policy_queue_limits():
    """`pr.policyQueueLimit`: build definition ID to the most runs of it that may be active before `--queue` holds it,
    since every run past that slows them all (an exact selector doesn't override it)."""
    limits = (dev_config.load_config().get('pr') or {}).get('policyQueueLimit', {})
    if not isinstance(limits, dict) or not all(
            str(key).isdigit() and isinstance(value, int) and not isinstance(value, bool) and value > 0
            for key, value in limits.items()):
        raise ValueError("pr.policyQueueLimit must map build definition IDs to a positive number of active runs")
    return {str(key): value for key, value in limits.items()}


def _active_runs(org, project_id, definition):
    """IDs of the queued and running builds of one definition, across all PRs and branches."""
    base = f'{ado_client.project_url(org, project_id)}'
    result = ado_client.ado_request('GET', f'{base}/_apis/build/builds?definitions={definition}'
                                           '&statusFilter=inProgress,notStarted&$top=1000'
                                           f'&api-version={ado_client.ADO_API_VERSION}')
    if not isinstance(result, dict) or not isinstance(result.get('value'), list):
        raise OSError(f'unexpected builds response for definition {definition}')
    return [build.get('id') for build in result['value']]


def _policy_keys(record):
    """A build evaluation's (definition ID, display names, the keys selectors and holds match, its label)."""
    config = record['configuration']
    definition = str((config.get('settings') or {}).get('buildDefinitionId', ''))
    # The type name ("Build") is shared by every build policy, so only display and status names select.
    display = [name for name in pr_policies.pr_policy_names(record)[:2] if name]
    names = [name.casefold() for name in display]
    return (definition, names, {definition.casefold(), *names},
            f"{display[0] if display else 'Build'} (definition {definition})")


def _requeued_with_any(records, exclude, hold, exact):
    """The held build policies ADO would requeue along with any other one: each that needs a run, is triggered
    automatically, and isn't named exactly. Requeueing one expired evaluation makes ADO re-evaluate the PR and queue
    every expired automatic build policy at once (12-29: two requeued on one PR, and the held one with them, all
    started at the same instant)."""
    found = []
    for record in records:
        config = record['configuration']
        if (config.get('type') or {}).get('displayName') != 'Build' \
                or not pr_policies.pr_policy_included(record, exclude) \
                or (config.get('settings') or {}).get('manualQueueOnly') is True \
                or not pr_policies.needs_run(record):
            continue
        _, _, keys, label = _policy_keys(record)
        if keys & hold and not keys & exact:
            found.append(label)
    return found


def _queue_pr_policies(org, project, project_id, records, exclude, selectors):  # pylint: disable=too-many-locals
    """Queue matching build evaluations; return 0, or 1 when any request failed or a capacity count couldn't be
    read, or when queueing would also start a held policy (`_requeued_with_any`), which queues nothing."""
    hold, limits, active = _pr_policy_queue_hold(), _pr_policy_queue_limits(), {}
    exact = {selector.casefold() for selector in selectors}
    risky, waiting = _requeued_with_any(records, exclude, hold, exact), []
    status, queued, held = 0, 0, 0
    for record in records:
        config = record['configuration']
        if (config.get('type') or {}).get('displayName') != 'Build' \
                or not pr_policies.pr_policy_included(record, exclude):
            continue
        definition, names, keys, label = _policy_keys(record)
        if selectors and not any(selector.casefold() == definition or any(
                fnmatch.fnmatchcase(name, selector.casefold()) for name in names) for selector in selectors):
            continue
        # A bare --queue runs only blocking builds; optional ones run when a selector picks them.
        if not selectors and not config.get('isBlocking'):
            continue
        # A selector also refreshes a pass that ADO still accepts but that predates the current target.
        refresh = bool(selectors) and record.get('status') == 'approved' and \
            (record.get('context') or {}).get('buildIsNotCurrent') is True
        if not pr_policies.needs_run(record) and not refresh:
            if selectors:
                terminal.emit_skip(f"Current, still accepted, or running: {label}")
            continue
        if keys & hold and not keys & exact:
            terminal.emit_skip(f"Held: {label}; select it by definition ID to queue it")
            held += 1
            continue
        if definition in limits:
            try:
                active.setdefault(definition, _active_runs(org, project_id, definition))
            except (ado_client.AdoError, OSError) as error:
                terminal.emit_error(f"Held: {label}; could not read active runs: {error}")
                status = 1
                continue
            runs = active[definition]
            if len(runs) >= limits[definition]:
                terminal.emit_skip(f"Held: {label}: {len(runs)} of {limits[definition]} concurrent runs active "
                                   f"({', '.join(map(str, runs))}); queue again when one finishes")
                held += 1
                continue
        if risky:
            waiting.append(label)
            continue
        try:
            url = (f'{ado_client.project_url(org, project_id)}/_apis/policy/evaluations/'
                   f'{ado_client.quoted(record["evaluationId"])}'
                   f'?api-version={ado_client.ADO_API_VERSION}-preview.1')
            result = ado_client.ado_request('PATCH', url)
        except ado_client.AdoError as error:
            terminal.emit_error(f"Queue request for {label} was rejected: {error}")
            status = 1
            continue
        except OSError as error:
            terminal.emit_error(f"Queue request for {label} failed; it may still have started: {error}")
            status = 1
            continue
        build_id = ((result or {}).get('context') or {}).get('buildId')
        queued += 1
        if definition in active:
            active[definition].append(build_id or 'new')
        print(f"Queued {label}: " + (f'{ado_client.project_url(org, project)}/_build/results?buildId={build_id}'
                                     if build_id else (result or {}).get('status', 'requested')))
    if waiting:
        names = ', '.join(risky)
        terminal.emit_error(
            f"Nothing queued: {names} is held and needs a run, and Azure DevOps requeues a PR's expired automatic "
            f"build policies together, so queueing {', '.join(waiting)} would start {names} too. To run it "
            'knowingly, name it by definition ID with the others (--queue <its ID> ...); otherwise leave this PR '
            'until it is current.')
        return 1
    if not queued and not status and not held:
        print("No selected build policy needs a run.")
    return status


PR_POLICY_WAIT_SECONDS = 60


# A just-requeued evaluation reads queued before its build starts; past this, a queued policy with no build never ran.
PR_POLICY_START_GRACE_SECONDS = 300


def _wait_pr_policies(org, project, project_id, pr_id, records, exclude, timeout_minutes):
    """Poll until no blocking build policy is queued or running, then print the --json entries. Exit 0 when every
    blocking build policy passed at the current head, 1 when one failed or still needs a run, 2 on timeout. Reviewer
    and other non-build policies are printed but not awaited: they change only when someone acts."""
    started = time.monotonic()
    deadline = started + timeout_minutes * 60
    while True:
        entries = [_pr_policy_entry(org, project, record) for record in records
                   if pr_policies.pr_policy_included(record, exclude)]
        builds = [entry for entry in entries if entry['blocking'] and entry['definitionId']]
        now = time.monotonic()
        pending = [entry['name'] for entry in builds if entry['status'] == 'running' or (
            entry['status'] == 'queued' and (entry['buildId'] or now - started < PR_POLICY_START_GRACE_SECONDS))]
        remaining = deadline - now
        if not pending or remaining <= 0:
            break
        time.sleep(min(PR_POLICY_WAIT_SECONDS, remaining))
        records = pr_policies.fetch_pr_policy_evaluations(org, project_id, pr_id)
    print(json.dumps(entries, indent=2))
    if pending:
        terminal.emit_error(f"Timed out after {timeout_minutes} min; still pending: {', '.join(pending)}")
        return 2
    failed = [entry['name'] for entry in builds if entry['status'] != 'approved' or entry['needsRun']]
    if failed:
        terminal.emit_error(f"Blocking build policies failed or need a run: {', '.join(failed)}")
        return 1
    return 0


def _pr_page(org, project, repo, pr_id):
    return (f'{ado_client.project_url(org, project)}/_git/'
            f'{ado_client.quoted(repo)}/pullrequest/{pr_id}')


def cmd_pr_policy(args):
    """Print links to pending or failed PR policy runs, or with --json every included evaluation.

    ``--queue [SELECTOR ...]`` queues included build policies that need a run, selected by build definition ID or
    name glob; ``pr.policyQueueHold`` entries run only when a selector names them exactly. ``--wait`` blocks until the
    blocking build policies finish, then prints the --json entries. A blocking Proof of Presence policy shows even when
    ``pr.policyExclude`` names it: only the author can clear it, and a line says so when it hasn't passed for the head.
    """
    wait = getattr(args, 'wait', False)
    if getattr(args, 'queue', None) is not None and (args.json or wait):
        terminal.emit_error("--queue is a separate mode from --json and --wait")
        return 1
    if getattr(args, 'timeout', None) is not None and (not wait or args.timeout <= 0):
        terminal.emit_error("--timeout needs --wait and a positive number of minutes")
        return 1
    target = _require_pr(args)
    if not target:
        return 1
    org, project, repo, pr_id = target
    pr = getattr(args, 'resolved_pr', None) or fetch_pr(org, project, repo, pr_id)
    project_id = (((pr or {}).get('repository') or {}).get('project') or {}).get('id')
    if not project_id:
        terminal.emit_error(f"Failed to fetch project details for PR !{pr_id}")
        return 1
    try:
        exclude = pr_policies.pr_policy_exclusions()
        records = pr_policies.fetch_pr_policy_evaluations(org, project_id, pr_id)
        if getattr(args, 'queue', None) is not None:
            return _queue_pr_policies(org, project, project_id, records, exclude, args.queue)
        if wait:
            return _wait_pr_policies(org, project, project_id, pr_id, records, exclude, args.timeout or 120)
        if args.json:
            output = json.dumps([_pr_policy_entry(org, project, record) for record in records
                                 if pr_policies.pr_policy_included(record, exclude) or pr_policies.is_presence(record)],
                                indent=2)
        else:
            lines = list(dict.fromkeys(filter(None, (
                _pr_policy_run_url(org, project, record, exclude) for record in records))))
            head = ((pr or {}).get('lastMergeSourceCommit') or {}).get('commitId')
            if missing := pr_presence(org, project_id, pr_id, head, records):
                lines.append(f'Proof of presence needed ({missing}): {_pr_page(org, project, repo, pr_id)}')
            output = '\n'.join(lines)
    except (OSError, ValueError) as error:
        terminal.emit_error(f"Cannot read PR policies: {error}")
        return 1
    if output:
        print(output)
    return 0


PR_HISTORY_KINDS = {'IsDraftUpdate', 'AutoCompleteUpdate', 'StatusUpdate', 'ReviewersUpdate'}


def cmd_pr_ready(args, coverage=None):
    """Print the PR's final look (`ready.report`); exit 0 only when it's ready for the user. `coverage(pr_id,
    commits)` finds the PR's Review coverage rows (`work.pr_coverage`), which the dev command passes in."""
    from dev_cli.dev.pr import ready  # pylint: disable=import-outside-toplevel
    if coverage is None:
        terminal.emit_error('dev pr ready needs the work lists to find Review coverage')
        return 1
    target = _require_pr(args)
    if not target:
        return 1
    org, project, repo, pr_id = target
    pr = getattr(args, 'resolved_pr', None) or fetch_pr(org, project, repo, pr_id)
    if not isinstance(pr, dict):
        terminal.emit_error(f"Failed to fetch PR !{pr_id}")
        return 1
    try:
        threads, iterations, statuses, evaluations, builds = ready.read(org, project, repo, pr_id, pr)
        found = ready.checks(pr, evaluations, builds, statuses, iterations, pr_policies.pr_policy_exclusions(),
                             ready.optional_pipelines(org, project, evaluations))
        commits = {((iteration.get('sourceRefCommit') or {}).get('commitId') or '').lower() for iteration in iterations}
        commits.add(((pr.get('lastMergeCommit') or {}).get('commitId') or '').lower())
        rows = coverage(pr_id, commits - {''})
        reviews = ready.ready_reviews()
    except (OSError, ValueError, KeyError, TypeError) as error:
        terminal.emit_error(f"Cannot read PR !{pr_id}'s final look: {error}")
        return 1
    lines, is_ready = ready.report(pr, found, ready.active_threads(threads), rows, reviews,
                                   _unchanged_since(org, project, repo, pr))
    print('\n'.join(lines))
    return 0 if is_ready else 1


def _pr_history(threads):
    """The PR's state changes from its system threads, oldest first: publishing or drafting, auto-complete, status,
    and reviewer changes, each with its time and ADO's own text ("<display name> set auto-complete"). ADO names the
    account, so an action a teammate took through it reads as that account's."""
    history = []
    for thread in threads:
        kind = ((thread.get('properties') or {}).get('CodeReviewThreadType') or {}).get('$value')
        comments = thread.get('comments') or [{}]
        if kind in PR_HISTORY_KINDS and not thread.get('isDeleted'):
            history.append({'time': thread.get('publishedDate'), 'kind': kind,
                            'text': ' '.join(str(comments[0].get('content') or '').split())})
    return sorted(history, key=lambda item: item['time'] or '')


PR_VOTES = {10: 'approved', 5: 'approved with suggestions', 0: 'no vote', -5: 'waiting for author', -10: 'rejected'}


def _pr_show_entry(org, project, pr, labels):
    """The `dev pr show` fields of an ADO pull request and its tag names; ValueError when an identifying field is
    missing."""
    try:
        pr_id, repo = pr['pullRequestId'], pr['repository']['name']
        entry = {'id': pr_id, 'repository': repo, 'title': pr['title'], 'status': pr['status'],
                 'draft': pr['isDraft'], 'source': pr['sourceRefName'], 'target': pr['targetRefName']}
    except (KeyError, TypeError) as error:
        raise ValueError('incomplete PR metadata') from error

    def commit(key):
        return (pr.get(key) or {}).get('commitId')

    entry.update(
        sourceCommit=commit('lastMergeSourceCommit'), targetCommit=commit('lastMergeTargetCommit'),
        mergeCommit=commit('lastMergeCommit'), mergeStatus=pr.get('mergeStatus'),
        author=(pr.get('createdBy') or {}).get('displayName'), created=pr.get('creationDate'),
        closed=pr.get('closedDate'), autoComplete=bool(pr.get('autoCompleteSetBy')),
        labels=sorted(labels),
        reviewers=[{'name': reviewer.get('displayName'), 'required': bool(reviewer.get('isRequired')),
                    'vote': PR_VOTES.get(reviewer.get('vote'), str(reviewer.get('vote')))}
                   for reviewer in pr.get('reviewers') or []],
        workItems=[int(ref['id']) for ref in pr.get('workItemRefs') or []],
        url=f'{ado_client.project_url(org, project)}/_git/{ado_client.quoted(repo)}/pullrequest/{pr_id}')
    return entry


def _print_pr_show(entry):
    def short(sha):
        return sha[:8] if sha else '?'
    state = 'draft' if entry['draft'] and entry['status'] == 'active' else entry['status']
    merge = f"merge {entry['mergeStatus'] or 'not computed'}"
    if entry['mergeCommit']:
        merge += f" ({short(entry['mergeCommit'])})"
    print(f"PR {entry['id']} [{state}] {entry['title']}")
    print(f"  {entry['repository']}: {entry['source']} @ {short(entry['sourceCommit'])} -> "
          f"{entry['target']} @ {short(entry['targetCommit'])}")
    print(f"  {merge}; auto-complete {'on' if entry['autoComplete'] else 'off'}")
    print(f"  labels: {', '.join(entry['labels']) or '-'}")
    print(f"  work items: {', '.join(str(item) for item in entry['workItems']) or '-'}")
    reviewers = '; '.join(f"{reviewer['name']} ({reviewer['vote']}{', required' if reviewer['required'] else ''})"
                          for reviewer in entry['reviewers'])
    print(f"  reviewers: {reviewers or '-'}")
    if entry.get('history') is None:
        print('  history: unknown (could not read the PR threads)')
    else:
        print(f"  history:{'' if entry['history'] else ' -'}")
        for item in entry['history']:
            print(f"    {(item['time'] or '?')[:16].replace('T', ' ')}Z  {item['text']}")
    print(f"  {entry['url']}")


def cmd_pr_link(args):
    """Print a Markdown link for each PR, with its repository and URL resolved from ADO, never typed by hand."""
    ids = list(dict.fromkeys([*([args.id] if args.id else []), *(args.ids or [])]))
    if not ids:
        terminal.emit_error("Give --id or --ids")
        return 1
    status = 0
    for pr_id in ids:
        link = pr_link(pr_id)
        if link is None:
            status = 1
            continue
        print(link)
    return status


REVIEW_KEYS = {'reviewers': list, 'verdict': str, 'risk': str, 'summary': str, 'change': str, 'why': str,
               'risks': list, 'comments': list}


REVIEW_COMMENT_KEYS = {'label': str, 'file': str, 'line': int, 'text': str}


REVIEW_WIDTH = 100


def _review_input(path):
    """The reviewers' structured review, validated: every section present and nonempty, nothing unknown."""
    try:
        review = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as error:
        raise ValueError(f'cannot read review input {path}: {error}') from error
    if not isinstance(review, dict):
        raise ValueError('review input must be a JSON object')
    unknown, missing = review.keys() - REVIEW_KEYS.keys(), REVIEW_KEYS.keys() - review.keys()
    if unknown or missing:
        raise ValueError(f"review input has unknown {sorted(unknown)} or missing {sorted(missing)} sections")
    for key, kind in REVIEW_KEYS.items():
        value = review[key]
        if not isinstance(value, kind) or (key != 'comments' and not value):
            raise ValueError(f'review section {key} must be a nonempty {kind.__name__}')
        if kind is list and key != 'comments' and not all(isinstance(entry, str) and entry.strip() for entry in value):
            raise ValueError(f'review section {key} must list nonempty strings')
    if review['risk'] not in ('Low', 'Medium', 'High'):
        raise ValueError('review risk must be Low, Medium or High')
    for key in ('summary', 'verdict', 'change'):
        if '\n' in review[key].strip():
            raise ValueError(f'review {key} must be one line: the doc opens with what the PR does, the verdict and '
                             'why, and what must change')
    for number, comment in enumerate(review['comments'], 1):
        if not isinstance(comment, dict) or comment.keys() != REVIEW_COMMENT_KEYS.keys() or not all(
                isinstance(comment[key], kind) and (comment[key] if kind is str else comment[key] > 0)
                for key, kind in REVIEW_COMMENT_KEYS.items()):
            raise ValueError(f'review comment {number} needs a nonempty label, file and text, and a positive line')
    return review


def _wrap(text, indent='', first=None):
    """Paragraphs wrapped for Markdown: blank lines separate paragraphs; `first` prefixes the first line."""
    out = []
    for paragraph in re.split(r'\n\s*\n', text.strip()):
        # A Markdown link's text stays on one line, so wrapping never splits it.
        joined = re.sub(r'\[[^]\n]*\]\([^)\s]*\)', lambda link: link[0].replace(' ', '\0'), ' '.join(paragraph.split()))
        lines = textwrap.wrap(joined, REVIEW_WIDTH, initial_indent=first or indent, subsequent_indent=indent,
                              break_long_words=False, break_on_hyphens=False)
        out.append('\n'.join(lines).replace('\0', ' '))
        first = None
    return f'\n{indent.rstrip()}\n'.join(out)


def _review_markdown(pr_id, link, pr, repo, review):
    def cell(value):
        return value.replace('|', '\\|')

    branches = ' → '.join(f"`{ref.removeprefix('refs/heads/')}`" for ref in (pr['sourceRefName'], pr['targetRefName']))
    lines = [f'# Review: PR {pr_id}', '', link, '', f"- **What it does:** {review['summary'].strip()}",
             f"- **Verdict:** {review['verdict'].strip()}", f"- **What must change:** {review['change'].strip()}",
             '', '| | |', '| --- | --- |',
             f"| Author | {cell((pr.get('createdBy') or {}).get('displayName') or 'unknown')} |",
             f'| Repository | {cell(repo)}, {branches} |',
             f"| Head | `{((pr.get('lastMergeSourceCommit') or {}).get('commitId') or 'unknown')[:10]}` |",
             f"| Reviewers | {cell(', '.join(review['reviewers']))} |", f"| Risk | **{review['risk']}** |",
             '', "## Why it's needed", '', _wrap(review['why']),
             '', '## Risk', '']
    lines += [_wrap(risk, '  ', '- ') for risk in review['risks']]
    lines += ['', '## Proposed comments', '']
    for number, comment in enumerate(review['comments'], 1):
        lines += [f"{number}. {comment['label'].strip()}, `{comment['file'].strip()}:{comment['line']}`:", '',
                  _wrap(comment['text'], '   > '), '']
    if not review['comments']:
        lines += ['None.', '']
    lines.append('Nothing has been posted or voted.')
    return '\n'.join(lines) + '\n'


REVIEW_REF = re.compile(r'(?<![\w/])[\w./-]+\.\w{1,8}:\d+\b')


def _review_warnings(review):
    """Readability misses in a review: a paragraph over 3 wrapped lines, or a file:line reference outside the
    proposed comments."""
    found = []
    parts = [('why', review['why']), *((f'risk {n}', risk) for n, risk in enumerate(review['risks'], 1)),
             *((f'comment {n}', comment['text']) for n, comment in enumerate(review['comments'], 1))]
    for name, text in parts:
        longest = max((len(textwrap.wrap(' '.join(paragraph.split()), REVIEW_WIDTH))
                       for paragraph in re.split(r'\n\s*\n', text.strip())), default=0)
        if longest > 3:
            found.append(f'{name} has a {longest}-line paragraph; keep each to about 3 lines')
    for name in ('summary', 'verdict', 'change', 'why', *(f'risk {n}' for n in range(1, len(review['risks']) + 1))):
        text = review[name] if name in review else review['risks'][int(name.split()[1]) - 1]
        if REVIEW_REF.search(text):
            found.append(f'{name} names {REVIEW_REF.search(text)[0]}; keep file:line references in the proposed '
                         'comments')
    return found


def cmd_pr_review_doc(args):
    """Write a formatted local review of a PR from the reviewers' JSON; nothing is posted to the PR."""
    try:
        review = _review_input(args.input)
    except ValueError as error:
        terminal.emit_error(f'Review not written: {error}')
        return 1
    folder = (dev_config.load_config().get('pr') or {}).get('reviewDir')
    out = Path(args.out) if args.out else Path(expand_config_path(folder)) / f'{args.id}.md' if folder else None
    if out is None:
        terminal.emit_error('Review not written: give --out, or set pr.reviewDir in dev_config.json')
        return 1
    lookup = argparse.Namespace(id=args.id, resolved_pr=None)
    ctx = resolve_pr_context(lookup)
    pr = lookup.resolved_pr
    if not ctx or not isinstance(pr, dict) or not pr.get('sourceRefName') or not pr.get('targetRefName'):
        terminal.emit_error(f'Review not written: cannot read PR {args.id}')
        return 1
    org, project, repo = ctx[:3]
    url = (f'{ado_client.project_url(org, project)}/_git/'
           f'{ado_client.quoted(repo)}/pullrequest/{args.id}')
    label = re.sub(r'([][])', r'\\\1', f"PR {args.id} {pr.get('title', '')}".rstrip())
    text = _review_markdown(args.id, f'[{label}]({url})', pr, repo, review)
    out.parent.mkdir(parents=True, exist_ok=True)
    draft = out.with_name(f'.{out.stem}.draft.md')
    draft.write_text(text, encoding='utf-8', newline='\n')
    with redirect_stdout(sys.stderr):
        lint = md.cmd_md(argparse.Namespace(paths=[str(draft)], config=None))
    if lint == 1:
        draft.unlink()
        terminal.emit_error('Review not written: the generated Markdown fails lint (above)')
        return 1
    draft.replace(out)
    for warning in _review_warnings(review):
        terminal.emit_warn(f'Review readability: {warning}')
    if lint:
        terminal.emit_warn(f'Wrote {out}, but it was not linted (no offline markdownlint)')
    else:
        print(f'Wrote {out}')
    return 0


def _pr_roll(org, repo, pr):
    """([(PR ID, title)], [(sha, subject)]) a roll PR brings in (`pr_rolls`), or None when `pr` moves no pinned ref
    that `pr.rolls` configures for `repo`. Raises ValueError or OSError when it can't tell."""
    from dev_cli.dev.pr import rolls  # pylint: disable=import-outside-toplevel
    entries = rolls.configured((dev_config.load_config().get('pr') or {}).get('rolls'), repo)
    if not entries:
        return None
    project = ((pr.get('repository') or {}).get('project') or {}).get('name')
    sides = {'target': (pr.get('lastMergeTargetCommit') or {}).get('commitId'),
             'source': (pr.get('lastMergeSourceCommit') or {}).get('commitId')}
    if not project or not all(sides.values()):
        raise ValueError('the PR has no merge commits to compare yet')
    base = (f'{ado_client.project_url(org, project)}/_apis/git/repositories/'
            f'{ado_client.quoted(repo)}')

    def read_file(path, side):
        query = urllib.parse.urlencode({'path': '/' + path.lstrip('/'), 'versionDescriptor.version': sides[side],
                                        'versionDescriptor.versionType': 'commit', 'includeContent': 'true',
                                        '$format': 'json', 'api-version': ado_client.ADO_API_VERSION})
        try:
            item = ado_client.ado_request('GET', f'{base}/items?{query}')
        except ado_client.AdoError as error:
            if error.code == 404:
                return None
            raise
        return item.get('content') if isinstance(item, dict) else None

    found = rolls.detect(entries, read_file)
    if not found:
        return None
    entry, old, new = found
    pin_project, pin_repo = entry['pins'].split('/', 1)
    pinned = f'{ado_client.project_url(org, pin_project)}/_apis/git'
    query = urllib.parse.urlencode({'searchCriteria.itemVersion.version': old, 'searchCriteria.itemVersion.versionType':
                                    'commit', 'searchCriteria.compareVersion.version': new,
                                    'searchCriteria.compareVersion.versionType': 'commit', '$top': 2000,
                                    'api-version': ado_client.ADO_API_VERSION})
    data = ado_client.ado_request('GET', f'{pinned}/repositories/{ado_client.quoted(pin_repo)}/commits?{query}')
    if not isinstance(data, dict) or not isinstance(data.get('value'), list):
        raise ValueError('unexpected commits response')

    def title_of(pr_id):
        found = ado_client.ado_request('GET', f'{pinned}/pullrequests/{pr_id}?api-version={ado_client.ADO_API_VERSION}')
        return found.get('title', '?') if isinstance(found, dict) else '?'

    return rolls.brought_in([(commit['commitId'], commit.get('comment', '')) for commit in reversed(data['value'])],
                            title_of)


def _roll_warned(target, description, pr=None):
    """Warn when a roll PR's description doesn't list every PR it brings in, or when it can't tell. `target` is
    (org, project, repo, PR ID); the PR is read only when `pr.rolls` configures its repository."""
    from dev_cli.dev.pr import rolls  # pylint: disable=import-outside-toplevel
    org, project, repo, pr_id = target
    try:
        if not rolls.configured((dev_config.load_config().get('pr') or {}).get('rolls'), repo):
            return
        pr = pr or fetch_pr(org, project, repo, pr_id)
        if not isinstance(pr, dict):
            raise ValueError(f'cannot read PR {pr_id}')
        roll = _pr_roll(org, repo, pr)
    except (OSError, ValueError) as error:
        print(f"{terminal.Colors.YELLOW}[!]{terminal.Colors.NC} Description: could not tell whether this PR is a "
              f"roll: {error}")
        return
    if roll and (absent := rolls.missing(description, roll[0])):
        print(f"{terminal.Colors.YELLOW}[!]{terminal.Colors.NC} Description: this roll brings in {len(roll[0])} PRs, "
              "and "
              f"{len(absent)} aren't listed in a fenced block (first: {absent[0]}); `dev pr roll --id "
              f"{pr.get('pullRequestId')}` prints the block")


def cmd_pr_roll(args):
    """Print the fenced list of PRs a roll PR brings in, for its description."""
    from dev_cli.dev.pr import rolls  # pylint: disable=import-outside-toplevel
    target = _require_pr(args)
    if not target:
        return 1
    org, project, repo, pr_id = target
    pr = fetch_pr(org, project, repo, pr_id)
    if not isinstance(pr, dict):
        terminal.emit_error(f"Failed to fetch PR !{pr_id}")
        return 1
    try:
        roll = _pr_roll(org, repo, pr)
    except (OSError, ValueError) as error:
        terminal.emit_error(f"Cannot read PR !{pr_id}'s roll: {error}")
        return 1
    if roll is None:
        print(f"PR !{pr_id} moves no pinned ref that pr.rolls configures; it is not a roll")
        return 0
    print(rolls.block(*roll))
    return 0


def cmd_pr_show(args):
    """Print one PR's live state: status, draft, refs and revisions, merge, reviewers, labels, work items, and the
    history of who published it, set auto-complete, changed its status, or changed its reviewers."""
    target = _require_pr(args)
    if not target:
        return 1
    org, project, repo, pr_id = target
    base = (f'{ado_client.project_url(org, project)}/_apis/git/repositories/{ado_client.quoted(repo)}'
            f'/pullrequests/{pr_id}')
    try:
        pr = ado_client.ado_request('GET', f'{base}?includeWorkItemRefs=true&api-version={ado_client.ADO_API_VERSION}')
        if not isinstance(pr, dict) or pr.get('pullRequestId') != int(pr_id):
            raise ValueError('unexpected PR response')
        tags = _pr_tag_names(f'{base}/labels?api-version={ado_client.ADO_API_VERSION}')
        entry = _pr_show_entry(org, project, pr, tags)
    except (OSError, ValueError) as error:
        terminal.emit_error(f"Cannot read PR !{pr_id}: {error}")
        return 1
    try:
        threads = _fetch_pr_threads(org, project, repo, pr_id)
    except (OSError, ValueError):
        threads = None
    entry['history'] = None if threads is None else _pr_history(threads)
    if args.json:
        print(json.dumps(entry, indent=2))
    else:
        _print_pr_show(entry)
    return 0


def _pr_tag_names(url):
    data = ado_client.ado_get_json(url, timeout=30)
    if not isinstance(data, dict) or not isinstance(data.get('value'), list):
        raise ValueError("Failed to fetch PR tags")
    if not all(isinstance(tag, dict) and isinstance(tag.get('name'), str)
               for tag in data['value']):
        raise ValueError("Invalid PR tag response")
    return {tag['name'] for tag in data['value']}


def _delete_pr_tag(url):
    ado_client.ado_request('DELETE', url)


def cmd_pr_tag(args):
    """List tags or add/remove named tags, optionally requiring a current tag."""
    for value in (args.add, args.remove, args.expect):
        if value is not None and not value.strip():
            terminal.emit_error("PR tag names must not be blank")
            return 1
    if args.add and args.add == args.remove:
        terminal.emit_error("Cannot add and remove the same PR tag")
        return 1
    target = _require_pr(args)
    if not target:
        return 1
    org, project, repo, pr_id = target
    base = (f'{ado_client.project_url(org, project)}/_apis/git/repositories/{ado_client.quoted(repo)}'
            f'/pullrequests/{pr_id}/labels')
    url = f'{base}?api-version={ado_client.ADO_API_VERSION}'
    try:
        names = _pr_tag_names(url)
        if args.expect and args.expect not in names:
            raise ValueError(f"Expected PR tag {args.expect!r} is missing; no changes made")
        expected_names = names | ({args.add} if args.add else set())
        if args.add and args.add not in names:
            if not ado_client.ado_post_json(url, {'name': args.add}):
                raise ValueError(f"Failed to add PR tag {args.add!r}")
        if args.remove and args.remove in names:
            # Recheck after adding: a user may have stopped the workflow meanwhile.
            if args.expect and _pr_tag_names(url) != expected_names:
                raise ValueError("PR tags changed; stopping")
            label = ado_client.quoted(args.remove)
            _delete_pr_tag(f'{base}/{label}?api-version={ado_client.ADO_API_VERSION}')
        expected_names.discard(args.remove)
        if args.add or args.remove:
            names = _pr_tag_names(url)
            if (args.add and args.add not in names) or (args.remove and args.remove in names):
                raise ValueError("PR tag update could not be verified; re-read tags before retrying")
            if args.expect and names != expected_names:
                raise ValueError("PR tags changed; stopping")
    except (OSError, ValueError) as error:
        terminal.emit_error(f"Cannot update/read PR tags: {error}")
        return 1
    if args.json:
        print(json.dumps(sorted(names)))
    else:
        print(f"PR !{pr_id} tags: {', '.join(sorted(names)) or '(none)'}")
    return 0


def _apply_bot_prefix(content):
    """Prepend BOT_COMMENT_PREFIX to a comment body unless already present."""
    content = (content or '').strip()
    if content.startswith(BOT_COMMENT_PREFIX):
        return content
    return f'{BOT_COMMENT_PREFIX}\n{content}'


def _post_pr_thread_reply(org, project, repo, pr_id, thread_id, parent_id, content):
    """Reply to an existing PR thread. Returns the created comment or None."""
    base = f'{ado_client.project_url(org, project)}/_apis/git/repositories'
    url = (f'{base}/{ado_client.quoted(repo)}/pullrequests/{pr_id}/threads/{thread_id}/comments'
           f'?api-version={ado_client.ADO_API_VERSION}')
    return ado_client.ado_post_json(url, {
        'parentCommentId': parent_id,
        'content': content,
        'commentType': 1,
    })


def _post_pr_thread_new(org, project, repo, pr_id, content, file_path=None, line=None):
    """Create a new PR thread. Anchors to file_path/line when given, else PR-level.
    Returns the created thread or None."""
    base = f'{ado_client.project_url(org, project)}/_apis/git/repositories'
    url = f'{base}/{ado_client.quoted(repo)}/pullrequests/{pr_id}/threads?api-version={ado_client.ADO_API_VERSION}'
    body = {
        'comments': [{'parentCommentId': 0, 'content': content, 'commentType': 1}],
        'status': 1,
    }
    if file_path:
        if not file_path.startswith('/'):
            file_path = '/' + file_path
        thread_context = {'filePath': file_path}
        if line:
            thread_context['rightFileStart'] = {'line': line, 'offset': 1}
            thread_context['rightFileEnd'] = {'line': line, 'offset': 1}
        body['threadContext'] = thread_context
    return ado_client.ado_post_json(url, body)


def _set_pr_thread_status(org, project, repo, pr_id, thread_id, status='fixed'):
    """Set a PR thread's status (e.g. 'fixed', 'closed'). Returns updated thread or None."""
    base = f'{ado_client.project_url(org, project)}/_apis/git/repositories'
    url = (f'{base}/{ado_client.quoted(repo)}/pullrequests/{pr_id}/threads/{thread_id}'
           f'?api-version={ado_client.ADO_API_VERSION}')
    return ado_client.ado_patch_json(url, {'status': status})


def _find_local_repo_path(org, project, repo):
    """Find the local clone path for an ADO repo from config. Returns path or None."""
    try:
        config = dev_config.load_config()
        base_path = dev_config.get_base_path(config)
        for entry in config.get('repos', []):
            parsed = ado_client.parse_ado_remote(entry.get('remoteUrl', ''))
            if parsed == (org, project, repo):
                return os.path.join(base_path, entry['path'])
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return None


def _git_out(repo, *cmd_args, env=None, binary=False):
    """A Git command's stdout (stripped text, or raw bytes); a failure raises ValueError with its stderr."""
    result = subprocess.run(['git', '--no-pager', '-C', str(repo), *cmd_args], capture_output=True, env=env,
                            check=False)
    if result.returncode:
        raise ValueError(f"git {' '.join(cmd_args[:2])} failed: {result.stderr.decode('utf-8', 'replace').strip()}")
    return result.stdout if binary else result.stdout.decode('utf-8', 'replace').strip()


def _changed(repo, old, new):
    """The paths a diff from `old` to `new` touches, renames as their two paths."""
    return set(_git_out(repo, 'diff', '--name-only', '--no-renames', old, new).splitlines())


def _push_state(repo, branch, target=None):
    """The outgoing change if the worktree were pushed to origin's `branch`: the published tip (`base`), HEAD, the
    tree it would commit with everything added (`tree`, untracked files included), whether anything is uncommitted,
    whether it rewrites history (HEAD doesn't contain the published tip), the outgoing commits, and the stat and diff
    of the change. With the PR's `target` branch, outgoing commits already in the target aren't listed but counted
    (`merged`); when there are any, as when the push merges the target in, the stat and diff are against the
    target's merge base with HEAD (`since`), what the PR changes in the target, rather than from the published tip,
    and the paths the published PR changed against the target that the push no longer changes are listed
    (`dropped`). A rewrite must be committed first, so its commit can be pinned; otherwise ValueError."""
    refs = [f'+refs/heads/{branch}:refs/remotes/origin/{branch}'] + (
        [f'+refs/heads/{target}:refs/remotes/origin/{target}'] if target else [])
    _git_out(repo, 'fetch', '--quiet', 'origin', *refs)
    base = _git_out(repo, 'rev-parse', f'refs/remotes/origin/{branch}^{{commit}}')
    head = _git_out(repo, 'rev-parse', 'HEAD^{commit}')
    rewrite = bool(subprocess.run(['git', '-C', str(repo), 'merge-base', '--is-ancestor', base, head],
                                  capture_output=True, check=False).returncode)
    if rewrite and _git_out(repo, 'status', '--porcelain'):
        raise ValueError(f'HEAD {head[:10]} rewrites the published history; commit the whole rewrite before '
                         'reviewing it')
    import tempfile  # pylint: disable=import-outside-toplevel
    with tempfile.TemporaryDirectory() as folder:
        index = {**os.environ, 'GIT_INDEX_FILE': str(Path(folder) / 'index')}
        # A copy of the worktree's own index keeps git's file stat cache, so `add --all` hashes only what changed;
        # a fresh index from HEAD rehashes every file, minutes in a large checkout. The copy keeps the index's
        # timestamp, which git compares file times with to rehash an edit made in the same clock tick as the index.
        live = Path(_git_out(repo, 'rev-parse', '--git-path', 'index'))
        live = live if live.is_absolute() else Path(repo) / live
        if live.is_file():
            shutil.copy2(live, index['GIT_INDEX_FILE'])
        else:
            _git_out(repo, 'read-tree', 'HEAD', env=index)
        _git_out(repo, 'add', '--all', env=index)
        tree = _git_out(repo, 'write-tree', env=index)
    onto = _git_out(repo, 'rev-parse', f'refs/remotes/origin/{target}^{{commit}}') if target else None
    commits = _git_out(repo, 'log', '--format=%h %s', f'{base}..{head}', *([f'^{onto}'] if onto else [])).splitlines()
    merged = int(_git_out(repo, 'rev-list', '--count', f'{base}..{head}')) - len(commits) if onto else 0
    since = _git_out(repo, 'merge-base', onto, head) if merged else base
    # A diff from the target shows a change the published PR made and this push undoes only by its absence.
    dropped = sorted(_changed(repo, _git_out(repo, 'merge-base', onto, base), base) - _changed(repo, since, tree)
                     if merged else [])
    return {'base': base, 'head': head, 'tree': tree, 'rewrite': rewrite,
            'dirty': bool(_git_out(repo, 'status', '--porcelain')),
            'commits': commits, 'merged': merged, 'target': target, 'since': since, 'dropped': dropped,
            'stat': _git_out(repo, 'diff', '--stat', since, tree),
            'diff': _git_out(repo, 'diff', '--no-ext-diff', '--binary', since, tree, binary=True).decode(
                'utf-8', 'replace')}


def _push_pin(state):
    """The pin a reviewer approves: `<published tip>..<tree>`, or for a rewrite `<published tip>..<commit>:<tree>`,
    so a fast-forward approval can never authorize replacing published history."""
    if state['rewrite']:
        return f"{state['base']}..{state['head']}:{state['tree']}"
    return f"{state['base']}..{state['tree']}"


def _parse_pin(pin):
    """(base, rewritten commit or None, tree) from a pin, or None when it isn't one."""
    match = re.fullmatch(r'([0-9a-f]{40})\.\.(?:([0-9a-f]{40}):)?([0-9a-f]{40})', pin or '')
    return match.groups() if match else None


def _push_problem(repo, branch, pin):
    """Why HEAD may not be pushed under an approved `pin` (see `_push_pin`), or None."""
    parsed = _parse_pin(pin)
    if not parsed:
        return 'the pin must be the one dev pr push-review printed: <base>..<tree>, or <base>..<commit>:<tree>'
    base, commit, tree = parsed
    try:
        if _git_out(repo, 'status', '--porcelain'):
            return 'the worktree has uncommitted changes; commit exactly the reviewed change first'
        state = _push_state(repo, branch)
    except ValueError as error:
        return str(error)
    if state['base'] != base:
        return f"the published branch moved to {state['base'][:10]} since the review at {base[:10]}; review again"
    if state['tree'] != tree:
        return f"HEAD's tree {state['tree'][:10]} differs from the approved {tree[:10]}; review again"
    if state['rewrite'] and not commit:
        return ('HEAD rewrites the published history, which this fast-forward approval does not cover; review the '
                'rewrite')
    if commit and state['head'] != commit:
        return f"HEAD {state['head'][:10]} is not the approved rewrite {commit[:10]}; review again"
    return None


def _push_command(branch, pin):
    """The git push arguments for an approved pin: a normal push, or for a rewrite pin a push leased on the
    reviewed published tip, so it replaces history only if the branch is still where the review saw it."""
    base, commit, _ = _parse_pin(pin)
    lease = [f'--force-with-lease=refs/heads/{branch}:{base}'] if commit else []
    return ['push', *lease, 'origin', f'HEAD:refs/heads/{branch}']


def _change_id(repo, target, tip):
    """The patch-id of `tip`'s own change against `target`, from their merge base, byte for byte. Without context
    lines, so a target edit beside the change, the usual cause of a conflict, doesn't count as changing it."""
    diff = _git_out(repo, 'diff', '-U0', '--binary', '--no-ext-diff', f'{target}...{tip}', binary=True)
    ids = subprocess.run(['git', '-C', str(repo), 'patch-id', '--verbatim'], input=diff, capture_output=True,
                         check=True).stdout.split()
    return ids[0] if ids else b''


def _merges_problem(repo, base, tip, onto, target):
    """Why `tip` isn't `base` plus merges only, each of a commit of `target` (whose tip is `onto`), leaving the PR's own
    change against the target (`_change_id`) what it was at `base`, or None: what a conflict fix pushes."""
    chain = [line.split() for line in _git_out(repo, 'rev-list', '--first-parent', '--parents',
                                               f'{base}..{tip}').splitlines()]
    if not chain:
        return f'nothing to push: HEAD is the published tip {base[:10]}'
    if chain[-1][1:2] != [base]:
        return f'HEAD does not build on the published tip {base[:10]}'
    for commit, *parents in chain:
        if len(parents) != 2 or subprocess.run(['git', '-C', str(repo), 'merge-base', '--is-ancestor', parents[1],
                                                onto], capture_output=True, check=False).returncode:
            return f'{commit[:10]} is not a merge of {target}; push it through a review'
    if _change_id(repo, onto, tip) != _change_id(repo, onto, base):
        return f"the merge changes the PR's own change against {target}; push it through a review"
    return None


def _conflict_fix_problem(repo, branch, target_ref):
    """Why HEAD isn't a conflict fix, which needs no review, or None. A conflict fix fast-forwards the published tip
    with merges only, each merging a commit of the PR's target, and leaves the PR's own change against the target
    (`_change_id`) what it was at the published tip (`_merges_problem`)."""
    target = target_ref.removeprefix('refs/heads/')
    try:
        if _git_out(repo, 'status', '--porcelain'):
            return 'the worktree has uncommitted changes'
        _git_out(repo, 'fetch', '--quiet', 'origin', f'+refs/heads/{branch}:refs/remotes/origin/{branch}',
                 f'+refs/heads/{target}:refs/remotes/origin/{target}')
        base = _git_out(repo, 'rev-parse', f'refs/remotes/origin/{branch}^{{commit}}')
        onto = _git_out(repo, 'rev-parse', f'refs/remotes/origin/{target}^{{commit}}')
        return _merges_problem(repo, base, 'HEAD', onto, target)
    except (ValueError, subprocess.CalledProcessError) as error:
        return str(error)


def _unchanged_since(org, project, repo_name, pr):
    """same(pin): whether the PR's head is the commit `pin` names plus merges of its target only, leaving its own
    change what it was there (`_merges_problem`), from the PR's local clone (`_find_local_repo_path`) after fetching
    its source and target branches once; False when it can't tell. For `dev pr ready`'s coverage rows."""
    repo = _find_local_repo_path(org, project, repo_name)
    branch, target = (pr.get(key, '').removeprefix('refs/heads/') for key in ('sourceRefName', 'targetRefName'))
    head = (pr.get('lastMergeSourceCommit') or {}).get('commitId', '')
    answers, fetched = {}, []

    def same(pin):
        if pin not in answers:
            try:
                if not fetched:
                    fetched.append(_git_out(repo, 'fetch', '--quiet', 'origin',
                                            f'+refs/heads/{branch}:refs/remotes/origin/{branch}',
                                            f'+refs/heads/{target}:refs/remotes/origin/{target}'))
                base = _git_out(repo, 'rev-parse', '--verify', '--quiet', f'{pin}^{{commit}}')
                onto = _git_out(repo, 'rev-parse', f'refs/remotes/origin/{target}^{{commit}}')
                answers[pin] = _merges_problem(repo, base, head, onto, target) is None
            except (ValueError, TypeError, subprocess.CalledProcessError):
                answers[pin] = False
        return answers[pin]
    return same if repo and branch and target and head else (lambda pin: False)


def _push_target(args):
    """(org, project, repo name, PR, worktree, source branch), after checking the worktree is on the PR's source
    branch and pushes to the PR's repository. Raises ValueError otherwise."""
    lookup = argparse.Namespace(id=args.id, resolved_pr=None)
    ctx = resolve_pr_context(lookup)
    pr = lookup.resolved_pr
    if not ctx or not isinstance(pr, dict):
        raise ValueError(f'cannot read PR {args.id}')
    org, project, name, branch = ctx[:4]
    repo = Path(args.repo or '.')
    remote = ado_client.parse_ado_remote(_git_out(repo, 'remote', 'get-url', 'origin'))
    if not remote or [part.casefold() for part in remote] != [part.casefold() for part in (org, project, name)]:
        raise ValueError(f"{repo} pushes to {'/'.join(remote) if remote else 'an unknown remote'}, not the PR's "
                         f'{org}/{project}/{name}')
    current = _git_out(repo, 'branch', '--show-current')
    if current != branch:
        raise ValueError(f"{repo} is on {current or 'a detached HEAD'}, not the PR's source branch {branch}")
    return org, project, name, pr, repo, branch


REWRITE_NOTE = (' It replaces the published history only through this pin, and only if the branch is still at the '
                'published tip above.')


def _push_review_markdown(pr_id, link, pr, name, state):
    pin = _push_pin(state)
    branches = ' → '.join(f"`{ref.removeprefix('refs/heads/')}`" for ref in (pr['sourceRefName'], pr['targetRefName']))
    merged = state.get('merged', 0)
    outgoing = bool(state['commits'] or merged)
    pending = (f"{len(state['commits'])} commit(s)"
               + (f", plus {merged} already in `{state['target']}`" if merged else '')
               + (', plus uncommitted changes' if state['dirty'] else '')
               if outgoing else 'uncommitted changes only')
    commit = (f"commit {state['head'][:10]}" if outgoing and not state['dirty']
              else 'commit after review (uncommitted changes)')
    if state['rewrite']:
        commit += ', rewrites history'
        tip = (f"`{state['base'][:10]}`, **rewrites history**: the published commits are replaced by the ones below, "
               'not added to')
    else:
        tip = f"`{state['base'][:10]}`, fast-forwards"
    scope = (f"against `{state['target']}`, from their merge base `{state['since'][:10]}`: what the PR changes in "
             f"`{state['target']}` once pushed" if merged else 'from the published tip')
    lines = [f"- [ ] {user.name()} approves: push to PR {pr_id}, pin {state['base'][:10]}.."
             f"{state['tree'][:10]}, {commit}",
             '', f'# Push review: PR {pr_id}', '', link, '', '| | |', '| --- | --- |',
             f'| Repository | {name}, {branches} |', f"| State | {'draft' if pr.get('isDraft') else 'published'} |",
             f'| Published tip | {tip} |', f'| Pushes | {pending} |',
             f"| Reviewed tree | `{state['tree'][:10]}` |", f'| Diff | {scope} |', '', '## Outgoing commits', '']
    lines += [f'- {commit}' for commit in state['commits']] or (
        [] if merged else ['None yet: commit the whole reviewed change.'])
    if merged:
        lines.append(f"- plus {merged} commit(s) already in `{state['target']}`, not listed")
    lines += ['', '## Inventory', '', '```text', state['stat'] or '(no changes)', '```', '']
    if state.get('dropped'):
        lines += ['## No longer changed', '',
                  f"Paths the published PR changed in `{state['target']}` that this push leaves as they are at the "
                  "merge base, so the diff below shows them only by their absence:", '',
                  *[f'- `{path}`' for path in state['dropped']], '']
    lines += ['## Diff', '',
              '````diff', state['diff'].rstrip('\n'), '````', '', '## Approve and push', '', f'Pin: `{pin}`', '',
              'After approval, commit exactly this change if any of it is uncommitted (`git add --all`), then:', '',
              '```text', f'dev pr push --id {pr_id} --pin {pin}', '```', '',
              'The push refuses if the published branch moved, the committed tree differs from this review, or the '
              'worktree is not clean.' + REWRITE_NOTE * state['rewrite']]
    return '\n'.join(lines) + '\n'


def cmd_pr_push_review(args):
    """Write the push-review document for a PR's outgoing change: link, base check, commits, inventory, diff, pin."""
    try:
        org, project, name, pr, repo, branch = _push_target(args)
        state = _push_state(repo, branch, (pr.get('targetRefName') or '').removeprefix('refs/heads/') or None)
    except ValueError as error:
        terminal.emit_error(f'Push review not written: {error}')
        return 1
    if not state['rewrite'] and state['tree'] == _git_out(repo, 'rev-parse', f"{state['base']}^{{tree}}"):
        terminal.emit_skip(f'Nothing to push: the worktree matches the published tip {state["base"][:10]}')
        return 0
    folder = (dev_config.load_config().get('pr') or {}).get('reviewDir')
    out = Path(args.out) if args.out else Path(expand_config_path(folder)) / f'{args.id}-push.md' if folder else None
    if out is None:
        terminal.emit_error('Push review not written: give --out, or set pr.reviewDir in dev_config.json')
        return 1
    url = (f'{ado_client.project_url(org, project)}/_git/'
           f'{ado_client.quoted(name)}/pullrequest/{args.id}')
    label = re.sub(r'([][])', r'\\\1', f"PR {args.id} {pr.get('title', '')}".rstrip())
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(_push_review_markdown(args.id, f'[{label}]({url})', pr, name, state), encoding='utf-8',
                   newline='\n')
    terminal.emit_ok(f'Wrote {out}')
    print(f'pin {_push_pin(state)}')
    return 0


def _push_hold(pr, branch, base):
    """Why the PR, read just before the push, no longer takes it, or None: it can't be read, it isn't active (an
    abandoned or completed PR), its source ref isn't `branch`, or its head isn't `base`, the tip the push builds on."""
    if not isinstance(pr, dict) or not pr.get('status'):
        return "the PR's state can't be read"
    if pr['status'] != 'active':
        return f"the PR is {pr['status']}"
    if pr.get('sourceRefName') != f'refs/heads/{branch}':
        return f"the PR's source is now {pr.get('sourceRefName') or 'unknown'}, not {branch}"
    head = (pr.get('lastMergeSourceCommit') or {}).get('commitId') or ''
    if head != base:
        return f"the PR's head is {head[:10] or 'unknown'}, not the reviewed {(base or 'unknown')[:10]}"
    return None


def _branch_tip(repo, branch):
    """The commit origin's `branch` reads now, or 'unknown'."""
    try:
        return (_git_out(repo, 'ls-remote', 'origin', f'refs/heads/{branch}').split() or ['unknown'])[0]
    except ValueError:
        return 'unknown'


def cmd_pr_push(args):  # pylint: disable=too-many-locals
    """Push HEAD to the PR's source branch only when it is exactly the approved review, or a conflict fix, and the PR,
    read again just before, is still active on that branch at the reviewed head; then report the branch's tip and the
    PR's own state apart, since a closed PR's head doesn't follow its branch. The second read narrows the race with a
    PR closed meanwhile; it can't close it."""
    try:
        org, project, name, pr, repo, branch = _push_target(args)
    except ValueError as error:
        terminal.emit_error(f'Not pushed: {error}')
        return 1
    problem = (_conflict_fix_problem(repo, branch, pr.get('targetRefName') or '') if args.conflict_fix
               else _push_problem(repo, branch, args.pin))
    if problem:
        terminal.emit_error(f'Not pushed: {problem}')
        return 1
    head = _git_out(repo, 'rev-parse', 'HEAD')
    base = (_git_out(repo, 'rev-parse', f'refs/remotes/origin/{branch}^{{commit}}') if args.conflict_fix
            else (_parse_pin(args.pin) or [None])[0])
    if hold := _push_hold(fetch_pr(org, project, name, args.id), branch, base):
        terminal.emit_error(f'Not pushed: {hold}; nothing was written')
        return 1
    command = ['push', 'origin', f'HEAD:refs/heads/{branch}'] if args.conflict_fix else _push_command(branch, args.pin)
    result = subprocess.run(['git', '-C', str(repo), *command], capture_output=True, text=True, check=False)
    if result.returncode:
        terminal.emit_error(f'Push failed: {result.stderr.strip()}')
        return 1
    tip, seen = _branch_tip(repo, branch), None
    for _ in range(12):
        pr = fetch_pr(org, project, name, args.id)
        seen = ((pr or {}).get('lastMergeSourceCommit') or {}).get('commitId')
        if isinstance(pr, dict) and pr.get('status') not in (None, 'active'):
            terminal.emit_error(f"Pushed {head[:10]}: branch {branch} reads {tip[:10]}. PR {args.id} is "
                                f"{pr['status']}, so its head stays {(seen or 'unknown')[:10]}")
            return 1
        if seen == head:
            terminal.emit_ok(f'Pushed {head[:10]}: branch {branch} reads {tip[:10]}, and PR {args.id} reads it back '
                             'as its head')
            project_id = (((pr or {}).get('repository') or {}).get('project') or {}).get('id')
            if missing := pr_presence(org, project_id, args.id, head) if project_id else "couldn't read the PR":
                page = _pr_page(org, project, name, args.id)
                terminal.emit_warn(f'Pushed; Proof of presence still needed ({missing}): {page}')
            return 0
        time.sleep(5)
    terminal.emit_warn(f"Pushed {head[:10]}: branch {branch} reads {tip[:10]}, but PR {args.id} still reads head "
                       f"{(seen or 'unknown')[:10]}")
    return 1


def _require_pr(args):
    """The (org, project, repo, pr_id) of the PR a command acts on, or None after reporting why."""
    ctx = resolve_pr_context(args)
    if not ctx:
        return None
    org, project, repo, _, pr_id, _, _ = ctx
    if not pr_id:
        terminal.emit_error("No active PR found for this branch")
        return None
    return org, project, repo, pr_id


def _read_description_source(path):
    """Read a PR description from ``path`` (``-`` means stdin).

    Returns the text on success, or ``None`` after printing an error.
    """
    if path == '-':
        return sys.stdin.read()
    try:
        return Path(path).read_text(encoding='utf-8')
    except OSError as e:
        terminal.emit_error(f"Failed to read {path}: {e}")
        return None


def _parse_bool_arg(value):
    """Parse a string into a boolean for argparse flags that accept ``--flag [true|false]``."""
    if isinstance(value, bool):
        return value
    if value is None:
        return True
    lv = str(value).strip().lower()
    if lv in ('true', 't', 'yes', 'y', '1'):
        return True
    if lv in ('false', 'f', 'no', 'n', '0'):
        return False
    raise argparse.ArgumentTypeError(
        f"expected a boolean value (true/false), got: {value!r}")


def _create_stacked_pr(args, ctx, description):
    """Create and verify an ADO PR with an explicit native base PR."""
    org, project, repo, branch, pr_id, _, _ = ctx
    base_id = args.base_pr
    if base_id <= 0:
        terminal.emit_error("--base-pr must be a positive PR ID")
        return 1
    parent = fetch_pr(org, project, repo, base_id, api_version=ADO_STACK_PR_API_VERSION)
    if not isinstance(parent, dict) or parent.get('status') not in ('active', 'completed'):
        terminal.emit_error(f"Base PR !{base_id} is unavailable or abandoned in this repository")
        return 1
    target = parent.get('targetRefName')
    if not isinstance(target, str) or not target.startswith('refs/heads/'):
        terminal.emit_error(f"Base PR !{base_id} has no valid target branch")
        return 1
    if pr_id:
        existing = fetch_pr(org, project, repo, pr_id, api_version=ADO_STACK_PR_API_VERSION)
        if (not existing or existing.get('basePullRequestId') != base_id
                or existing.get('targetRefName') != target):
            terminal.emit_error(f"PR !{pr_id} already exists without the requested native base !{base_id}; "
                                "existing PRs are not relinked or replaced automatically")
            return 1
        print(f"PR already exists: {ado_client.project_url(org, project)}/_git/{ado_client.quoted(repo)}"
              f"/pullrequest/{pr_id}")
        return 0

    title = args.title
    source = branch if branch.startswith('refs/heads/') else f'refs/heads/{branch}'
    is_draft = getattr(args, 'draft', True)
    body = {
        'sourceRefName': source,
        'targetRefName': target,
        'basePullRequestId': base_id,
        'title': title,
        'description': description,
        'isDraft': is_draft,
    }
    url = f'{ado_client.project_url(org, project)}/_apis/git/repositories/{ado_client.quoted(repo)}/pullrequests'
    created = ado_client.ado_post_json(
        f'{url}?supportsIterations=true&api-version={ADO_STACK_PR_API_VERSION}', body)
    if not isinstance(created, dict) or not created.get('pullRequestId'):
        terminal.emit_error("Failed to create native stacked PR; inspect existing PRs before retrying")
        return 1
    created_id = created['pullRequestId']
    pr_url = f'{ado_client.project_url(org, project)}/_git/{ado_client.quoted(repo)}/pullrequest/{created_id}'
    verified = fetch_pr(org, project, repo, created_id, api_version=ADO_STACK_PR_API_VERSION)
    expected = {
        'basePullRequestId': base_id, 'sourceRefName': source,
        'targetRefName': target, 'isDraft': is_draft,
    }
    if not isinstance(verified, dict) or any(verified.get(key) != value for key, value in expected.items()):
        terminal.emit_error(f"Created {pr_url}, but native stack verification failed; inspect it before retrying")
        return 1
    _remember_description(org, project, repo, created_id, description)
    print(f"Created {'draft' if is_draft else 'active'} native stacked PR: {pr_url} (base !{base_id})")
    return 0


def cmd_pr_stack(args):
    """Show the server-native ADO stack containing a pull request."""
    ctx = resolve_pr_context(args)
    if not ctx:
        return 1
    org, project, repo, _, pr_id, _, _ = ctx
    if not pr_id:
        terminal.emit_error("No active PR found; use --id to select a PR")
        return 1
    url = (f'{ado_client.project_url(org, project)}/_apis/git/repositories/{ado_client.quoted(repo)}'
           f'/pullrequests/{pr_id}/stack?api-version={ADO_STACK_API_VERSION}')
    stack = ado_client.ado_get_json(url)
    if (not isinstance(stack, dict) or not isinstance(stack.get('entries'), list)
            or not all(isinstance(entry, dict) and entry.get('pullRequestId') for entry in stack['entries'])
            or (stack['entries'] and not stack.get('stackId'))):
        terminal.emit_error(f"Failed to read the native ADO stack for PR !{pr_id}")
        return 1
    if getattr(args, 'json', False):
        print(json.dumps(stack, indent=2))
        return 0
    if not stack['entries']:
        print(f"PR !{pr_id} is not in a native ADO stack")
        return 0
    print(f"ADO PR stack {stack['stackId']}")
    for index, entry in enumerate(stack['entries'], 1):
        entry_id = entry['pullRequestId']
        state = 'draft' if entry.get('isDraft') else entry.get('status', 'unknown')
        print(f"{index}. {entry.get('title', '')} ({state}) - "
              f"{ado_client.project_url(org, project)}/_git/{ado_client.quoted(repo)}/pullrequest/{entry_id}")
    return 0


def _fix_squad_refusal(branch, over_cap, hold):
    """Why a new PR from `branch` must not open, or None. `hold(branch)`, the work join's `new_pr_hold` that the dev
    command passes in, says why fix-squad or unclassified work waits for the fix-squad cap; `over_cap`, a reason,
    opens it anyway and is printed for the session's log."""
    held = hold(branch) if hold else None
    if not held:
        return None
    origin, problem, until = held
    if over_cap and over_cap.strip():
        terminal.emit_warn(f"Opening over the fix-squad cap: {problem}. Reason given: {over_cap.strip()}")
        return None
    return (f"Not opening a new PR from {branch}: {origin}, and {problem}. {until} If this one can't wait, rerun "
            "with --over-cap \"<why>\".")

def cmd_pr_create(args, hold=None):
    """Create an ADO pull request from the current branch.

    Creates a draft PR by default. Pass ``--draft false`` to create as active. With ``hold`` (the work join's
    ``new_pr_hold``), a new PR for fix-squad or unclassified work waits while the fix-squad cap is reached, unless
    ``--over-cap`` gives the reason.
    """
    description = ''
    if args.description_file:
        description = _read_description_source(args.description_file)
        if description is None:
            return 1

    ctx = resolve_pr_context(args)
    if not ctx:
        return 1
    org, project, repo, branch, pr_id, az_cmd, git = ctx
    description = _with_ado_pr_mentions(description, org, project)
    if not args.title:
        _, args.title = git('log', '-1', '--format=%s')
    if public_names.refuse_teammate_names(args.title, description, branch) or _description_refused(description):
        return 1
    _title_warned(args.title)

    if not pr_id:
        refusal = _fix_squad_refusal(branch, getattr(args, 'over_cap', None), hold)
        if refusal:
            terminal.emit_error(refusal)
            return 1

    if getattr(args, 'base_pr', None) is not None:
        return _create_stacked_pr(args, ctx, description)

    if pr_id:
        pr_url = f'{ado_client.project_url(org, project)}/_git/pullrequest/{pr_id}'
        print(f"{terminal.Colors.YELLOW}[!]{terminal.Colors.NC} PR already exists: !{pr_id} {pr_url}")
        return 0

    rc, default_branch = git('rev-parse', '--abbrev-ref', 'origin/HEAD')
    if rc != 0 or not default_branch:
        default_branch = 'origin/master'
    target = default_branch.replace('origin/', '', 1)

    title = args.title

    is_draft = getattr(args, 'draft', True)
    cmd = [
        az_cmd, 'repos', 'pr', 'create',
        '--org', ado_client.project_url(org),
        '--project', project,
        '--repository', repo,
        '--source-branch', branch,
        '--target-branch', target,
        '--title', title,
        '--draft', 'true' if is_draft else 'false',
        '--output', 'table',
    ]
    label = 'draft' if is_draft else 'active'
    print(f"{terminal.Colors.CYAN}[>]{terminal.Colors.NC} Creating {label} PR: {branch} → {target}")
    with _description_as_file_arg(description) as desc_arg:
        if desc_arg:
            cmd += desc_arg
        returncode = subprocess.run(cmd).returncode
    if returncode == 0:
        created = resolve_pr_context(args)
        if created and created[4]:
            _remember_description(org, project, repo, created[4], description, title)
    return returncode


def _print_pr_description(org, project, repo, pr_id):
    """Fetch and print the current PR description."""
    pr = fetch_pr(org, project, repo, pr_id)
    if not pr:
        terminal.emit_error(f"Failed to fetch PR !{pr_id}")
        return 1
    desc = pr.get('description', '')
    if desc:
        print(desc)
    else:
        print(f"{terminal.Colors.YELLOW}[!]{terminal.Colors.NC} PR !{pr_id} has no description")
    return 0


def _own_policy_run(org, project, repo, pr_id, pr=None):
    """`own_run(build_id)` for `pr_descriptions.problems`: whether a build is one of the PR's own policy runs, from
    its policy evaluations or the build's pull-request trigger on the PR's merge ref; None when it can't be read. The
    PR is read only when a `Test run:` line asks."""
    builds = None

    def own(build_id):
        nonlocal builds, pr
        try:
            if builds is None:
                pr = pr if isinstance(pr, dict) else fetch_pr(org, project, repo, pr_id)
                project_id = pr['repository']['project']['id']
                builds = {(item.get('context') or {}).get('buildId')
                          for item in pr_policies.fetch_pr_policy_evaluations(org, project_id, pr_id)}
            if build_id in builds:
                return True
            build = ado_client.ado_request('GET', f'{ado_client.project_url(org, project)}/_apis/build/builds/'
                                                  f'{build_id}?api-version={ado_client.ADO_API_VERSION}')
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return (isinstance(build, dict) and build.get('reason') == 'pullRequest'
                and build.get('sourceBranch') == f'refs/pull/{pr_id}/merge')
    return own


def _description_refused(description, own_run=None, names=False):
    """Print the description's rule problems (`pr_descriptions.problems`, and with `names` the teammate-names guard)
    and return True when one of them refuses it."""
    from dev_cli.dev.pr import descriptions  # pylint: disable=import-outside-toplevel
    refusals, warnings = descriptions.problems(description, own_run)
    if names and (found := public_names.named_teammates(description, public_names.teammate_names())):
        refusals.append(f"it names teammates ({', '.join(found)})")
    for warning in warnings:
        print(f"{terminal.Colors.YELLOW}[!]{terminal.Colors.NC} Description: {warning}")
    for refusal in refusals:
        terminal.emit_error(f"Description: {refusal}")
    return bool(refusals)


def _title_warned(title):
    """Print the title's warnings (`pr_descriptions.title_warnings`); a title is never refused."""
    from dev_cli.dev.pr import descriptions  # pylint: disable=import-outside-toplevel
    for warning in descriptions.title_warnings(title):
        print(f"{terminal.Colors.YELLOW}[!]{terminal.Colors.NC} Title: {warning}")


def _remember_pending(org, pr_id, description, title=None):
    """Record the description (and title) about to be written, so the team's check counts it as the tooling's own
    while the write is in flight."""
    from dev_cli.dev.pr import descriptions  # pylint: disable=import-outside-toplevel
    try:
        descriptions.remember(org, pr_id, description, pending=True, title=title)
    except (OSError, ValueError) as error:
        print(f"{terminal.Colors.YELLOW}[!]{terminal.Colors.NC} Could not record the description about to be written: "
              f"{error}")


def _remember_description(org, project, repo, pr_id, written, title=None):  # pylint: disable=too-many-arguments
    """Record the PR's description and title after the tooling wrote one, as ADO stored them when they can be read
    back, so the team's check can tell a later edit made outside the tooling. Returns the PR read back, or None."""
    from dev_cli.dev.pr import descriptions  # pylint: disable=import-outside-toplevel
    pr = fetch_pr(org, project, repo, pr_id)
    read = isinstance(pr, dict)
    try:
        descriptions.remember(org, pr_id, (pr.get('description') or '') if read else written,
                              title=pr.get('title') if read else title)
    except (OSError, ValueError) as error:
        print(f"{terminal.Colors.YELLOW}[!]{terminal.Colors.NC} Could not record the description written to !{pr_id}: "
              f"{error}")
    return pr if isinstance(pr, dict) else None


def _record_reviewed(org, project, repo, pr_id, prints):  # pylint: disable=too-many-arguments
    """Record the live description and title a reviewer reviewed after an edit outside the tooling, each named by
    the start of its fingerprint as the team's check prints it, as the tooling's own, so the check flags only later
    edits. Refuses, recording nothing, when one matches neither: the text changed after the review."""
    from dev_cli.dev.pr import descriptions  # pylint: disable=import-outside-toplevel
    pr = fetch_pr(org, project, repo, pr_id)
    if not isinstance(pr, dict):
        terminal.emit_error(f"Failed to fetch PR !{pr_id}")
        return 1
    live = {'description': pr.get('description') or '', 'title': pr.get('title') or ''}
    named = {part: descriptions.fingerprint(text) for part, text in live.items()}
    prints = [value.lower() for value in prints]
    stale = [value for value in prints if len(value) < 8 or not any(full.startswith(value) for full in named.values())]
    if stale:
        terminal.emit_error(f"!{pr_id}: {', '.join(stale)} matches neither its live description nor its title, so it "
                            'changed after the review; review the live text again')
        return 1
    chosen = {part: live[part] for part, full in named.items() if any(full.startswith(value) for value in prints)}
    try:
        descriptions.reviewed(org, pr_id, **chosen)
    except (OSError, ValueError) as error:
        terminal.emit_error(f"Could not record the reviewed text of !{pr_id}: {error}")
        return 1
    print(f"{terminal.Colors.GREEN}[OK]{terminal.Colors.NC} Recorded the reviewed {' and '.join(chosen)} of !{pr_id}; "
          "the team's "
          'check flags only later edits')
    return 0


def cmd_pr_desc(args):
    """Show, check, or update the description of an existing PR."""
    target = _require_pr(args)
    if not target:
        return 1
    org, project, repo, pr_id = target
    description = '\n'.join(args.description or [])

    if getattr(args, 'reviewed', None):
        return _record_reviewed(org, project, repo, pr_id, args.reviewed)

    if getattr(args, 'check', False):
        pr = fetch_pr(org, project, repo, pr_id)
        if not isinstance(pr, dict):
            terminal.emit_error(f"Failed to fetch PR !{pr_id}")
            return 1
        text = _ado_pr_mentions(description, org, project)[0] if description else pr.get('description') or ''
        _title_warned(getattr(args, 'title', None) or pr.get('title') or '')
        _roll_warned(target, text, pr)
        if _description_refused(text, _own_policy_run(org, project, repo, pr_id, pr), names=True):
            return 1
        print(f"{terminal.Colors.GREEN}[OK]{terminal.Colors.NC} Description of !{pr_id} follows the checked rules")
        return 0

    title = getattr(args, 'title', None)
    if not description and not title:
        return _print_pr_description(org, project, repo, pr_id)

    if description:
        description = _with_ado_pr_mentions(description, org, project)
    if public_names.refuse_teammate_names(description, title or ''):
        return 1
    if description and _description_refused(description, _own_policy_run(org, project, repo, pr_id)):
        return 1
    if title:
        _title_warned(title)
    if description:
        _roll_warned(target, description)
    current = description or (fetch_pr(org, project, repo, pr_id) or {}).get('description') or ''
    _remember_pending(org, pr_id, current, title)
    az_cmd = shutil.which('az') or 'az'
    with _description_as_file_arg(description) as desc_arg:
        result = subprocess.run([
            az_cmd, 'repos', 'pr', 'update',
            '--org', ado_client.project_url(org),
            '--id', str(pr_id),
            *(desc_arg if description else []),
            *(['--title', title] if title else []),
            '--output', 'none',
        ])
    if result.returncode != 0:
        return result.returncode

    _remember_description(org, project, repo, pr_id, current, title)
    return _print_pr_description(org, project, repo, pr_id)


_ADO_PR_URL = re.compile(
    r'https://(?:[^/@\s]+@)?(?:dev\.azure\.com/(?P<org>[^/\s]+)|(?P<vs_org>[^./\s]+)\.visualstudio\.com'
    r'(?:/DefaultCollection)?)/(?P<project>[^/\s]+)/_git/(?:[^/\s]+/)?pullrequest/(?P<id>\d+)/?',
    re.IGNORECASE)


_MARKDOWN_CODE = re.compile(r'(```.*?```|`[^`\n]*`)', re.DOTALL)


_LINK = re.compile(r'\[(?P<label>[^\]\n]*)\]\(\s*(?P<target>https://[^\s)]+)\s*\)'
                   r'|<(?P<auto>https://[^\s>]+)>'
                   r'|(?<!=["\'])(?P<bare>https://[^\s<>()\[\]`"\']+)')


def _ado_pr_mentions(text, org, project):
    """Rewrite links to PRs in ``org``/``project`` as ADO's native ``!<id>`` mention.

    Only a plain PR page link is rewritten; deep links (a query, fragment, or deeper path such as
    ``?_a=files&path=...``), other projects, HTML attribute values, inline code, and fenced code blocks
    are left as written.
    Returns ``(text, count)``.
    """
    count = 0

    def pr_id(url):
        m = _ADO_PR_URL.fullmatch(url)
        if not m:
            return None
        same_org = (m['org'] or m['vs_org']).lower() == org.lower()
        same_project = urllib.parse.unquote(m['project']).lower() == urllib.parse.unquote(project).lower()
        return m['id'] if same_org and same_project else None

    def mention(match):
        nonlocal count
        url = match['target'] or match['auto'] or match['bare']
        trail = ''
        if match['bare']:
            trail = url[len(url.rstrip('.,;:!?')):]
            url = url[:len(url) - len(trail)]
        number = pr_id(url)
        if number is None:
            return match[0]
        count += 1
        label = (match['label'] or '').strip()
        if label and not re.search(rf'(?<!\d){number}(?!\d)', label):
            return f'{label} (!{number})'
        return f'!{number}{trail}'

    parts = _MARKDOWN_CODE.split(text)
    parts[::2] = [_LINK.sub(mention, part) for part in parts[::2]]
    return ''.join(parts), count


def _with_ado_pr_mentions(description, org, project):
    """Apply ``_ado_pr_mentions`` and say how many links it rewrote."""
    description, count = _ado_pr_mentions(description, org, project)
    if count:
        print(f"{terminal.Colors.CYAN}[i]{terminal.Colors.NC} Rewrote {count} PR link(s) as !<id> mentions")
    return description


@contextmanager
def _description_as_file_arg(description):
    """Yield ``['--description', '@<tmpfile>']`` with ``description`` written
    to a tmp file, cleaning up on exit. Yields ``[]`` if description is empty.

    ``az repos pr update/create --description "<string>"`` drops newlines when
    the string is passed inline through subprocess on Windows. Azure CLI's
    ``@<file>`` argument-from-file syntax sidesteps that — the file content is
    read as-is, preserving newlines.
    """
    if not description:
        yield []
        return
    import tempfile
    tf = tempfile.NamedTemporaryFile(
        mode='wb', suffix='.md', delete=False)
    try:
        tf.write(description.encode('utf-8'))
        tf.close()
        yield ['--description', f'@{tf.name}']
    finally:
        try:
            os.unlink(tf.name)
        except OSError:
            pass


def cmd_pr_diff(args):
    """Show the PR diff as ADO would — merge-base diff against target branch."""
    ctx = resolve_pr_context(args)
    if not ctx:
        return 1
    org, project, repo, branch, pr_id, _az_cmd, git_fn = ctx

    repo_path = getattr(args, 'repo', None) or '.'

    # When --id is used without --repo, resolve the local clone from config
    if git_fn is None and not getattr(args, 'repo', None):
        repo_path = _find_local_repo_path(org, project, repo) or repo_path

    # Determine target branch from PR API or fall back to default
    target = None
    if pr_id:
        # Reuse the PR object already fetched by _resolve_pr_context when present.
        pr_data = getattr(args, 'resolved_pr', None) or fetch_pr(org, project, repo, pr_id)
        if pr_data:
            target = pr_data.get('targetRefName', '').replace('refs/heads/', '')

    if not target:
        rc, default_branch = _read_pr_git(repo_path, 'rev-parse', '--abbrev-ref', 'origin/HEAD')
        if rc != 0 or not default_branch:
            default_branch = 'origin/master'
        target = default_branch.replace('origin/', '', 1)

    # When resolved via --id (no local git helper), diff remote refs;
    # otherwise diff HEAD against the target (includes unpushed commits).
    use_head = git_fn is not None
    fetch_refs = [target]
    if not use_head:
        fetch_refs.append(branch)

    ref_names = ', '.join(f'origin/{r}' for r in fetch_refs)
    print(f"{terminal.Colors.CYAN}[>]{terminal.Colors.NC} Fetching {ref_names}...")
    for ref in fetch_refs:
        subprocess.run(['git', '-C', repo_path, 'fetch', 'origin', ref],
                       capture_output=True)

    source_ref = 'HEAD' if use_head else f'origin/{branch}'
    extra = args.diff_args or []
    if extra and extra[0] == '--':
        extra = extra[1:]
    if getattr(args, 'stat', False):
        extra.append('--stat')
    if getattr(args, 'name_only', False):
        extra.append('--name-only')

    print(f"{terminal.Colors.CYAN}[>]{terminal.Colors.NC} {branch} vs origin/{target} (merge-base)")
    diff_cmd = ['git', '-C', repo_path, 'diff',
                f'origin/{target}...{source_ref}'] + extra
    return subprocess.run(diff_cmd).returncode


def _post_pr_comment(org, project, repo, pr_id, args, message):
    """Post a PR comment (reply or new thread), optionally resolving the thread.

    Returns process exit code.
    """
    reply_to = getattr(args, 'reply', None)
    file_path = getattr(args, 'file', None)
    line = getattr(args, 'line', None)
    resolve = getattr(args, 'resolve', False)

    if reply_to and (file_path or line):
        terminal.emit_error("--reply cannot be combined with --file/--line")
        return 1
    if line and not file_path:
        terminal.emit_error("--line requires --file")
        return 1
    if resolve and not reply_to and not message:
        terminal.emit_error("--resolve requires a message or --reply <threadId>")
        return 1
    if public_names.refuse_teammate_names(message):
        return 1

    if message:
        content = _apply_bot_prefix(message)
        if reply_to:
            parent = getattr(args, 'parent', 1) or 1
            result = _post_pr_thread_reply(org, project, repo, pr_id, reply_to, parent, content)
            if not result:
                msg = f"Failed to reply to thread {reply_to} on PR !{pr_id}"
                terminal.emit_error(f"{msg}")
                return 1
            print(f"{terminal.Colors.GREEN}[+]{terminal.Colors.NC} Replied to thread {reply_to} on PR !{pr_id} "
                  f"{terminal.Colors.GREY}(comment #{result.get('id')}){terminal.Colors.NC}")
        else:
            result = _post_pr_thread_new(org, project, repo, pr_id, content, file_path, line)
            if not result:
                terminal.emit_error(f"Failed to create thread on PR !{pr_id}")
                return 1
            loc = f"{file_path}:{line}" if (file_path and line) else (file_path or '(PR-level)')
            print(f"{terminal.Colors.GREEN}[+]{terminal.Colors.NC} Created thread {result.get('id')} on PR !{pr_id} "
                  f"{terminal.Colors.GREY}({loc}){terminal.Colors.NC}")
            reply_to = result.get('id')

    if resolve:
        if not _set_pr_thread_status(org, project, repo, pr_id, reply_to, 'fixed'):
            terminal.emit_error(f"Failed to resolve thread {reply_to} on PR !{pr_id}")
            return 1
        print(f"{terminal.Colors.GREEN}[+]{terminal.Colors.NC} Resolved thread {reply_to} on PR !{pr_id} "
              f"{terminal.Colors.GREY}(status: fixed){terminal.Colors.NC}")
    return 0


PR_RESOLVED_THREAD_STATUSES = {'fixed', 'wontFix', 'closed', 'byDesign'}


PR_COMMENT_HISTORY_LIMIT = 1000


def _visible_pr_comment_threads(threads, active_only=False):
    for thread in threads:
        if thread.get('isDeleted') or 'CodeReviewThreadType' in (thread.get('properties') or {}):
            continue
        if active_only and thread.get('status') in PR_RESOLVED_THREAD_STATUSES:
            continue
        comments = [comment for comment in (thread.get('comments') or [])
                    if not comment.get('isDeleted')]
        if comments:
            yield thread, comments


def _pr_comment_hash(thread, comment):
    payload = {
        'thread': {key: value for key, value in thread.items() if key != 'comments'},
        'comment': comment,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _pr_thread_anchor(thread):
    """Return ``(filePath, line)`` for a file-anchored thread, or ``(None, None)`` for a PR-level one."""
    context = thread.get('threadContext') or {}
    file_path = context.get('filePath')
    if not file_path:
        return None, None
    anchor = context.get('rightFileStart') or context.get('leftFileStart') or {}
    return file_path, anchor.get('line')


def _pr_comment_threads_json(threads, active_only):
    """Visible review threads as JSON rows; each comment's ``hash`` matches ``--hash``."""
    rows = []
    for thread, comments in _visible_pr_comment_threads(threads, active_only):
        file_path, line = _pr_thread_anchor(thread)
        status = thread.get('status') or 'open'
        rows.append({
            'id': thread.get('id'),
            'status': status,
            'resolved': status in PR_RESOLVED_THREAD_STATUSES,
            'file': file_path,
            'line': line,
            'comments': [{
                'id': comment.get('id'),
                'parentId': comment.get('parentCommentId') or None,
                'author': (comment.get('author') or {}).get('displayName'),
                'published': comment.get('publishedDate'),
                'type': comment.get('commentType', 'text'),
                'content': comment.get('content') or '',
                'hash': _pr_comment_hash(thread, comment),
            } for comment in comments],
        })
    return rows


def _pr_comment_hash_rows(threads):
    hashes = []
    for thread, comments in _visible_pr_comment_threads(threads, active_only=True):
        if thread.get('id') is None or any(comment.get('id') is None for comment in comments):
            raise ValueError("Cannot hash PR comments without thread and comment IDs")
        hashes.extend((thread['id'], comment['id'], _pr_comment_hash(thread, comment))
                      for comment in comments)
    return sorted(hashes)


def _pr_comment_history_path(ctx):
    identity = json.dumps([*ctx[:3], ctx[4]], separators=(',', ':'))
    key = hashlib.sha256(identity.encode('utf-8')).hexdigest()
    return dev_config.DEV_TEMP_DIR / 'pr-comment-history' / f'{key}.json'


@contextmanager
def _lock_pr_comment_history(path):
    with path.with_suffix('.lock').open('a+b') as stream:
        if sys.platform == 'win32':
            try:
                import msvcrt
            except ImportError as error:
                raise OSError("Windows file locking is unavailable") from error
            if stream.tell() == 0:
                stream.write(b'\0')
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            try:
                import fcntl
            except ImportError as error:
                raise OSError("POSIX file locking is unavailable") from error
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if sys.platform == 'win32':
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _read_pr_comment_history(path):
    if not path.exists():
        return []
    snapshots = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(snapshots, list) or any(
            not isinstance(snapshot, dict)
            or not isinstance(snapshot.get('timestamp'), str)
            or not isinstance(snapshot.get('commit'), str)
            or not isinstance(snapshot.get('hashes'), dict)
            for snapshot in snapshots):
        raise ValueError(f"Invalid comment history: {path.name}")
    return snapshots


def _record_pr_comment_snapshot(ctx, args, hashes):
    import tempfile

    org, project, repo, _, pr_id, _, _ = ctx
    pr = getattr(args, 'resolved_pr', None) or fetch_pr(org, project, repo, pr_id)
    commit = ((pr or {}).get('lastMergeSourceCommit') or {}).get('commitId')
    if not commit:
        raise ValueError("Failed to read the PR source commit for comment history")
    timestamp = datetime.now(timezone.utc)
    snapshot = {
        'timestamp': timestamp.isoformat(),
        'commit': commit,
        'sessionId': os.environ.get('COPILOT_AGENT_SESSION_ID') or None,
        'hashes': {f'{thread_id}/{comment_id}': digest for thread_id, comment_id, digest in hashes},
    }
    path = _pr_comment_history_path(ctx)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _lock_pr_comment_history(path):
        snapshots = [*_read_pr_comment_history(path), snapshot][-PR_COMMENT_HISTORY_LIMIT:]
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                    mode='w', encoding='utf-8', dir=path.parent, delete=False, suffix='.tmp') as stream:
                temporary = Path(stream.name)
                json.dump(snapshots, stream, sort_keys=True)
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def _show_pr_comment_history(ctx, last):
    path = _pr_comment_history_path(ctx)
    snapshots = []
    if path.parent.exists():
        with _lock_pr_comment_history(path):
            snapshots = list(reversed(_read_pr_comment_history(path)[-last:]))
    if not snapshots:
        print(f"No saved comment reads for PR !{ctx[4]}.")
    for snapshot in snapshots:
        print(f"{snapshot['timestamp']} commit {snapshot['commit']}"
              f" session {snapshot.get('sessionId') or '-'}")
        for key, digest in sorted(snapshot['hashes'].items()):
            print(f"  {key} {digest}")
        if not snapshot['hashes']:
            print("  (no unresolved comments)")


def cmd_pr_comments(args):
    """List or post comment threads on the PR.

    With no message, lists comment threads (active and resolved) from humans and
    bots. Pass ``--active`` to list only active (unresolved) threads. ADO
    system-activity threads (e.g. "ref was updated" push notices,
    vote/policy/status-change and "published the PR" notices, identified by the
    CodeReviewThreadType property) are skipped so only real review comments are
    shown. Prints PR id, thread id, and comment ids so replies can be issued
    without further lookups.

    ``--hash`` prints only ``threadId/commentId sha256`` for live comments in
    unresolved threads. Hashes cover canonical comment JSON and parent thread
    metadata, so edits and context changes can be detected without reading bodies.
    Successful reads save up to 1,000 local snapshots with UTC time, PR source
    commit, and the inherited agent session ID. ``--history --last 10`` shows
    recent snapshots without fetching comments or recording another entry.

    ``--json`` prints the listed threads (honoring ``--active``) with thread id,
    status, file anchor, and comments carrying the same hash as ``--hash``.

    With ``--post`` and text, opens a new thread; with ``--reply <threadId>``,
    answers one. Text or posting options without either are an error, so a stray
    argument never posts. Every posted comment is stamped with the
    ``Code-review-bot:`` prefix. ``--parent`` selects the in-thread parent comment
    for a reply (default 1), and ``--file``/``--line`` anchor a new thread to a file.
    Without them, a new PR-level thread is created.

    Use ``--resolve`` to mark the thread ``fixed`` after posting: with
    ``--reply`` it resolves the replied-to thread (a message is optional), and
    without ``--reply`` it resolves the newly created thread.
    """
    hash_only = getattr(args, 'hash', False)
    as_json = getattr(args, 'json', False)
    history = getattr(args, 'history', False)
    last = getattr(args, 'last', None)
    post = getattr(args, 'post', False)
    message = '\n'.join(getattr(args, 'message', None) or []).strip()
    posting = (message or post or any(getattr(args, flag, None) for flag in ('reply', 'resolve', 'file', 'line'))
               or getattr(args, 'parent', 1) != 1)
    if (hash_only or as_json or history) and posting:
        terminal.emit_error("--hash, --json and --history cannot be combined with comment posting options")
        return 1
    # Posting is explicit so a stray argument can never become a PR comment.
    if posting and not (post or getattr(args, 'reply', None)):
        terminal.emit_error("Nothing posted: use --post to open a new thread or --reply THREAD_ID to answer one")
        return 1
    if post and getattr(args, 'reply', None):
        terminal.emit_error("--post opens a new thread; --reply answers an existing one")
        return 1
    if post and not message:
        terminal.emit_error("--post needs comment text")
        return 1
    if getattr(args, 'reply', None) and not message and not getattr(args, 'resolve', False):
        terminal.emit_error("--reply needs comment text or --resolve")
        return 1
    if hash_only and as_json:
        terminal.emit_error("--hash and --json are separate read modes")
        return 1
    if history and (hash_only or as_json or getattr(args, 'active', False)):
        terminal.emit_error("--history cannot be combined with other read modes")
        return 1
    if last is not None and (not history or last < 1):
        terminal.emit_error("--last requires --history and a positive count")
        return 1
    ctx = resolve_pr_context(args)
    if not ctx:
        return 1
    org, project, repo, _, pr_id, _, _ = ctx

    if not pr_id:
        terminal.emit_error("No active PR found for this branch")
        return 1

    if history:
        try:
            _show_pr_comment_history(ctx, 10 if last is None else last)
        except (OSError, ValueError) as error:
            terminal.emit_error(f"Cannot read comment history: {error}")
            return 1
        return 0

    if posting:
        return _post_pr_comment(org, project, repo, pr_id, args, message)

    threads = _fetch_pr_threads(org, project, repo, pr_id)
    if threads is None:
        terminal.emit_error(f"Failed to fetch threads for PR !{pr_id}")
        return 1

    try:
        hashes = _pr_comment_hash_rows(threads)
        _record_pr_comment_snapshot(ctx, args, hashes)
    except (OSError, ValueError) as error:
        terminal.emit_error(f"Cannot save comment snapshot: {error}")
        return 1
    if hash_only:
        for thread_id, comment_id, digest in hashes:
            print(f"{thread_id}/{comment_id} {digest}")
        return 0

    if as_json:
        print(json.dumps(_pr_comment_threads_json(threads, getattr(args, 'active', False)), indent=2))
        return 0

    print(f"{terminal.Colors.BLUE}PR !{pr_id}{terminal.Colors.NC} "
          f"{terminal.Colors.GREY}({org}/{project}/{repo}){terminal.Colors.NC}")
    print()

    active_only = getattr(args, 'active', False)
    printed = 0
    for thread, comments in _visible_pr_comment_threads(threads, active_only):
        status = thread.get('status') or 'open'

        file_path, line = _pr_thread_anchor(thread)
        if file_path:
            loc = f"{file_path}:{line}" if line else file_path
        else:
            loc = '(PR-level)'

        thread_id = thread.get('id')
        status_label = f"{status}, resolved" if status in PR_RESOLVED_THREAD_STATUSES else status
        print(f"{terminal.Colors.CYAN}[>]{terminal.Colors.NC} {loc}  "
              f"{terminal.Colors.GREY}thread {thread_id} ({status_label}){terminal.Colors.NC}")
        for comment in comments:
            comment_id = comment.get('id')
            author = (comment.get('author') or {}).get('displayName', 'unknown')
            published = (comment.get('publishedDate') or '')[:19]
            content = (comment.get('content') or '').rstrip()
            parent_id = comment.get('parentCommentId')
            ctype = comment.get('commentType', 'text')
            tags = []
            if parent_id:
                tags.append(f"reply to #{parent_id}")
            if ctype and ctype != 'text':
                tags.append(ctype)
            tag_str = f" {terminal.Colors.GREY}({', '.join(tags)}){terminal.Colors.NC}" if tags else ''
            print(f"  {terminal.Colors.YELLOW}#{comment_id}{terminal.Colors.NC} "
                  f"{terminal.Colors.GREEN}{author}{terminal.Colors.NC} "
                  f"{terminal.Colors.GREY}{published}{terminal.Colors.NC}{tag_str}")
            for line in content.split('\n'):
                print(f"    {line}")
        print()
        printed += 1

    if printed == 0:
        if active_only:
            print(f"{terminal.Colors.YELLOW}[!]{terminal.Colors.NC} PR !{pr_id} has no active (unresolved) comment "
                  "threads")
        else:
            print(f"{terminal.Colors.YELLOW}[!]{terminal.Colors.NC} PR !{pr_id} has no human or bot comment threads")

    return 0


# The parser `register` adds, for `run`.
_PARSERS = {}


def register(subparsers):
    """Add `dev pr` and its subcommands to the `dev` parser, as `dev -h` lists them."""
    pr_parser = subparsers.add_parser('pr', help='Pull request operations')
    pr_sub = pr_parser.add_subparsers(dest='pr_command')

    pr_list_p = pr_sub.add_parser('list', help='List your active PRs across an Azure DevOps project')
    pr_list_p.add_argument('--project', metavar='ORG/PROJECT',
                           help="ADO project (default: this repository's origin, else the only configured one)")
    pr_list_p.add_argument('--json', action='store_true', help='Print JSON')

    pr_create_p = pr_sub.add_parser('create', help='Create a PR (draft by default) from the current branch')
    pr_create_p.add_argument('--title', '-t', help='PR title (defaults to last commit message)')
    pr_create_p.add_argument('--description-file', '-d',
                             help='Path to a file containing the PR description (use "-" for stdin)')
    pr_create_p.add_argument('--repo', '-r', help='Path to git repository (default: current directory)')
    pr_create_p.add_argument('--branch', '-b', help='Source branch (default: current branch)')
    pr_create_p.add_argument('--id', type=int, help='Existing PR ID (skips creation, prints URL)')
    pr_create_p.add_argument('--base-pr', type=int, metavar='PR_ID',
                             help='Create a native stacked PR based on this PR in the same repository')
    pr_create_p.add_argument('--draft', type=_parse_bool_arg, nargs='?', const=True, default=True,
                             metavar='{true,false}',
                             help='Create PR as draft (default: true). Use "--draft false" to create as active.')
    pr_create_p.add_argument('--over-cap', metavar='REASON',
                             help='Open a fix-squad or unclassified PR even though the open fix-squad PRs reach the '
                                  'cap (dev work check --live: FIXSQUAD HOLD or OVER CAP); the reason is printed')

    pr_desc_p = pr_sub.add_parser('desc', help='Show or update PR description')
    pr_desc_p.add_argument('description', nargs='*',
                           help='New description (omit to read current)')
    pr_desc_p.add_argument('--repo', '-r', help='Path to git repository (default: current directory)')
    pr_desc_p.add_argument('--branch', '-b', help='Source branch (default: current branch)')
    pr_desc_p.add_argument('--id', type=int, help='PR ID (alternative to --repo/--branch)')
    pr_desc_p.add_argument('--title', help='Set the PR title too (or alone), recorded as the tooling\'s own')
    pr_desc_p.add_argument('--check', action='store_true',
                           help='Check the given text, or the live description, against the exact PR description '
                                'rules without writing; exit 1 on a refusal')
    pr_desc_p.add_argument('--reviewed', action='append', metavar='FINGERPRINT',
                           help="Record the live description or title, named by the fingerprint the team's check "
                                'printed, as reviewed, so only later edits are flagged; refuses if it changed since')

    pr_diff_p = pr_sub.add_parser('diff', help='Show PR diff (merge-base diff against target)')
    pr_diff_p.add_argument('--repo', '-r', help='Path to git repository (default: current directory)')
    pr_diff_p.add_argument('--branch', '-b', help='Source branch (default: current branch)')
    pr_diff_p.add_argument('--id', type=int, help='PR ID (alternative to --repo/--branch)')
    pr_diff_p.add_argument('--stat', action='store_true', help='Show diffstat summary')
    pr_diff_p.add_argument('--name-only', action='store_true', help='Show only changed file names')
    pr_diff_p.add_argument('diff_args', nargs=argparse.REMAINDER,
                           help='Extra args for git diff (use -- before flags)')

    pr_comments_p = pr_sub.add_parser('comments', help='List or post PR comment threads (human and bot)')
    pr_comments_p.add_argument('message', nargs='*',
                               help='Comment text; needs --post (new thread) or --reply (answer); omit to list')
    pr_comments_p.add_argument('--post', action='store_true', help='Open a new thread with the comment text')
    pr_comments_p.add_argument('--repo', '-r', help='Path to git repository (default: current directory)')
    pr_comments_p.add_argument('--branch', '-b', help='Source branch (default: current branch)')
    pr_comments_p.add_argument('--id', type=int, help='PR ID (alternative to --repo/--branch)')
    pr_comments_p.add_argument('--reply', type=int, metavar='THREAD_ID', help='Reply to this existing thread id')
    pr_comments_p.add_argument('--parent', type=int, default=1, help='In-thread parent comment id (default: 1)')
    pr_comments_p.add_argument('--file', help='Anchor a new thread to this repo-relative file path')
    pr_comments_p.add_argument('--line', type=int, help='Anchor a new thread to this line (requires --file)')
    pr_comments_p.add_argument('--resolve', action='store_true',
                               help='Mark the thread as fixed: the --reply thread, or the newly created one')
    pr_comments_p.add_argument('--active', action='store_true',
                               help='When listing, show only active (unresolved) threads')
    pr_comments_p.add_argument('--hash', action='store_true',
                               help='Print thread/comment IDs and JSON hashes for unresolved comments (read-only)')
    pr_comments_p.add_argument('--json', action='store_true',
                               help='Print review threads (id, status, file, line, comments with hashes) as JSON')
    pr_comments_p.add_argument('--history', action='store_true',
                               help='Show saved comment-read snapshots, newest first (default: last 10)')
    pr_comments_p.add_argument('--last', type=int, metavar='N', help='Number of snapshots to show with --history')

    pr_stack_p = pr_sub.add_parser('stack', help='Show native ADO PR stack membership (read-only)')
    pr_stack_p.add_argument('--json', action='store_true', help='Output the native stack response as JSON')
    pr_show_p = pr_sub.add_parser('show', help="Print a PR's live state: draft, refs and revisions, merge, "
                                                 'reviewers, labels, and work items (read-only)')
    pr_show_p.add_argument('--json', action='store_true', help='Print JSON')
    review_doc_p = pr_sub.add_parser(
        'review-doc', help="Write a formatted local review of a PR from the reviewers' JSON; posts nothing")
    review_doc_p.add_argument('--id', type=int, required=True, help='PR ID')
    review_doc_p.add_argument('--input', required=True, metavar='JSON',
                              help='Review JSON: reviewers, verdict (one line, with why), risk (Low|Medium|High), '
                                   'summary (one line), change (one line: what must change), why, risks, '
                                   'comments [{label, file, line, text}]')
    review_doc_p.add_argument('--out', metavar='FILE', help='Output file (default: pr.reviewDir/<id>.md)')
    push_review_p = pr_sub.add_parser(
        'push-review', help="Write a push's review document (link, base check, commits, inventory, diff, pin)")
    push_review_p.add_argument('--id', type=int, required=True, help='PR ID')
    push_review_p.add_argument('--repo', help="The PR's worktree (default: current directory)")
    push_review_p.add_argument('--out', metavar='FILE', help='Output file (default: pr.reviewDir/<id>-push.md)')
    push_p = pr_sub.add_parser('push', help='Push HEAD to the PR only when it is exactly the approved push review, '
                                            'or a conflict fix')
    push_p.add_argument('--id', type=int, required=True, help='PR ID')
    approval = push_p.add_mutually_exclusive_group(required=True)
    approval.add_argument('--pin', metavar='BASE..TREE', help='The pin dev pr push-review printed')
    approval.add_argument('--conflict-fix', action='store_true',
                          help="Push merges of the target that leave the PR's own change as published; "
                               'these need no review')
    push_p.add_argument('--repo', help="The PR's worktree (default: current directory)")
    pr_link_p = pr_sub.add_parser('link', help='Print "[PR <id> <title>](<url>)" for each PR, resolved from ADO')
    pr_link_p.add_argument('--id', type=int, help='PR ID')
    pr_link_p.add_argument('--ids', type=int, nargs='+', metavar='ID', help='Several PR IDs')
    pr_ready_p = pr_sub.add_parser(
        'ready', help="The final look at a PR, read-only on ADO: its state, every required check on its current "
                      "merge, its WIP's Review coverage rows, and whether it's ready for the user")
    pr_policy_p = pr_sub.add_parser(
        'policy', help='Print links to pending or failed PR policy runs, or queue build policies with --queue')
    pr_policy_p.add_argument('--json', action='store_true',
                             help='Print every included evaluation (name, status, blocking, run link) as JSON')
    pr_policy_p.add_argument('--queue', nargs='*', metavar='SELECTOR',
                             help='Queue build policies that need a run (failed, expired, out of date, or never '
                                  'run); select by build definition ID or name glob (default: all, except held)')
    pr_policy_p.add_argument('--wait', action='store_true',
                             help='Wait until no blocking build policy is queued or running, then print the --json '
                                  'list; exit 1 if one failed or needs a run, 2 on timeout')
    pr_policy_p.add_argument('--timeout', type=float, metavar='MINUTES',
                             help='With --wait, stop waiting after this many minutes (default: 120)')
    pr_tag_p = pr_sub.add_parser('tag', help='List, add, or remove PR tags')
    pr_roll_p = pr_sub.add_parser('roll', help='Print the fenced list of PRs a roll PR brings in (pr.rolls)')
    for command_parser in (pr_show_p, pr_stack_p, pr_policy_p, pr_tag_p, pr_roll_p, pr_ready_p):
        command_parser.add_argument('--repo', '-r', help='Path to git repository (default: current directory)')
        command_parser.add_argument('--branch', '-b', help='Source branch (default: current branch)')
        command_parser.add_argument('--id', type=int, help='PR ID (alternative to --repo/--branch)')
    pr_tag_p.add_argument('--json', action='store_true', help='Output tag names as a JSON array')
    pr_tag_p.add_argument('--add', metavar='NAME', help='Add this tag without replacing other tags')
    pr_tag_p.add_argument('--remove', metavar='NAME', help='Remove only this tag')
    pr_tag_p.add_argument('--expect', metavar='NAME',
                          help='Fail without writing if this tag is missing (not an atomic lock)')
    _PARSERS.update(pr=pr_parser)


def run(args, coverage=None, hold=None):
    """Run one `dev pr` subcommand, or print `dev pr`'s help when none was given. `coverage` is `dev pr ready`'s
    Review coverage lookup (`work.pr_coverage`), and `hold` is `dev pr create`'s fix-squad cap check (the work join's
    `new_pr_hold`), passed in because the work lists read PRs through this module."""
    cmd_map = {
        'create': partial(cmd_pr_create, hold=hold),
        'list': cmd_pr_list,
        'stack': cmd_pr_stack,
        'desc': cmd_pr_desc,
        'diff': cmd_pr_diff,
        'comments': cmd_pr_comments,
        'policy': cmd_pr_policy,
        'ready': partial(cmd_pr_ready, coverage=coverage),
        'show': cmd_pr_show,
        'roll': cmd_pr_roll,
        'link': cmd_pr_link,
        'review-doc': cmd_pr_review_doc,
        'push-review': cmd_pr_push_review,
        'push': cmd_pr_push,
        'tag': cmd_pr_tag,
    }
    if args.pr_command in cmd_map:
        return cmd_map[args.pr_command](args)
    else:
        _PARSERS['pr'].print_help()
    return 0


ADO_STACK_API_VERSION = '7.2-preview.1'


ADO_STACK_PR_API_VERSION = '7.2-preview.2'


def fetch_pr(org, project, repo, pr_id, api_version=ado_client.ADO_API_VERSION, include_work_items=False):
    """Fetch PR details from ADO REST API. Returns the PR dict or None."""
    base = f'{ado_client.project_url(org, project)}/_apis/git/repositories'
    refs = '&includeWorkItemRefs=true' if include_work_items else ''
    return ado_client.ado_get_json(f'{base}/{ado_client.quoted(repo)}/pullrequests/{pr_id}'
                                   f'?api-version={api_version}{refs}')


def _pr_list_entry(project_url, record, creator):
    pr_id = record['pullRequestId']
    try:
        repo = record['repository']['name']
        project_id = record['repository']['project']['id']
        title, draft = record['title'], record['isDraft']
        source, target = record['sourceRefName'], record['targetRefName']
        author = record['createdBy']['id']
    except (KeyError, TypeError) as error:
        raise ValueError(f'Incomplete metadata for PR {pr_id}') from error
    if (not isinstance(pr_id, int) or pr_id < 1 or not isinstance(draft, bool)
            or not all(isinstance(value, str) and value.strip()
                       for value in (repo, project_id, title, source, target, author))):
        raise ValueError(f'Invalid metadata for PR {pr_id}')
    if record.get('status') != 'active' or creator.casefold() != author.casefold():
        raise ValueError(f'PR {pr_id} did not match the active-author query')
    return project_id, {
        'id': pr_id, 'repository': repo, 'title': title, 'draft': draft,
        'source': source, 'target': target,
        'url': f'{project_url}/_git/{ado_client.quoted(repo)}/pullrequest/{pr_id}',
    }


def discover_authored_prs(org, project):
    org_url = ado_client.project_url(org)
    project_url = ado_client.project_url(org, project)
    creator = ado_client.authenticated_ado_user(org_url)
    records = ado_client.ado_list_pages(f'{project_url}/_apis/git/pullrequests', {
        'searchCriteria.creatorId': creator, 'searchCriteria.status': 'active',
        'api-version': ado_client.ADO_API_VERSION,
    }, 'pullRequestId')
    return [_pr_list_entry(project_url, record, creator) for record in records]


def pr_presence(org, project_id, pr_id, head, records=None):
    """Why the PR still needs its author's Proof of Presence for `head` (`pr_policies.presence_needed`), or None. It
    reads the policy evaluations unfiltered, since `pr.policyExclude` may hide this human gate from readiness views;
    an unreadable read is needed, not passed."""
    if records is None:
        try:
            records = pr_policies.fetch_pr_policy_evaluations(org, project_id, pr_id)
        except (OSError, ValueError) as error:
            return f"couldn't read its policies: {error}"
    if not isinstance(records, list):
        return "couldn't read its policies"
    return pr_policies.presence_needed(records, head)


def pr_link(pr_id):
    """`[PR <id> <title>](<url>)` for one PR, with its repository and URL resolved from ADO; None if it can't be."""
    lookup = argparse.Namespace(id=pr_id, resolved_pr=None)
    ctx = resolve_pr_context(lookup)
    if not ctx:
        return None
    org, project, repo = ctx[:3]
    url = (f'{ado_client.project_url(org, project)}/_git/'
           f'{ado_client.quoted(repo)}/pullrequest/{pr_id}')
    label = re.sub(r'([][])', r'\\\1', f"PR {pr_id} {(lookup.resolved_pr or {}).get('title', '')}".rstrip())
    return f'[{label}]({url})'


# Every comment posted via `dev pr comments` is stamped with this marker so it is
# clearly attributable to the automated code-review agent rather than a human.
BOT_COMMENT_PREFIX = 'Code-review-bot:'


def _read_pr_git(repo_path, *cmd_args):
    """Return the status and stripped stdout of a no-pager Git read for PR commands."""
    result = subprocess.run(
        ['git', '--no-pager', '-C', repo_path] + list(cmd_args),
        capture_output=True, text=True)
    return result.returncode, result.stdout.strip()


def resolve_pr_context(args):
    """Resolve repo path, branch, ADO remote, and find existing PR.

    If args.id is provided, fetches the PR directly by ID (repo/branch not needed).
    Returns (org, project, repo, branch, pr_id, az_cmd, git) or prints error and
    returns None.
    """
    az_cmd = shutil.which('az') or 'az'

    if getattr(args, 'id', None):
        pr_id = args.id
        token = ado_client.get_ado_token()
        if not token:
            terminal.emit_error("Failed to get ADO token")
            return None

        projects_to_try = []
        try:
            for entry in dev_config.load_config().get('repos', []):
                parsed = ado_client.parse_ado_remote(entry.get('remoteUrl', ''))
                if parsed and parsed[:2] not in projects_to_try:
                    projects_to_try.append(parsed[:2])
        except (OSError, json.JSONDecodeError):
            pass

        for org, project in projects_to_try:
            pr = ado_client.ado_get_json(f'{ado_client.project_url(org, project)}/_apis/git/pullrequests/'
                                         f'{pr_id}?api-version={ado_client.ADO_API_VERSION}')
            if pr:
                repo = pr['repository']['name']
                branch = pr['sourceRefName'].replace('refs/heads/', '')
                # Stash the fetched PR so callers (e.g. cmd_pr_diff) can reuse it
                # instead of issuing a second identical GET.
                args.resolved_pr = pr
                return org, project, repo, branch, pr_id, az_cmd, None

        terminal.emit_error(f"PR !{pr_id} not found in known projects")
        return None

    repo_path = args.repo or '.'
    git = partial(_read_pr_git, repo_path)

    branch = args.branch
    if not branch:
        rc, branch = git('branch', '--show-current')
        if rc != 0 or not branch:
            terminal.emit_error("Not on a branch")
            return None

    rc, remote_url = git('remote', 'get-url', 'origin')
    if rc != 0 or not remote_url:
        terminal.emit_error("No origin remote found")
        return None

    parsed = ado_client.parse_ado_remote(remote_url)
    if not parsed:
        terminal.emit_error(f"Could not parse ADO remote: {remote_url}")
        return None
    org, project, repo = parsed

    az_cmd = shutil.which('az') or 'az'

    # az writes the console's code page, not always UTF-8, and only the PR's ID is read from its JSON.
    list_result = subprocess.run(
        [az_cmd, 'repos', 'pr', 'list',
         '--org', ado_client.project_url(org),
         '--project', project,
         '--repository', repo,
         '--source-branch', branch,
         '--status', 'active',
         '--output', 'json'],
        capture_output=True, text=True, encoding='utf-8', errors='replace')

    pr_id = None
    if list_result.returncode == 0 and list_result.stdout.strip():
        try:
            prs = json.loads(list_result.stdout)
            if prs:
                pr_id = prs[0].get('pullRequestId', prs[0].get('codeReviewId'))
        except (json.JSONDecodeError, KeyError):
            pass

    return org, project, repo, branch, pr_id, az_cmd, git

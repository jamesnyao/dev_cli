"""`dev pr ready`: the final look at one PR, read-only on ADO. It reads the PR's state, every required check on its
current merge, its owning WIP's Review coverage rows (`work.pr_coverage`), and ends with one verdict: ready for the
user, or the first thing that isn't, by name: its merge, then a blocking policy that stops completion, first.

Required checks are the PR's blocking policies of any type, a reviewer vote included, judged as `dev pr policy` judges
them; its latest status per context on the newest iteration, such as an external policy service's summary, or on an
older one that a Status policy keeps accepting after a push; and, for
checks such a service runs as builds on `refs/pull/<id>/merge`, each check's newest run, which counts when it
succeeded on the PR's current merge commit, or on an older one while every status passes on the newest iteration.
A path-filtered build policy that ADO no longer evaluates for the PR's diff requires neither its run on an older merge
nor the statuses it posted on an older iteration.
"""

import re
import urllib.parse

from dev_cli.core import ado_client
from dev_cli.core import dev_config
from dev_cli.core import user
from dev_cli.dev.pr import policies as pr_policies


def ready_reviews():
    """`pr.readyReviews`: the reviews a Review coverage table with a Verdict column must have a row for (Pass, or N/A
    where it doesn't apply), each named as a word in a row's review; none by default."""
    reviews = (dev_config.load_config().get('pr') or {}).get('readyReviews', [])
    if not isinstance(reviews, list) or not all(isinstance(review, str) and review.strip() for review in reviews):
        raise ValueError('pr.readyReviews must be a list of nonempty review names')
    return reviews


def _values(data, what):
    if not isinstance(data, dict) or not isinstance(data.get('value'), list):
        raise ValueError(f'could not read the PR {what}')
    return data['value']


def read(org, project, repo, pr_id, pr):
    """(threads, iterations, statuses, policy evaluations, builds on the PR's merge ref) from ADO; raises when one
    can't be read. Evaluations are every one, so a build a policy runs isn't also taken for an external check."""
    version = f'api-version={ado_client.ADO_API_VERSION}'
    base = ado_client.project_url(org, project)
    pull = f'{base}/_apis/git/repositories/{ado_client.quoted(repo)}/pullRequests/{pr_id}'
    threads, iterations, statuses = (_values(ado_client.ado_get_json(f'{pull}/{part}?{version}'), part)
                                     for part in ('threads', 'iterations', 'statuses'))
    evaluations = pr_policies.fetch_pr_policy_evaluations(org, pr['repository']['project']['id'], pr_id)
    ref = urllib.parse.quote(f'refs/pull/{pr_id}/merge', safe='')
    builds = _values(ado_client.ado_get_json(f'{base}/_apis/build/builds?branchName={ref}'
                                             f'&queryOrder=queueTimeDescending&$top=200&{version}'), 'builds')
    return threads, iterations, statuses, evaluations, builds


def latest_statuses(statuses, iterations):
    """({(genre, name): that context's latest status}, the newest iteration's ID) of a PR's statuses."""
    latest = {}
    for status in sorted(statuses, key=lambda status: status.get('id') or 0):
        context = status.get('context') or {}
        latest[(context.get('genre'), context.get('name'))] = status
    return latest, max((iteration.get('id') or 0 for iteration in iterations), default=0)


def _statuses(statuses, iterations, optional=frozenset(), filtered=frozenset(), lasting=frozenset()):  # pylint: disable=too-many-locals
    """([(name, passed, state, 'status')], the ones that count) for the PR's latest status per context, such as an
    external policy service's summary: it passes when succeeded or not applicable on the newest iteration, or on an
    older one when its (genre, name), casefolded, is `lasting`: a Status policy that ADO keeps satisfied by a status
    from an older iteration. Such a status vouches only for itself, so it doesn't count toward accepting another
    service's run on an older merge. A status whose genre names an `optional` pipeline (casefolded), a non-blocking
    build policy's own run, or a `filtered` one, a path-filtered policy's pipeline ADO no longer evaluates for this
    PR, posted on an older iteration, is listed but doesn't count: no policy requires it now, and that run only
    refreshes when queued by hand."""
    latest, newest = latest_statuses(statuses, iterations)
    found, counted = [], []
    for (genre, name), status in latest.items():
        state, iteration = status.get('state'), status.get('iterationId')
        stale = bool(iteration) and iteration != newest
        text = f"{state}: {status.get('description') or ''}".rstrip(': ')
        pipeline = str(genre or '').casefold()
        aside = stale and (pipeline in optional or pipeline in filtered)
        lasts = stale and (pipeline, str(name or '').casefold()) in lasting
        passed = aside or (state in ('succeeded', 'notApplicable') and (not stale or lasts))
        note = ("; an optional policy's run, not required" if aside and pipeline in optional
                else "; its policy's path filter leaves out this diff, not required" if aside
                else '; its policy accepts a status from an older iteration' if lasts else '')
        entry = ('/'.join(filter(None, (genre, name))), passed,
                 f'{text} (iteration {iteration}, not {newest}{note})' if stale else text, 'status')
        found.append(entry)
        if not aside and not (lasts and passed):
            counted.append(entry)
    return found, counted


def optional_pipelines(org, project, evaluations):
    """The casefolded pipeline names of the PR's non-blocking build policies, read from their definitions (a run may
    be gone to retention); a test service's status names its pipeline as its genre. A definition that can't be read
    is left out, so its status keeps counting."""
    found = set()
    for record in evaluations:
        config = record.get('configuration') or {}
        definition = (config.get('settings') or {}).get('buildDefinitionId')
        if (config.get('type') or {}).get('displayName') != 'Build' or config.get('isBlocking') or not definition:
            continue
        try:
            definition_read = ado_client.ado_get_json(f'{ado_client.project_url(org, project)}/_apis/build/'
                                                      f'definitions/{definition}?api-version='
                                                      f'{ado_client.ADO_API_VERSION}')
        except (ado_client.AdoError, OSError):
            continue
        if isinstance(definition_read, dict) and isinstance(definition_read.get('name'), str) \
                and definition_read['name']:
            found.add(definition_read['name'].casefold())
    return found


BUILD_POLICY = '0609b952-1397-4640-95ec-e00a01b2c241'
STATUS_POLICY = 'cbdc66da-9728-4af8-aada-9a5a32e4a226'


def _target_policies(org, project, pr, policy_type):
    """The `policy_type` policy configurations on the PR's repository and target branch; raises when unreadable."""
    query = urllib.parse.urlencode({'repositoryId': pr['repository']['id'], 'refName': pr['targetRefName'],
                                    'policyType': policy_type})
    return _values(ado_client.ado_request(
        'GET', f'{ado_client.project_url(org, project)}/_apis/git/policy/configurations?{query}'
               f'&api-version={ado_client.ADO_API_VERSION}'), 'policy configurations')


def lasting_statuses(org, project, pr):
    """{(genre, name)}, casefolded, of the enabled Status policies on the PR's repository and target branch that don't
    invalidate on a source update: ADO keeps accepting the status each names from an older iteration. A failed read
    gives none, so every status keeps needing the newest iteration."""
    try:
        configurations = _target_policies(org, project, pr, STATUS_POLICY)
    except (KeyError, TypeError, AttributeError, ValueError, OSError):
        return frozenset()
    found = set()
    for config in configurations:
        settings = (config.get('settings') or {}) if isinstance(config, dict) else {}
        if settings.get('statusName') and config.get('isEnabled') and not config.get('isDeleted') \
                and settings.get('invalidateOnSourceUpdate') is False:
            found.add((str(settings.get('statusGenre') or '').casefold(), str(settings['statusName']).casefold()))
    return frozenset(found)


def path_filtered(org, project, pr, evaluations):
    """({definition IDs}, {casefolded pipeline names}) of the enabled build policies with a path filter on the PR's
    repository and target branch that ADO doesn't evaluate for this PR: it evaluates one only while the PR's diff
    touches a file its filter names. A failed read gives neither, so every check keeps counting."""
    evaluated = {((record.get('configuration') or {}).get('settings') or {}).get('buildDefinitionId')
                 for record in evaluations}
    base, version = ado_client.project_url(org, project), f'api-version={ado_client.ADO_API_VERSION}'
    try:
        configurations = _target_policies(org, project, pr, BUILD_POLICY)
        ids = set()
        for config in configurations:
            settings = config.get('settings') or {}
            definition = settings.get('buildDefinitionId')
            if config.get('isEnabled') and not config.get('isDeleted') and settings.get('filenamePatterns') \
                    and isinstance(definition, int) and definition not in evaluated:
                ids.add(definition)
        if not ids:
            return set(), set()
        definitions = _values(ado_client.ado_request(
            'GET', f"{base}/_apis/build/definitions?definitionIds={','.join(map(str, sorted(ids)))}&{version}"),
            'build definitions')
    except (KeyError, TypeError, AttributeError, ValueError, OSError):
        return set(), set()
    return ids, {definition['name'].casefold() for definition in definitions
                 if isinstance(definition, dict) and definition.get('id') in ids
                 and isinstance(definition.get('name'), str) and definition['name']}


def checks(pr, evaluations, builds, statuses, iterations, exclude=(), optional=frozenset(),  # pylint: disable=too-many-arguments,too-many-locals
           filtered=(frozenset(), frozenset()), lasting=frozenset()):
    """[(name, passed, state, kind)] for each required check, as the module describes; `exclude` is
    `pr.policyExclude`, `filtered` is `path_filtered`'s (definition IDs, pipeline names), and `lasting` is
    `lasting_statuses`'. Kind is `policy` for a
    blocking ADO policy of any type, a reviewer vote included; `run` for a check an external service runs; `status` for
    a status. A service's run that succeeded on an older merge counts when every status passes on the newest
    iteration, since the service reports its own verdict there. A path-filtered policy's run on an older merge, which
    ADO no longer evaluates for this diff, is listed but not required."""
    found, merge = [], (pr.get('lastMergeCommit') or {}).get('commitId', '')
    for record in evaluations:
        config = record.get('configuration') or {}
        kind = (config.get('type') or {}).get('displayName')
        if not config.get('isBlocking') or not pr_policies.pr_policy_included(record, exclude):
            continue
        status, context = record.get('status'), record.get('context') or {}
        expired = kind == 'Build' and pr_policies.expired(record)
        passed = status in ('approved', 'notApplicable') and not expired
        state = 'expired' if expired else status
        if passed and context.get('buildIsNotCurrent'):
            state += ' on an older target merge, still accepted'
        run = f", run {context['buildId']}" if context.get('buildId') else ''
        found.append((next((name for name in pr_policies.pr_policy_names(record) if name), kind), passed, state + run,
                      'policy'))
    reported, counted = _statuses(statuses, iterations, optional, filtered[1], lasting)
    accepted = bool(counted) and all(passed for _, passed, _, _ in counted)
    owned = {((record.get('configuration') or {}).get('settings') or {}).get('buildDefinitionId')
             for record in evaluations}
    newest = {}
    for build in builds:
        if build.get('reason') == 'pullRequest' and build['definition']['id'] not in owned:
            # A template's job name tells apart the runs one definition makes for several checks.
            job = (build.get('templateParameters') or {}).get('BuildJobName')
            newest.setdefault((build['definition']['name'], job), build)
    for (name, job), build in newest.items():
        source = build.get('sourceVersion') or ''
        if build['definition']['id'] in filtered[0] and source != merge:
            passed, state = True, (f"{build.get('result') or build.get('status') or 'unknown'} on an older merge "
                                   f"{source[:10]}; its policy's path filter leaves out this diff, not required")
        elif build.get('status') != 'completed':
            passed, state = False, build.get('status') or 'unknown'
        elif build.get('result') != 'succeeded':
            passed, state = False, build.get('result') or 'unknown'
        elif source == merge:
            passed, state = True, 'succeeded'
        else:
            passed = accepted
            state = (f'succeeded on an older merge {source[:10]}, '
                     + ('accepted: every status passes on the newest iteration' if accepted else 'not current'))
        found.append((f'{name} ({job})' if job else name, passed, f"{state}, run {build['id']}", 'run'))
    return found + reported


def active_threads(threads):
    """The PR's open discussion threads: active or pending, not deleted, and not ADO's own system notes."""
    return [thread for thread in threads
            if thread.get('status') in ('active', 'pending') and not thread.get('isDeleted')
            and (thread.get('comments') or [{}])[0].get('commentType') != 'system']


def coverage_problem(row, head, pr_id, same=None):
    """Why one `work.coverage_rows` row doesn't pass at `head`, else None; a row naming only other PRs is theirs. A row
    at an older head still passes when `same(pin)` says the head only merged the target into it since, leaving the
    PR's own change what it was there (`dev pr push --conflict-fix`'s test)."""
    who, pin, said, named, _ = row
    if named and pr_id not in named:
        return None
    if not said.casefold().startswith(('pass', 'n/a')):
        return f'coverage {who} is {said}'
    if pin and not head.lower().startswith(pin.lower()) and not (same and same(pin)):
        return f'coverage {who} is at {pin}, not head {head[:10]}'
    if not pin and said.casefold().startswith('pass'):
        return f'coverage {who} names no head'
    return None


def _coverage_verdict(rows, head, pr_id, reviews, same):
    """Why the PR's coverage rows don't pass: none of them are this PR's, a row doesn't pass at the head, or a table
    with one row per review lacks one of `reviews` (named as a word in a row's review, so "Safety and hygiene" counts
    for both)."""
    own = [row for row in rows if not row[3] or pr_id in row[3]]
    if not own:
        return 'no Review coverage row for this PR'
    problem = next((problem for row in own if (problem := coverage_problem(row, head, pr_id, same))), None)
    if problem or all(row[4] is None for row in own):
        return problem
    return next((f'coverage has no {review} row' for review in reviews
                 if not any(re.search(rf'\b{re.escape(review)}\b', row[4] or '', re.IGNORECASE) for row in own)), None)


def verdict(pr, found, threads, coverage, reviews=(), same=None):  # pylint: disable=too-many-arguments
    """The first thing that keeps the PR from being ready for the user, or None: its state, its merge (a conflicted
    PR isn't ready, whatever else waits), a blocking ADO policy that stops completion (a reviewer vote included), any
    other check (or none read), an open thread, then its coverage (`work.pr_coverage`: missing, no row for this PR, a
    row that doesn't pass at the head, or a missing review of `reviews`)."""
    head = (pr.get('lastMergeSourceCommit') or {}).get('commitId', '')
    if pr.get('status') != 'active':
        return f"the PR is {pr.get('status')}"
    if pr.get('mergeStatus') != 'succeeded':
        return f"its merge status is {pr.get('mergeStatus') or 'unknown'}"
    blocking = next(((name, state) for name, passed, state, kind in found if kind == 'policy' and not passed), None)
    if blocking:
        return f'{blocking[0]} is {blocking[1]}'
    if not found:
        return 'no required checks read'
    failing = next(((name, state) for name, passed, state, _ in found if not passed), None)
    if failing:
        return f'{failing[0]} is {failing[1]}'
    if threads:
        return f"{len(threads)} active thread{'s' if len(threads) != 1 else ''}"
    if coverage is None:
        return 'no Review coverage section for this PR in an active WIP'
    return _coverage_verdict(coverage[1], head, pr.get('pullRequestId'), reviews, same)


def report(pr, found, threads, coverage, reviews=(), same=None):  # pylint: disable=too-many-arguments,too-many-locals
    """(the lines `dev pr ready` prints, whether the PR is ready)."""
    head = (pr.get('lastMergeSourceCommit') or {}).get('commitId', '')
    merge = (pr.get('lastMergeCommit') or {}).get('commitId', '')
    lines = [f"PR {pr.get('pullRequestId')} {pr.get('title', '')}".rstrip(),
             f"head {head[:10]}, {'draft' if pr.get('isDraft') else pr.get('status')}, target "
             f"{(pr.get('targetRefName') or '').removeprefix('refs/heads/')}, merge {pr.get('mergeStatus')} at "
             f"{merge[:10] or 'none'}, active threads {len(threads)}",
             f'checks on merge {merge[:10] or "none"}:']
    lines += [f"  [{'OK' if passed else 'X'}] {name}: {state}" for name, passed, state, _ in found] or ['  none']
    if coverage is None:
        lines.append('coverage: no Review coverage section for this PR in an active WIP')
    else:
        lines.append(f'coverage ({coverage[0]}):')
        for row in coverage[1]:
            who, pin, said, named, _ = row
            theirs = named and pr.get('pullRequestId') not in named
            mark = '--' if theirs else ('X' if coverage_problem(row, head, pr.get('pullRequestId'), same) else 'OK')
            others = ', '.join(str(number) for number in sorted(named) if number)  # 0: `work.OTHER_PR`
            note = (f" (PR {others}'s row)" if others else " (pins another PR's commit)") if theirs else ''
            if mark == 'OK' and pin and not head.lower().startswith(pin.lower()):
                note = ' (the head only merged the target since)'
            lines.append(f"  [{mark}] {who} at {pin or 'no head'}: {said}{note}")
    why = verdict(pr, found, threads, coverage, reviews, same)
    lines.append(f'verdict: not ready: {why}' if why else f'verdict: ready for {user.name()}')
    return lines, why is None

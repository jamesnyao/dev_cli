"""How much longer a running Azure DevOps build needs, timed against a reference run of the same job.

The headline answers the question being waited on: when the named step (`--until`), or else the run, ends.
"""

import re
import urllib.parse
from datetime import datetime, timezone

from pipelines import API

HISTORY = 100  # recent completed runs of the definition searched for a reference
LOOKUPS = 25  # reference timelines read at most
TAIL = 200  # log lines read for the latest ninja line
NINJA = re.compile(r'^(\d{4}-\d\d-\d\dT\S+Z) \[(\d+)/(\d+)\]', re.MULTILINE)
COMPILE = re.compile(r'ninja|siso|compile', re.IGNORECASE)


def _get(dev, url, text=False, **query):
    query['api-version'] = API
    return dev._ado_request('GET', f'{url}?{urllib.parse.urlencode(query, safe="$")}',  # pylint: disable=protected-access
                            text=text)


def _time(value):
    return datetime.fromisoformat(value) if isinstance(value, str) and value else None


def _span(record):
    return _time(record.get('startTime')), _time(record.get('finishTime'))


def _minutes(span):
    return max(round(span.total_seconds() / 60), 0)


def _clock(moment):
    return moment.astimezone().strftime('%H:%M')


def _timeline(dev, endpoint):
    response = _get(dev, f'{endpoint}/timeline')
    records = response.get('records') if isinstance(response, dict) else None
    if not isinstance(records, list):
        raise ValueError('Invalid build timeline response')
    return [record for record in records if isinstance(record, dict)]


def _job_of(records, step):
    return next((record for record in records if record.get('id') == step.get('parentId')), {})


def _words(text):
    return [word for word in re.split(r'[^a-z0-9]+', str(text or '').lower()) if word]


def _named(records, query, job_name=None):
    """The first step that ran or will run whose name holds the query's words in order, or None.

    Whole words, so autoninja finds Execute autoninja and gn never finds Signal; a skipped step never answers."""
    wanted = _words(query)

    def holds(record):
        words = _words(record.get('name'))
        return any(words[index:index + len(wanted)] == wanted for index in range(len(words) - len(wanted) + 1))
    steps = [record for record in records if record.get('type') == 'Task' and record.get('result') != 'skipped'
             and holds(record) and (job_name is None or _job_of(records, record).get('name') == job_name)]
    return min(steps, key=lambda record: (record.get('startTime') or '~', record.get('order') or 0), default=None)


def _same_named(records, job, name):
    return sorted((record for record in records if record.get('type') == 'Task' and record.get('name') == name
                   and record.get('parentId') == job.get('id')), key=lambda record: record.get('order') or 0)


def _key(records, step):
    """A step's identity across runs: its job's name, its name, and which of that job's steps by the name it is, in
    step order, since a job can run a step twice (a 51-minute compile, then a 2-minute one)."""
    job = _job_of(records, step)
    same = [record.get('id') for record in _same_named(records, job, step.get('name'))]
    return job.get('name'), step.get('name'), same.index(step.get('id'))


def _finished(records, key):
    """The finished, not skipped, step with this key, or None."""
    job_name, name, nth = key
    for job in (record for record in records if record.get('type') == 'Job' and record.get('name') == job_name):
        same = _same_named(records, job, name)
        if nth < len(same) and _time(same[nth].get('finishTime')) and same[nth].get('result') != 'skipped':
            return same[nth]
    return None


def _reference(dev, project_url, build, fits):
    """The latest completed run of the definition that `fits`, same flavor first.

    A test waiter, an incremental producer and a full compile can share a definition and differ tenfold, and a busy
    definition's last runs may hold none of this flavor. So runs with the build's own tags come first, then runs
    with its template parameters."""
    query = {'definitions': build['definition']['id'], 'statusFilter': 'completed',
             'queryOrder': 'finishTimeDescending', '$top': HISTORY}
    tags = [tag for tag in build.get('tags') or [] if isinstance(tag, str)]
    seen, lookups = {build['id']}, LOOKUPS
    for search in ([dict(query, tagFilters=','.join(tags))] if tags else []) + [query]:
        response = _get(dev, f'{project_url}/_apis/build/builds', **search)
        runs = [run for run in (response.get('value') or []) if isinstance(run, dict) and run.get('id') not in seen
                and run.get('result') != 'canceled' and _time(run.get('finishTime'))]
        runs.sort(key=lambda run: run.get('templateParameters') != build.get('templateParameters'))
        for run in runs[:max(lookups, 0)]:
            seen.add(run['id'])
            lookups -= 1
            records = _timeline(dev, f'{project_url}/_apis/build/builds/{run["id"]}')
            if fits(records):
                return run, records
    return None, None


def _ninja(dev, endpoint, step):
    """The (time, done, total) of the last ninja line in the step's uploaded log, or None.

    ADO uploads a running log in pages, so this line can be minutes old; its own timestamp says how old."""
    log_id = (step.get('log') or {}).get('id')
    if not log_id:
        return None
    response = _get(dev, f'{endpoint}/logs')
    count = next((log.get('lineCount') or 0 for log in (response.get('value') or [])
                  if isinstance(log, dict) and log.get('id') == log_id), 0)
    if not count:
        return None
    found = NINJA.findall(_get(dev, f'{endpoint}/logs/{log_id}', text=True,
                               startLine=max(count - TAIL + 1, 1), endLine=count))
    return (_time(found[-1][0]), int(found[-1][1]), int(found[-1][2])) if found else None


def _of(elapsed, typical):
    return f'{elapsed} of about {typical} min' if typical is not None else f'{elapsed} min'


def _target(records, until, job_name):
    """The step answering `--until`: in the running job first, else in any job."""
    return _named(records, until, job_name) or _named(records, until)


def _headline(name, running, step, ref, ref_step, ref_target, now):
    """How much longer until the target ends, by the reference's timings from the running step on.

    Steps after the target don't count; without `--until` the target is the run's end."""
    step_start, (ref_start, ref_finish) = _time(step.get('startTime')) or now, _span(ref_step)
    if running:
        ends = max(step_start + (ref_finish - ref_start), now)
        late = '' if ends > now else f', past its usual {_minutes(ref_finish - ref_start)} min'
        return f'{name} running, ends in about {_minutes(ends - now)} min (ETA {_clock(ends)}){late}'
    end = _span(ref_target)[1] if ref_target else _time(ref['finishTime'])
    if end < ref_finish:
        return f"{name} not reached; it ran before {step.get('name')} in ref {ref['id']}, so it can't be timed"
    ends = max(step_start + (end - ref_start), now + (end - ref_finish))
    reached = 'not reached, ' if ref_target else ''
    return f'{name} {reached}ends in about {_minutes(ends - now)} min (ETA {_clock(ends)})'


def _job_line(dev, context, job, records):
    project_url, endpoint, build, override, until, now = context
    head, job_name = f"{job.get('name')} {build['id']}", job.get('name')
    step = next((record for record in records if record.get('type') == 'Task' and record.get('state') == 'inProgress'
                 and record.get('parentId') == job.get('id')), None)
    run = _minutes(now - (_time(build.get('startTime')) or now))
    if not step:
        return f'{head}: between steps; run {run} min'
    target = _target(records, until, job_name) if until else None
    if target and _time(target.get('finishTime')):
        return (f"{head}: {target.get('name')} {target.get('result') or 'done'} at "
                f"{_clock(_time(target['finishTime']))}; now {step.get('name')}; run {run} min")

    step_key, target_key = _key(records, step), _key(records, target) if target else None

    def awaited(candidate):
        """The reference's step for `--until`: the same occurrence when this run has the step yet, else the first."""
        if target_key:
            return _finished(candidate, target_key)
        found = _target(candidate, until, job_name)
        return found if found and _time(found.get('finishTime')) else None

    def fits(candidate):
        """A reference finished the running step and, with `--until`, the awaited one."""
        return bool(_finished(candidate, step_key)) and (not until or bool(awaited(candidate)))
    if override:
        ref = _get(dev, f'{project_url}/_apis/build/builds/{override}')
        ref_records = _timeline(dev, f'{project_url}/_apis/build/builds/{override}')
        ref = ref if fits(ref_records) else None
    else:
        ref, ref_records = _reference(dev, project_url, build, fits)
    ref_step = _finished(ref_records, step_key) if ref else None
    ref_target = awaited(ref_records) if ref and until else None
    name = (target or ref_target or {}).get('name') or until or 'run'
    if ref:
        parts = [_headline(name, target is not None and target.get('id') == step.get('id'), step, ref, ref_step,
                           ref_target, now)]
    else:
        wanted = f"{step.get('name')}" + (f" and a step matching {until}" if until else '')
        parts = [f"{name}: can't time it; ref {override} didn't finish {wanted}" if override else
                 f"{name}: can't time it; no recent same-flavor run finished {wanted}; pass {build['id']}:<ref>"]
    if not target or target.get('id') != step.get('id'):
        typical = _minutes(_span(ref_step)[1] - _span(ref_step)[0]) if ref_step else None
        parts.append(f"now {step.get('name')} {_of(_minutes(now - (_time(step.get('startTime')) or now)), typical)}")
    latest = _ninja(dev, endpoint, step)
    if latest:
        parts.append(f'ninja {latest[1]:,}/{latest[2]:,} ({latest[1] * 100 // max(latest[2], 1)}%) '
                     f'as of {_clock(latest[0])}')
    elif COMPILE.search(step.get('name') or ''):
        parts.append('no ninja [n/m] line in its uploaded log yet')
    if ref:
        parts.append(f"run {_of(run, _minutes(_time(ref['finishTime']) - _time(ref['startTime'])))} (ref {ref['id']})")
    else:
        parts.append(f'run {run} min')
    return f"{head}: {'; '.join(parts)}"


def lines(dev, project_url, build_id, override=None, until=None, now=None):
    """One line per running job of the build, or one line for a queued or finished build."""
    now = now or datetime.now(timezone.utc)
    endpoint = f'{project_url}/_apis/build/builds/{build_id}'
    build = _get(dev, endpoint)
    if not isinstance(build, dict) or build.get('id') != build_id or not isinstance(build.get('definition'), dict):
        raise ValueError('Invalid build response')
    head = f"{build['definition'].get('name')} {build_id}"
    status = build.get('status')
    if status in ('notStarted', 'postponed'):
        return [f"{head}: queued {_minutes(now - (_time(build.get('queueTime')) or now))} min"]
    if status == 'completed':
        start, finish = _span(build)
        took = f', {_minutes(finish - start)} min' if start and finish else ''
        return [f"{head}: {build.get('result') or 'completed'}{took}"]
    records = _timeline(dev, endpoint)
    jobs = [record for record in records if record.get('type') == 'Job' and record.get('state') == 'inProgress']
    if not jobs:
        return [f"{head}: between jobs; run {_minutes(now - (_time(build.get('startTime')) or now))} min"]
    context = (project_url, endpoint, build, override, until, now)
    return [_job_line(dev, context, job, records) for job in jobs]

"""`dev pipeline show|run|allowed|cancel`: read an Azure Pipelines definition, preview or queue a run, check its
authorization, or cancel one.

`run` always validates the request first with the Runs API's `previewRun`, so Azure DevOps expands the YAML and
checks the branch and parameters without creating a run; `--preview` stops there. Otherwise it queues the run,
re-reads the build, and cancels it at once if it differs from the request. With a `pipelineRegister` configured, a
run queues only when a row of the register's Standing grants table covers it, or `--pa` names an approved decision,
which then authorizes it even if a grant also covers it.
"""

import argparse
from datetime import datetime, timedelta, timezone
import fnmatch
import json
from pathlib import Path
import re
import subprocess
import tempfile
import urllib.parse

from dev_cli.core import ado_client
from dev_cli.core import dev_config
from dev_cli.core import terminal
from dev_cli.core.config import expand_config_path


API = '7.1'
PARAMETERS = re.compile(r'^parameters:\s*(#.*)?$')
GRANT_COLUMNS = ['Decision', 'Project', 'Pipelines', 'Branches', 'Parameters', 'Condition']
PR_POLICY = 'pr-policy'
DELEGATION = 'Standing delegation'
USE = re.compile(r'\bUse (\d+)\b')
NUMBER = re.compile(r'[0-9]+')
POOL = re.compile(r'^(\s*)pool:\s*(.*?)\s*$')
# Template repositories that run only from one tag; the 1ES templates refuse any other ref when the job starts.
TAG_ONLY = {'1espipelinetemplates/1espipelinetemplates': 'refs/tags/release'}
RECENT_DAYS = 7
SHOWN = 8  # a pool's busiest other definitions named in a preview


def register(subparsers):
    parser = subparsers.add_parser('pipeline', help='Show a pipeline, or preview, queue, or cancel a run')
    parser.add_argument('pipeline_args', nargs=argparse.REMAINDER,
                        help='show|run|cancel ... (see dev pipeline -h)')


def run(args):
    return main(args.pipeline_args, ado_client)


def parameters_block(text):
    """The YAML's top-level `parameters:` block as written, or '' when it declares none."""
    lines = text.replace('\r\n', '\n').split('\n')
    start = next((index for index, line in enumerate(lines) if PARAMETERS.match(line)), None)
    if start is None:
        return ''
    block = []
    for line in lines[start:]:
        if block and line and not line[0].isspace() and not line.startswith(('-', '#')):
            break
        block.append(line)
    return '\n'.join(block).rstrip()


def project(args):
    """The ADO organization and project names: --project, else this repository's origin, else the only configured
    one."""
    if args.project:
        org, _, name = args.project.partition('/')
        if not org or not name or '/' in name:
            raise ValueError('--project must be ORGANIZATION/PROJECT.')
        return org, name
    origin = subprocess.run(['git', 'remote', 'get-url', 'origin'], capture_output=True, text=True, check=False)
    parsed = ado_client.parse_ado_remote(origin.stdout.strip()) if origin.returncode == 0 else None
    if parsed:
        return parsed[:2]
    known = sorted({parsed[:2] for parsed in (ado_client.parse_ado_remote(entry.get('remoteUrl', ''))
                                              for entry in dev_config.load_config().get('repos', [])) if parsed})
    if len(known) == 1:
        return known[0]
    listed = ', '.join('/'.join(pair) for pair in known) or 'none configured'
    raise ValueError(f'Choose a project with --project ORGANIZATION/PROJECT ({listed}).')


def _base(org, name):
    return f'{ado_client.project_url(org, name)}/_apis'


def _definition(base, pipeline, dev):
    definition = dev.ado_get_json(f'{base}/build/definitions/{pipeline}?api-version={API}', timeout=30)
    if not isinstance(definition, dict) or 'id' not in definition:
        raise ValueError(f'Could not read pipeline {pipeline}; check the ID, project, and `dev ado token`.')
    return definition


def _ref(branch):
    return branch if branch.startswith('refs/') else f'refs/heads/{branch}'


def _version(ref):
    """The Git items API version descriptor for a branch or tag ref."""
    for prefix, kind in (('refs/heads/', 'branch'), ('refs/tags/', 'tag')):
        if ref.startswith(prefix):
            return kind, ref[len(prefix):]
    raise ValueError(f'--branch must name a branch or a tag (refs/heads/... or refs/tags/...), not {ref}.')


def _yaml(base, definition, branch, dev):
    """The definition's YAML text at a branch or tag, or None when it is not a YAML pipeline in Azure Repos."""
    process, repository = definition.get('process') or {}, definition.get('repository') or {}
    if process.get('type') != 2 or repository.get('type') != 'TfsGit':
        return None
    kind, version = _version(branch)
    query = urllib.parse.urlencode({'path': process['yamlFilename'], 'versionDescriptor.version': version,
                                    'versionDescriptor.versionType': kind, 'includeContent': 'true',
                                    '$format': 'json', 'api-version': API})
    item = dev.ado_get_json(f"{base}/git/repositories/{repository['id']}/items?{query}", timeout=30)
    if not isinstance(item, dict) or not isinstance(item.get('content'), str):
        raise ValueError(f"Could not read {process['yamlFilename']} at {branch}.")
    return item['content']


def cmd_show(args, dev):
    org, name = project(args)
    base = _base(org, name)
    definition = _definition(base, args.pipeline, dev)
    repository = definition.get('repository') or {}
    branch = _ref(args.branch or repository.get('defaultBranch') or 'main')
    text = _yaml(base, definition, branch, dev)
    variables = {key: {'value': '***' if value.get('isSecret') else value.get('value'),
                       'settableAtQueueTime': bool(value.get('allowOverride'))}
                 for key, value in (definition.get('variables') or {}).items()}
    summary = {'id': definition['id'], 'name': definition.get('name'), 'path': definition.get('path'),
               'repository': repository.get('name'), 'defaultBranch': repository.get('defaultBranch'),
               'yaml': (definition.get('process') or {}).get('yamlFilename'), 'parametersAt': branch,
               'parameters': None if text is None else parameters_block(text), 'variables': variables}
    if args.json:
        print(json.dumps(summary, indent=2))
        return 0
    print(f"{summary['name']} ({summary['id']}) in {org}/{name}{summary['path'] or ''}")
    print(f"Repository: {summary['repository']}, default branch {summary['defaultBranch']}")
    if summary['yaml']:
        print(f"YAML: {summary['yaml']}")
    if text is None:
        print('Parameters: not readable (not a YAML pipeline in an Azure Repos repository)')
    else:
        print(f"Parameters at {branch}:\n{summary['parameters']}" if summary['parameters']
              else f'Parameters at {branch}: none')
    for key, value in variables.items():
        print(f"Variable {key} = {value['value']}{' (settable at queue time)' if value['settableAtQueueTime'] else ''}")
    return 0


def _requested(args):
    parameters = {}
    for item in args.param or []:
        key, separator, value = item.partition('=')
        if not separator or not key:
            raise ValueError(f'--param must be NAME=VALUE, not {item!r}.')
        parameters[key] = value
    return parameters


def _mismatches(build, pipeline, ref, commit, parameters):
    """How a queued build differs from the request: pipeline, branch, commit, or a requested parameter."""
    actual = build.get('templateParameters') or {}
    problems = []
    if (build.get('definition') or {}).get('id') != pipeline:
        problems.append(f"pipeline {(build.get('definition') or {}).get('id')} instead of {pipeline}")
    if build.get('sourceBranch') != ref:
        problems.append(f"branch {build.get('sourceBranch')} instead of {ref}")
    if commit and not str(build.get('sourceVersion', '')).lower().startswith(commit.lower()):
        problems.append(f"commit {build.get('sourceVersion')} instead of {commit}")
    problems += [f'{key}={actual.get(key)} instead of {value}' for key, value in parameters.items()
                 if not _same(actual.get(key), value)]
    return problems


def _same(actual, value):
    """ADO returns parameter values as strings, and a boolean may come back as True for a requested true."""
    if value.lower() in ('true', 'false'):
        return str(actual).lower() == value.lower()
    return str(actual) == value


def _cells(line):
    return [cell.strip() for cell in line.strip().strip('|').split('|')]


def _tables(text):
    """Each markdown table as (its nearest heading, header cells, rows of cells)."""
    heading, table, found = '', None, []
    for line in text.replace('\r\n', '\n').split('\n'):
        if line.startswith('#'):
            heading, table = line.lstrip('#').strip(), None
        elif not line.lstrip().startswith('|'):
            table = None
        elif table is None:
            table = (heading, _cells(line), [])
            found.append(table)
        elif not all(set(cell) <= set('-: ') for cell in _cells(line)):
            table[2].append(_cells(line))
    return found


def _valid_grant(row, pipelines, constraints):
    """A grant names a decision, one ORG/PROJECT, definition IDs or else only pr-policy, branches, and
    NAME=VALUE[, VALUE] constraints with no empty name or value."""
    if not row['Decision'] or row['Project'].count('/') != 1 or not row['Branches']:
        return False
    if pipelines != [PR_POLICY] and not (pipelines and all(item.isdigit() for item in pipelines)):
        return False
    return all(key and values and all(values) for key, values in constraints.items())


def grants(text):
    """The rows of the register's `## Standing grants` table, each checked, with its pipelines, branch patterns
    (None for any), and parameter constraints (name to allowed values) parsed."""
    tables = [table for table in _tables(text) if table[0] == 'Standing grants']
    if len(tables) != 1 or tables[0][1] != GRANT_COLUMNS:
        raise ValueError(f"The pipeline register needs one '## Standing grants' table with the columns "
                         f"{', '.join(GRANT_COLUMNS)}.")
    found = []
    for cells in tables[0][2]:
        row = dict(zip(GRANT_COLUMNS, cells))
        pipelines = [item.strip() for item in row.get('Pipelines', '').split(',') if item.strip()]
        constraints = {}
        for item in ([] if row.get('Parameters') == 'any' else row.get('Parameters', '').split(';')):
            key, separator, values = item.strip().partition('=')
            constraints[key.strip()] = [value.strip() for value in values.split(',')] if separator else []
        if len(cells) != len(GRANT_COLUMNS) or not _valid_grant(row, pipelines, constraints):
            raise ValueError(f"Malformed standing grant row: | {' | '.join(cells)} |")
        branches = None if row['Branches'] == 'any' else [item.strip() for item in row['Branches'].split(',')]
        found.append({**row, 'pipelines': pipelines, 'branches': branches, 'constraints': constraints})
    return found


def _covers(grant, org, name, pipeline, ref, parameters, off_branch=None):
    """Whether a standing grant covers this run: its project and pipeline, a branch matching one of its patterns,
    and an explicit allowed value for every parameter it constrains. A run with --commit passes `off_branch`, which
    says why its commit isn't confirmed on the branch ('' when it is); a branch-restricted grant covers it only when
    confirmed, since a commit need not be on the branch it names."""
    branch = ref.removeprefix('refs/heads/')
    return (grant['Project'].casefold() == f'{org}/{name}'.casefold() and str(pipeline) in grant['pipelines']
            and (grant['branches'] is None
                 or any(fnmatch.fnmatchcase(branch, pattern) for pattern in grant['branches']))
            and all(key in parameters and any(_same(parameters[key], value) for value in values)
                    for key, values in grant['constraints'].items())
            and (grant['branches'] is None or off_branch is None or not off_branch()))


def _off_branch(base, pipeline, ref, commit, dev):
    """Why `commit` isn't confirmed on the branch `ref` names, or '' when Azure DevOps' diff from it to that branch,
    in the pipeline's Azure Repos repository, has it as the common commit, so the branch contains it."""
    branch = ref.removeprefix('refs/heads/')
    if branch == ref:
        return f'{ref} is not a branch'
    try:
        repository = _definition(base, pipeline, dev).get('repository') or {}
    except ValueError as error:
        return str(error).rstrip('.')
    if repository.get('type') != 'TfsGit' or not repository.get('id'):
        return f'pipeline {pipeline} does not build from an Azure Repos repository'
    query = urllib.parse.urlencode({'baseVersion': commit, 'baseVersionType': 'commit', 'targetVersion': branch,
                                    'targetVersionType': 'branch', '$top': 1, 'api-version': API})
    diff = dev.ado_get_json(f"{base}/git/repositories/{repository['id']}/diffs/commits?{query}", timeout=30)
    if not isinstance(diff, dict) or not diff.get('baseCommit') or not diff.get('commonCommit'):
        return f'could not confirm {branch} contains {commit}: the read failed, or ADO has no commit with that full SHA'
    if str(diff['baseCommit']).lower() != commit.lower() or diff['commonCommit'] != diff['baseCommit']:
        return f'{branch} does not contain {commit}'
    return ''


def _granted(text, org, name, args, ref, parameters, dev):
    """The standing grant covering this run, with why a branch-restricted grant couldn't cover its --commit ('' when
    a grant covers it or no commit was checked). The commit is checked at most once, and only for a grant it decides."""
    checked = []

    def off_branch():
        if not checked:
            checked.append(_off_branch(_base(org, name), args.pipeline, ref, args.commit, dev))
        return checked[0]
    grant = next((grant for grant in grants(text) if _covers(grant, org, name, args.pipeline, ref, parameters,
                                                            off_branch if args.commit else None)), None)
    return grant, '' if grant or not checked else checked[0]


def _unconfirmed(note):
    return f' ({note}; a branch-restricted grant covers --commit only on its branch)' if note else ''


def _register():
    """The configured `pipelineRegister` path and text, or (None, None) when none is configured."""
    configured = dev_config.load_config().get('pipelineRegister')
    if not configured:
        return None, None
    path = Path(expand_config_path(configured))
    return path, path.read_text(encoding='utf-8-sig')


def _approved(text, decision, pipeline, use=None):
    """The State of the decision's one row, in a register table with Decision, Pipeline, and State columns, when it is
    approved and its Pipeline cell names this pipeline ID; otherwise a ValueError saying why. A standing approval
    covers runs through the grants table, except a standing delegation (its limits cell, after Pipeline, opens
    `Standing delegation`), which a run may use with `use`, the one line saying what this use is; its Pipeline cell may
    instead start with "Any". A numeric `use` names a use already approved in that cell (see `_unbound`)."""
    rows = [dict(zip(header, cells)) for _, header, cells_list in _tables(text)
            if {'Decision', 'Pipeline', 'State'} <= set(header) for cells in cells_list
            if len(cells) == len(header) and cells[header.index('Decision')] == decision]
    if len(rows) != 1:
        raise ValueError(f'--pa {decision}: the register has {len(rows)} decision rows for it, not one.')
    state = rows[0]['State']
    keys = list(rows[0])
    delegation = rows[0][keys[keys.index('Pipeline') + 1]].startswith(DELEGATION) if 'standing' in state.casefold() \
        else False
    if not state.startswith('Approved') or 'standing' in state.casefold() and not delegation:
        raise ValueError(f'--pa {decision} is {state}; --pa takes an approved one-off decision or a standing '
                         f'delegation, and other standing approvals cover runs through the Standing grants table.')
    if delegation and not use:
        raise ValueError(f'--pa {decision} is a standing delegation; add --use N for use N approved in its row, or '
                         '--use "<this use: what it runs, who approved it, when>" for one approved elsewhere; the '
                         'register records it with the run ID.')
    if use and not delegation:
        raise ValueError(f'--use records a use of a standing delegation; {decision} is a one-off decision.')
    if not (re.search(rf'\b{pipeline}\b', rows[0]['Pipeline'])
            or delegation and rows[0]['Pipeline'].casefold().startswith('any')):
        raise ValueError(f'--pa {decision} does not name pipeline {pipeline} in its Pipeline cell.')
    if NUMBER.fullmatch(use or '') and (problem := _unbound(decision, rows[0][keys[keys.index('Pipeline') + 1]],
                                                            int(use))):
        raise ValueError(problem)
    return state


def _unbound(decision, cell, number):
    """Why a run can't bind to use `number` of the delegation's limits cell, or None. Each `Use N` in the cell starts
    an entry that runs to the next one: use N binds when an entry `Use N (approved ...` records its approval and
    nothing records it run, that is no other `Use N` entry (`run`, `spent`, `superseded`, `:`) and no `Used` in its
    approval."""
    marks = list(USE.finditer(cell))
    entries = [cell[mark.end():after.start() if after else len(cell)]
               for mark, after in zip(marks, marks[1:] + [None]) if int(mark[1]) == number]
    approvals = [entry for entry in entries if re.match(r' \(approved\b', entry, re.IGNORECASE)]
    if not approvals:
        return (f'--use {number}: {decision} has no "Use {number} (approved ..." entry; pass the number of a use '
                'approved in its row, or --use "<text>" for one approved elsewhere.')
    if len(approvals) < len(entries) or any(re.search(r'\bUsed\b', entry) for entry in approvals):
        return f'--use {number}: {decision} already records use {number} as run; a new run needs a new approved use.'
    return None


def _note(path, decision, addition):
    """Append `addition` to the decision row's limits cell, the one after Pipeline, in the register at `path`. A
    callable `addition` takes the cell's current text and returns (number, addition), or raises ValueError to write
    nothing; `_note` then returns that number. Refuses when the register changed meanwhile."""
    original = path.read_bytes()
    text = original.decode('utf-8-sig')
    lines, header, found = text.split('\n'), None, []
    for index, line in enumerate(lines):
        if not line.lstrip().startswith('|'):
            header = None
        elif header is None:
            header = _cells(line)
        elif ({'Decision', 'Pipeline', 'State'} <= set(header) and len(_cells(line)) == len(header)
              and _cells(line)[header.index('Decision')] == decision):
            found.append((index, header.index('Pipeline') + 1))
    if len(found) != 1:
        raise ValueError(f'the register has {len(found)} rows for {decision}, not one')
    index, column = found[0]
    number, addition = addition(_cells(lines[index])[column]) if callable(addition) else (None, addition)
    bars = [at for at, char in enumerate(lines[index]) if char == '|']
    end = bars[column + 1]
    lines[index] = f'{lines[index][:end].rstrip()} {addition} {lines[index][end:]}'
    revised = '\n'.join(lines)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(revised.encode('utf-8-sig' if original.startswith(b'\xef\xbb\xbf') else 'utf-8'))
    try:
        if path.read_bytes() != original:
            raise ValueError(f'{path.name} changed while recording the use; nothing written')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return number


def _grant_line(grant):
    return f"{grant['Decision']}{': ' + grant['Condition'] if grant['Condition'] else ''}"


def cmd_allowed(args, dev):
    """Print the standing grant that covers a run and exit 0, or say it is not authorized and exit 1."""
    org, name = project(args)
    path, text = _register()
    if path is None:
        raise ValueError('No pipelineRegister is configured in dev_config.json.')
    ref, parameters = _ref(args.branch), _requested(args)
    for grant in grants(text):
        if PR_POLICY in grant['pipelines'] and grant['Project'].casefold() == f'{org}/{name}'.casefold():
            print(f"PR-policy evaluations: {_grant_line(grant)} (queue them through the PR's policy, "
                  f"not dev pipeline run)")
    grant, note = _granted(text, org, name, args, ref, parameters, dev)
    if grant:
        print(f'Covered by {_grant_line(grant)}')
        return 0
    print(f'not authorized: no standing grant in {path.name} covers pipeline {args.pipeline} on {ref} with these '
          f'parameters{_unconfirmed(note)}; ask for a decision and record it')
    return 1


def _block(lines, index, indent):
    """The lines indented under `lines[index]`, whose own indent is `indent`."""
    found = []
    for line in lines[index + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        found.append(line)
    return found


def _key(lines, key):
    """The value of the first `key:` line in `lines`, unquoted, or None."""
    match = next((found for line in lines if (found := re.match(rf'^\s*-?\s*{key}:\s*(\S.*?)\s*$', line))), None)
    return match[1].strip('\'"') if match else None


def yaml_pools(final_yaml):
    """The agent pool names the expanded YAML's jobs ask for, in order, each once."""
    lines, names = final_yaml.split('\n'), []
    for index, line in enumerate(lines):
        match = POOL.match(line)
        if not match:
            continue
        name = match[2].strip('\'"') if match[2] else _key(_block(lines, index, len(match[1])), 'name')
        # `pool: server` marks an agentless job, which takes no agent pool.
        if name and name != 'server' and name not in names:
            names.append(name)
    return names


def yaml_repositories(final_yaml):
    """(alias, repository name, ref) for each repository resource the expanded YAML declares."""
    lines, found = final_yaml.split('\n'), []
    for index, line in enumerate(lines):
        match = re.match(r'^(\s*)- repository:\s*(\S+)', line)
        if match:
            entry = _block(lines, index, len(match[1]))
            found.append((match[2], _key(entry, 'name'), _key(entry, 'ref')))
    return found


def preview_context(org, final_yaml, pipeline, dev, now=None):
    """Lines naming what a preview passes but a run meets: each pool the jobs use, with its ID and the other
    definitions that queued jobs on it in the last RECENT_DAYS days, and each template repository's ref, flagging a
    tag-only template at another ref."""
    since = (now or datetime.now(timezone.utc)) - timedelta(days=RECENT_DAYS)
    lines, cutoff = [], since.strftime('%Y-%m-%dT%H:%M:%S')
    root = f'{ado_client.project_url(org)}/_apis/distributedtask/pools'
    for name in yaml_pools(final_yaml):
        found = dev.ado_get_json(f'{root}?poolName={urllib.parse.quote(name)}&api-version={API}', timeout=30)
        pools = [pool for pool in (found or {}).get('value', []) if pool.get('name') == name] \
            if isinstance(found, dict) else []
        if len(pools) != 1:
            lines.append(f'Pool {name}: could not be resolved to one pool')
            continue
        requests = dev.ado_get_json(f"{root}/{pools[0]['id']}/jobrequests?api-version={API}", timeout=60)
        users, listed = {}, (requests or {}).get('value', []) if isinstance(requests, dict) else []
        for request in listed:
            definition = request.get('definition') or {}
            if str(request.get('queueTime', ''))[:19] >= cutoff and definition.get('id') != pipeline:
                key = (definition.get('name', '?'), definition.get('id'))
                users[key] = users.get(key, 0) + 1
        ranked = sorted(users.items(), key=lambda item: -item[1])
        shared = ', '.join(f'{label} ({number}) x{count}' for (label, number), count in ranked[:SHOWN]) + (
            f', and {len(ranked) - SHOWN} more' if len(ranked) > SHOWN else '')
        oldest = min((str(request.get('queueTime', '')) for request in listed), default='')
        partial = f' (its job list reaches back only to {oldest[:16]}Z)' if listed and oldest[:19] > cutoff else ''
        lines.append(f"Pool {name} ({pools[0]['id']}): "
                     + (f'also used in the last {RECENT_DAYS} days by {shared}' if ranked
                        else f'no other definition used it in the last {RECENT_DAYS} days'
                        if isinstance(requests, dict) else 'its recent jobs could not be read') + partial)
    for alias, repository, ref in yaml_repositories(final_yaml):
        needed = TAG_ONLY.get((repository or '').casefold())
        lines.append(f"Template {alias}: {repository} at {ref or 'its default branch'}"
                     + (f'; it runs only from {needed}, so the run would fail when its job starts'
                        if needed and ref != needed else ''))
    return lines


def _cancel(base, build, dev):
    """Ask ADO to cancel the build; False when it was not confirmed, including a lost response."""
    try:
        result = dev.ado_patch_json(f'{base}/build/builds/{build}?api-version={API}',
                                    {'status': 'cancelling'})
    except OSError:
        return False
    return isinstance(result, dict)


def cmd_run(args, dev):
    """Validate a run with previewRun, then, without --preview, queue it, re-read it, and cancel any mismatch."""
    org, name = project(args)
    base, ref, parameters = _base(org, name), _ref(args.branch), _requested(args)
    path, text = _register()
    grant, note = _granted(text, org, name, args, ref, parameters, dev) if path and not args.pa else (None, '')
    use = ' '.join((args.use or '').split()).rstrip('.')
    if use and (not args.pa or not path):
        raise ValueError('--use records a use of the standing delegation --pa names, in the configured register.')
    if '|' in use:
        raise ValueError('--use cannot contain "|", which would split the register row.')
    if (named := USE.search(use)) and not NUMBER.fullmatch(use):
        raise ValueError(f'--use text cannot name "{named[0]}", which starts a use entry in the register; to run a use '
                         f'approved in the row, pass its number: --use {named[1]}.')
    authorized = (_grant_line(grant) if grant else f'{args.pa} ({_approved(text, args.pa, args.pipeline, use)})'
                  if path and args.pa
                  else None)
    if path and not authorized and not args.preview:
        terminal.emit_error(f'Not authorized: no standing grant in {path.name} covers pipeline {args.pipeline} on '
                            f'{ref} '
                            f'with these parameters{_unconfirmed(note)}; record a decision and pass --pa <id>. No run '
                            f'was created.')
        return 1
    url = f'{base}/pipelines/{args.pipeline}/runs?api-version={API}'
    self_repository = {'refName': ref, **({'version': args.commit} if args.commit else {})}
    body = {'templateParameters': parameters, 'resources': {'repositories': {'self': self_repository}}}
    where = f"{ref}{' at ' + args.commit if args.commit else ''}"
    preview = dev.ado_post_json(url, {**body, 'previewRun': True})
    if not isinstance(preview, dict) or not isinstance(preview.get('finalYaml'), str):
        terminal.emit_error(f'Pipeline {args.pipeline} rejected the request on {ref}; no run was created.')
        return 1
    if args.yaml:
        print(preview['finalYaml'])
    if args.preview:
        for line in preview_context(org, preview['finalYaml'], args.pipeline, dev):
            print(line)
        coverage = '' if not path else f' Authorized by {authorized}.' if authorized else (
            f' No standing grant covers it{_unconfirmed(note)}.')
        terminal.emit_ok(f'Pipeline {args.pipeline} accepts this request on {where}; preview only, no run was created.'
                         f'{coverage}')
        return 0
    receipt = _receipt(path, args, use, where) if use else None

    def done(status, outcome):
        if receipt:
            receipt(outcome)
        return status

    uncertain = "and it may have created a run; check the pipeline's runs before queueing again."
    try:
        queued = dev.ado_request('POST', url, body, timeout=60)
    except ado_client.AdoError as error:
        terminal.emit_error(f'Queueing pipeline {args.pipeline} failed ({error}); no run was created.')
        return done(1, f'not queued ({error})')
    except OSError as error:
        terminal.emit_error(f'Queueing pipeline {args.pipeline} lost its response ({error}), {uncertain}')
        return done(1, 'queue response lost; check the pipeline runs')
    if not isinstance(queued, dict) or 'id' not in queued:
        terminal.emit_error(f'Queueing pipeline {args.pipeline} returned no run ID, {uncertain}')
        return done(1, 'queued with no run ID returned; check the pipeline runs')
    link = ((queued.get('_links') or {}).get('web') or {}).get('href', '')
    build = dev.ado_get_json(f"{base}/build/builds/{queued['id']}?api-version={API}", timeout=30)
    problems = (['the queued build could not be re-read'] if not isinstance(build, dict)
                else _mismatches(build, args.pipeline, ref, args.commit, parameters))
    if problems:
        cancelled = _cancel(base, queued['id'], dev)
        terminal.emit_error(f"Build {queued['id']} did not match the request ({'; '.join(problems)}); "
                            f"{'cancelled it' if cancelled else 'CANCEL FAILED, cancel it now'}: {link}")
        return done(1, f"run {queued['id']} did not match the request and was "
                       f"{'cancelled' if cancelled else 'NOT cancelled'}")
    terminal.emit_ok(f"Queued pipeline {args.pipeline} build {queued['id']} on {where}: {link}"
                     f"{f' (authorized by {authorized})' if authorized else ''}")
    return done(0, f"queued as run {queued['id']}")


def _receipt(path, args, use, where):
    """Record a standing delegation's use in its register row before submission, and return the function that records
    its outcome there after. A numeric `use` records the run of that approved use; text records a new use, numbered
    after the row's highest."""
    now = datetime.now()
    stamp = f'{now:%B} {now.day}, {now:%H:%M}, recorded by dev pipeline run'

    def entry(cell):
        if not NUMBER.fullmatch(use):
            number = max(map(int, USE.findall(cell)), default=0) + 1
            return number, f'Use {number} ({stamp}): {use}; pipeline {args.pipeline} on {where}.'
        if problem := _unbound(args.pa, cell, int(use)):
            raise ValueError(problem)
        return int(use), f'Use {int(use)} run ({stamp}): pipeline {args.pipeline} on {where}.'
    number = _note(path, args.pa, entry)
    terminal.emit_ok(f'Recorded {args.pa} use {number} in {path.name}.')

    def outcome(text):
        try:
            _note(path, args.pa, f'Use {number}: {text}.')
        except (OSError, ValueError) as error:
            terminal.emit_error(f'Could not record {args.pa} use {number}\'s outcome ({text}) in {path.name}: {error}; '
                                'record it by hand.')
    return outcome


def cmd_cancel(args, dev):
    org, name = project(args)
    if not _cancel(_base(org, name), args.build, dev):
        terminal.emit_error(f'Could not cancel build {args.build}.')
        return 1
    terminal.emit_ok(f'Cancelling build {args.build}.')
    return 0


def main(arguments, dev):
    """Run `dev pipeline show|run|allowed|cancel`."""
    parser = argparse.ArgumentParser(prog='dev pipeline', description='Show, preview, queue, or cancel pipeline runs.')
    actions = parser.add_subparsers(dest='action', required=True)
    show = actions.add_parser('show', help="Print a pipeline's repository, parameters, and variables")
    show.add_argument('pipeline', type=int, help='Pipeline (definition) ID')
    show.add_argument('--branch', '-b', help='Read parameters at this branch (default: the default branch)')
    show.add_argument('--json', action='store_true', help='Print JSON')
    queue = actions.add_parser('run', help='Queue one build after a preview, verify it, and cancel it on mismatch')
    queue.add_argument('pipeline', type=int, help='Pipeline (definition) ID')
    queue.add_argument('--branch', '-b', required=True, help='Source branch (refs/heads/ is added if missing)')
    queue.add_argument('--commit', help='Source commit (default: the branch tip)')
    queue.add_argument('--param', action='append', metavar='NAME=VALUE', help='Template parameter (repeatable)')
    queue.add_argument('--preview', action='store_true', help='Only validate the request; create no run')
    queue.add_argument('--yaml', action='store_true', help='Also print the expanded YAML')
    queue.add_argument('--pa', metavar='DECISION', help='Approved register decision that authorizes this run when no '
                                                       'standing grant covers it: a one-off, or a standing delegation '
                                                       'with --use')
    queue.add_argument('--use', metavar='N|TEXT',
                       help="With a standing delegation's --pa: the number of a use approved in its register row, or, "
                            "for one approved elsewhere, what this use is, who approved it and when; recorded in the "
                            "row with the run ID")
    allowed = actions.add_parser('allowed', help="Print the register's standing grant that covers a run")
    allowed.add_argument('pipeline', type=int, help='Pipeline (definition) ID')
    allowed.add_argument('--branch', '-b', required=True, help='Source branch (refs/heads/ is added if missing)')
    allowed.add_argument('--commit', help='Source commit (default: the branch tip)')
    allowed.add_argument('--param', action='append', metavar='NAME=VALUE', help='Template parameter (repeatable)')
    cancel = actions.add_parser('cancel', help='Cancel a build')
    cancel.add_argument('build', type=int, help='Build (run) ID')
    for action in (show, queue, allowed, cancel):
        action.add_argument('--project', metavar='ORG/PROJECT',
                            help="ADO project (default: this repository's origin, else the only configured one)")
    args = parser.parse_args(arguments)
    try:
        return {'show': cmd_show, 'run': cmd_run, 'allowed': cmd_allowed, 'cancel': cmd_cancel}[args.action](
            args, dev)
    except (OSError, ValueError) as error:
        terminal.emit_error(str(error))
        return 1

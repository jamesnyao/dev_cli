"""`dev pipeline show|run|cancel`: read an Azure Pipelines definition, preview or queue a run, or cancel one.

`run` always validates the request first with the Runs API's `previewRun`, so Azure DevOps expands the YAML and
checks the branch and parameters without creating a run; `--preview` stops there. Otherwise it queues the run,
re-reads the build, and cancels it at once if it differs from the request. Authorization stays with the caller.
"""

import argparse
import json
import re
import subprocess
import urllib.parse


API = '7.1'
PARAMETERS = re.compile(r'^parameters:\s*(#.*)?$')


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


def project(args, dev):
    """The ADO organization and project: --project, else this repository's origin, else the only configured one."""
    if args.project:
        org, _, name = args.project.partition('/')
        if not org or not name or '/' in name:
            raise ValueError('--project must be ORGANIZATION/PROJECT.')
        return org, name
    origin = subprocess.run(['git', 'remote', 'get-url', 'origin'], capture_output=True, text=True, check=False)
    parsed = dev._parse_ado_remote(origin.stdout.strip()) if origin.returncode == 0 else None  # pylint: disable=protected-access
    if parsed:
        return parsed[:2]
    known = sorted({parsed[:2] for parsed in (dev._parse_ado_remote(entry.get('remoteUrl', ''))  # pylint: disable=protected-access
                                              for entry in dev.load_config().get('repos', [])) if parsed})
    if len(known) == 1:
        return known[0]
    listed = ', '.join('/'.join(pair) for pair in known) or 'none configured'
    raise ValueError(f'Choose a project with --project ORGANIZATION/PROJECT ({listed}).')


def _base(org, name):
    return f'https://dev.azure.com/{urllib.parse.quote(org)}/{urllib.parse.quote(name)}/_apis'


def _definition(base, pipeline, dev):
    definition = dev._ado_get_json(f'{base}/build/definitions/{pipeline}?api-version={API}', timeout=30)  # pylint: disable=protected-access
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
    item = dev._ado_get_json(f"{base}/git/repositories/{repository['id']}/items?{query}", timeout=30)  # pylint: disable=protected-access
    if not isinstance(item, dict) or not isinstance(item.get('content'), str):
        raise ValueError(f"Could not read {process['yamlFilename']} at {branch}.")
    return item['content']


def cmd_show(args, dev):
    org, name = project(args, dev)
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


def _cancel(base, build, dev):
    """Ask ADO to cancel the build; False when it was not confirmed, including a lost response."""
    try:
        result = dev._ado_patch_json(f'{base}/build/builds/{build}?api-version={API}',  # pylint: disable=protected-access
                                     {'status': 'cancelling'})
    except OSError:
        return False
    return isinstance(result, dict)


def cmd_run(args, dev):
    """Validate a run with previewRun, then, without --preview, queue it, re-read it, and cancel any mismatch."""
    org, name = project(args, dev)
    base, ref, parameters = _base(org, name), _ref(args.branch), _requested(args)
    url = f'{base}/pipelines/{args.pipeline}/runs?api-version={API}'
    self_repository = {'refName': ref, **({'version': args.commit} if args.commit else {})}
    body = {'templateParameters': parameters, 'resources': {'repositories': {'self': self_repository}}}
    where = f"{ref}{' at ' + args.commit if args.commit else ''}"
    preview = dev._ado_post_json(url, {**body, 'previewRun': True})  # pylint: disable=protected-access
    if not isinstance(preview, dict) or not isinstance(preview.get('finalYaml'), str):
        dev.emit_error(f'Pipeline {args.pipeline} rejected the request on {ref}; no run was created.')
        return 1
    if args.yaml:
        print(preview['finalYaml'])
    if args.preview:
        dev.emit_ok(f'Pipeline {args.pipeline} accepts this request on {where}; preview only, no run was created.')
        return 0
    uncertain = "and it may have created a run; check the pipeline's runs before queueing again."
    try:
        queued = dev._ado_request('POST', url, body, timeout=60)  # pylint: disable=protected-access
    except dev.AdoError as error:
        dev.emit_error(f'Queueing pipeline {args.pipeline} failed ({error}); no run was created.')
        return 1
    except OSError as error:
        dev.emit_error(f'Queueing pipeline {args.pipeline} lost its response ({error}), {uncertain}')
        return 1
    if not isinstance(queued, dict) or 'id' not in queued:
        dev.emit_error(f'Queueing pipeline {args.pipeline} returned no run ID, {uncertain}')
        return 1
    link = ((queued.get('_links') or {}).get('web') or {}).get('href', '')
    build = dev._ado_get_json(f"{base}/build/builds/{queued['id']}?api-version={API}", timeout=30)  # pylint: disable=protected-access
    problems = (['the queued build could not be re-read'] if not isinstance(build, dict)
                else _mismatches(build, args.pipeline, ref, args.commit, parameters))
    if problems:
        cancelled = _cancel(base, queued['id'], dev)
        dev.emit_error(f"Build {queued['id']} did not match the request ({'; '.join(problems)}); "
                       f"{'cancelled it' if cancelled else 'CANCEL FAILED, cancel it now'}: {link}")
        return 1
    dev.emit_ok(f"Queued pipeline {args.pipeline} build {queued['id']} on {where}: {link}")
    return 0


def cmd_cancel(args, dev):
    org, name = project(args, dev)
    if not _cancel(_base(org, name), args.build, dev):
        dev.emit_error(f'Could not cancel build {args.build}.')
        return 1
    dev.emit_ok(f'Cancelling build {args.build}.')
    return 0


def main(arguments, dev):
    """Run `dev pipeline show|run|cancel`."""
    parser = argparse.ArgumentParser(prog='dev pipeline', description='Show, preview, queue, or cancel pipeline runs.')
    actions = parser.add_subparsers(dest='action', required=True)
    show = actions.add_parser('show', help="Print a pipeline's repository, parameters, and variables")
    show.add_argument('pipeline', type=int, help='Pipeline (definition) ID')
    show.add_argument('--branch', '-b', help='Read parameters at this branch (default: the default branch)')
    show.add_argument('--json', action='store_true', help='Print JSON')
    run = actions.add_parser('run', help='Queue one build after a preview, verify it, and cancel it on mismatch')
    run.add_argument('pipeline', type=int, help='Pipeline (definition) ID')
    run.add_argument('--branch', '-b', required=True, help='Source branch (refs/heads/ is added if missing)')
    run.add_argument('--commit', help='Source commit (default: the branch tip)')
    run.add_argument('--param', action='append', metavar='NAME=VALUE', help='Template parameter (repeatable)')
    run.add_argument('--preview', action='store_true', help='Only validate the request; create no run')
    run.add_argument('--yaml', action='store_true', help='Also print the expanded YAML')
    cancel = actions.add_parser('cancel', help='Cancel a build')
    cancel.add_argument('build', type=int, help='Build (run) ID')
    for action in (show, run, cancel):
        action.add_argument('--project', metavar='ORG/PROJECT',
                            help="ADO project (default: this repository's origin, else the only configured one)")
    args = parser.parse_args(arguments)
    try:
        return {'show': cmd_show, 'run': cmd_run, 'cancel': cmd_cancel}[args.action](args, dev)
    except (OSError, ValueError) as error:
        dev.emit_error(str(error))
        return 1

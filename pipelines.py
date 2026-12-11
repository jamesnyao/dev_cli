"""`dev pipeline show|run --preview`: read an Azure Pipelines definition and dry-run a request against it.

Nothing here queues a build: `run` requires `--preview`, which uses the Runs API's `previewRun`, so Azure DevOps
expands the YAML and validates the branch and parameters without creating a run.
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


def cmd_run(args, dev):
    """Dry-run a request: Azure DevOps expands the YAML and validates it, and no run is created."""
    if not args.preview:
        raise ValueError('Queueing is not available yet; add --preview to validate the request without a run.')
    org, name = project(args, dev)
    ref = _ref(args.branch)
    self_repository = {'refName': ref, **({'version': args.commit} if args.commit else {})}
    body = {'previewRun': True, 'templateParameters': _requested(args),
            'resources': {'repositories': {'self': self_repository}}}
    preview = dev._ado_post_json(  # pylint: disable=protected-access
        f'{_base(org, name)}/pipelines/{args.pipeline}/runs?api-version={API}', body)
    if not isinstance(preview, dict) or not isinstance(preview.get('finalYaml'), str):
        dev.emit_error(f'Pipeline {args.pipeline} rejected the request on {ref}; no run was created.')
        return 1
    if args.yaml:
        print(preview['finalYaml'])
    dev.emit_ok(f"Pipeline {args.pipeline} accepts this request on {ref}"
                f"{' at ' + args.commit if args.commit else ''}; preview only, no run was created.")
    return 0


def main(arguments, dev):
    """Run `dev pipeline show|run`."""
    parser = argparse.ArgumentParser(prog='dev pipeline', description='Show a pipeline or preview a run of it.')
    actions = parser.add_subparsers(dest='action', required=True)
    show = actions.add_parser('show', help="Print a pipeline's repository, parameters, and variables")
    show.add_argument('pipeline', type=int, help='Pipeline (definition) ID')
    show.add_argument('--branch', '-b', help='Read parameters at this branch (default: the default branch)')
    show.add_argument('--json', action='store_true', help='Print JSON')
    run = actions.add_parser('run', help='Validate a run request with --preview; creates no run')
    run.add_argument('pipeline', type=int, help='Pipeline (definition) ID')
    run.add_argument('--branch', '-b', required=True, help='Source branch (refs/heads/ is added if missing)')
    run.add_argument('--commit', help='Source commit (default: the branch tip)')
    run.add_argument('--param', action='append', metavar='NAME=VALUE', help='Template parameter (repeatable)')
    run.add_argument('--preview', action='store_true', help='Only validate the request (required for now)')
    run.add_argument('--yaml', action='store_true', help='Also print the expanded YAML')
    for action in (show, run):
        action.add_argument('--project', metavar='ORG/PROJECT',
                            help="ADO project (default: this repository's origin, else the only configured one)")
    args = parser.parse_args(arguments)
    try:
        return {'show': cmd_show, 'run': cmd_run}[args.action](args, dev)
    except (OSError, ValueError) as error:
        dev.emit_error(str(error))
        return 1

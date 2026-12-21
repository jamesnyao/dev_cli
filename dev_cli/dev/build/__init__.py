"""Read Azure DevOps build state, failing timeline records, and logs."""

import argparse
import json
import urllib.parse

from dev_cli.dev import cli  # pylint: disable=cyclic-import
from dev_cli.dev.build import progress as build_progress
from dev_cli.dev.pipeline import API, project


def register(subparsers):
    parser = subparsers.add_parser('build', help='Read Azure DevOps build state and logs')
    parser.add_argument('build_args', nargs=argparse.REMAINDER, help='show|log|progress ... (see dev build -h)')


def run(args):
    return main(args.build_args, cli)


def _get(dev, url, *, text=False):
    return dev._ado_request('GET', f'{url}?api-version={API}', text=text)  # pylint: disable=protected-access


def _records(response, key, description):
    value = response.get(key) if isinstance(response, dict) else None
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError(f'Invalid {description} response')
    return value


def _log_id(record):
    log = record.get('log')
    return log.get('id') if isinstance(log, dict) else None


def _valid_log_id(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _show(args, dev, endpoint, link):
    build = _get(dev, endpoint)
    if (not isinstance(build, dict) or build.get('id') != args.build
            or not isinstance(build.get('status'), str) or not build['status']):
        raise ValueError('Invalid build response')
    status, result = build['status'], build.get('result')
    failures = None
    if status not in ('notStarted', 'postponed'):
        timeline = _records(_get(dev, f'{endpoint}/timeline'), 'records', 'build timeline')
        failures = [{'name': record.get('name'), 'type': record.get('type'), 'log_id': _log_id(record)}
                    for record in timeline if record.get('result') == 'failed']
    if args.json:
        print(json.dumps({'id': args.build, 'name': build.get('buildNumber'), 'status': status, 'result': result,
                          'source': build.get('sourceBranch'), 'commit': build.get('sourceVersion'),
                          'url': link, 'failures': failures}, indent=2))
        return
    print(f"Build {args.build} ({build.get('buildNumber') or 'unnamed'}): "
          f"{status}, result {result or 'not reported'} - {link}")
    if failures is None:
        print('Timeline not available before the build starts.')
    elif not failures:
        print('No failed timeline records.')
    else:
        for record in failures:
            log = f" (log {record['log_id']})" if record['log_id'] is not None else ''
            print(f"  {record['type'] or 'record'}: {record['name'] or 'unnamed'}{log}")


def _log_ids(dev, endpoint, step):
    if step is None:
        records = _records(_get(dev, f'{endpoint}/logs'), 'value', 'build logs')
        ids = [record.get('id') for record in records]
        if not all(_valid_log_id(value) for value in ids) or len(set(ids)) != len(ids):
            raise ValueError('Invalid or repeated build log ID')
        if not ids:
            raise ValueError('No build logs available')
        return sorted(ids)

    name = step.strip().casefold()
    if not name:
        raise ValueError('--step must name a timeline step')
    timeline = _records(_get(dev, f'{endpoint}/timeline'), 'records', 'build timeline')
    matches = [record for record in timeline
               if isinstance(record.get('name'), str) and record['name'].casefold() == name]
    if not matches:
        raise ValueError(f'No timeline record named {step!r}')
    if len(matches) > 1:
        raise ValueError(f'Multiple timeline records named {step!r}; use --log-id or omit --step to read every log')
    log_id = _log_id(matches[0])
    if not _valid_log_id(log_id):
        raise ValueError(f'No log available for timeline record {step!r}')
    return [log_id]


def _log(args, dev, endpoint):
    if args.log_id is not None:
        if not _valid_log_id(args.log_id):
            raise ValueError('--log-id must be a positive integer')
        ids = [args.log_id]
    else:
        ids = _log_ids(dev, endpoint, args.step)
    for log_id in ids:
        try:
            contents = _get(dev, f'{endpoint}/logs/{log_id}', text=True).replace('\r\n', '\n')
        except (OSError, ValueError) as error:
            raise ValueError(f'Log {log_id} unavailable: {error}') from error
        if len(ids) > 1:
            print(f'== Log {log_id} ==')
        print(contents, end='')
        if len(ids) > 1 and not contents.endswith('\n'):
            print()


def _spec(value):
    """BUILD_ID or BUILD_ID:REF_ID as positive integers."""
    parts = value.split(':')
    if len(parts) > 2 or not all(part.isdigit() and int(part) > 0 for part in parts):
        raise argparse.ArgumentTypeError(f'{value!r} is not BUILD_ID or BUILD_ID:REF_ID')
    return int(parts[0]), int(parts[1]) if len(parts) == 2 else None


def _progress(args, dev, project_url):
    failed = False
    for build, reference in args.builds:
        try:
            for line in build_progress.lines(dev, project_url, build, reference, args.until):
                print(line)
        except (OSError, ValueError, KeyError, TypeError) as error:
            dev.emit_error(f'Build {build} progress incomplete: {error}')
            failed = True
    return 1 if failed else 0


def main(arguments, dev):
    """Dispatch read-only build inspection using the standard ADO project and transport."""
    parser = argparse.ArgumentParser(prog='dev build', description='Read Azure DevOps builds and logs.')
    actions = parser.add_subparsers(dest='action', required=True)
    show = actions.add_parser('show', help='Read build status, result, and failed timeline records')
    show.add_argument('--json', action='store_true', help='Print JSON')
    log = actions.add_parser('log', help='Print build logs')
    selector = log.add_mutually_exclusive_group()
    selector.add_argument('--step', help='Print only the log for this unique timeline record name')
    selector.add_argument('--log-id', type=int, metavar='ID', help='Print only the log with this ID')
    progress = actions.add_parser('progress', help='How much longer each running job needs, with its current step')
    progress.add_argument('builds', nargs='+', type=_spec, metavar='BUILD_ID[:REF_ID]',
                          help='Build (run) ID, optionally with the completed run to time it against')
    progress.add_argument('--until', metavar='STEP',
                          help='The step being waited on, by the words of its name (autoninja, run_mb_gen); '
                               'default: the run\'s end')
    for action in (show, log, progress):
        if action is not progress:
            action.add_argument('build', type=int, metavar='BUILD_ID', help='Build (run) ID')
        action.add_argument('--project', metavar='ORG/PROJECT',
                            help="ADO project (default: this repository's origin, else the only configured one)")
    args = parser.parse_args(arguments)
    if args.action == 'progress':
        try:
            org, name = project(args, dev)
        except (OSError, ValueError) as error:
            dev.emit_error(f'Build progress incomplete: {error}')
            return 1
        return _progress(args, dev, f'https://dev.azure.com/{urllib.parse.quote(org, safe="")}/'
                                    f'{urllib.parse.quote(name, safe="")}')
    try:
        if args.build < 1:
            raise ValueError('BUILD_ID must be a positive integer')
        org, name = project(args, dev)
        project_url = f'https://dev.azure.com/{urllib.parse.quote(org, safe="")}/{urllib.parse.quote(name, safe="")}'
        endpoint = f'{project_url}/_apis/build/builds/{args.build}'
        if args.action == 'show':
            _show(args, dev, endpoint, f'{project_url}/_build/results?buildId={args.build}')
        else:
            _log(args, dev, endpoint)
    except (OSError, ValueError) as error:
        dev.emit_error(f'Build {args.build} {args.action} incomplete: {error}')
        return 1
    return 0

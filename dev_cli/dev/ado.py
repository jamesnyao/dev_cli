"""`dev ado`: the PAT, git authentication, token, file and work-item commands.

The Azure DevOps client they share with other families stays in `dev_cli.dev.cli`; call it through `cli` at call time.
"""

import argparse
import getpass
import html
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import urllib.parse
import urllib.request

from dev_cli.core import checkouts
from dev_cli.core import ado_client
from dev_cli.core import dev_config
from dev_cli.core import git_tools
from dev_cli.core import public_names
from dev_cli.core import terminal


def get_ado_pat():
    """Get the stored ADO PAT, or None if not set"""
    if ADO_PAT_FILE.exists():
        return ADO_PAT_FILE.read_text().strip()
    return None


def cmd_ado_set_pat(args):
    """Set the Azure DevOps PAT."""
    pat = args.pat
    if not pat:
        # Prompt for PAT if not provided
        try:
            pat = getpass.getpass("Enter your Azure DevOps PAT: ").strip()
        except EOFError:
            terminal.emit_error("No PAT provided")
            return 1

    if not pat:
        terminal.emit_error("PAT cannot be empty")
        return 1

    ADO_PAT_FILE.parent.mkdir(parents=True, exist_ok=True)
    ADO_PAT_FILE.write_text(pat)
    if sys.platform != 'win32':
        os.chmod(ADO_PAT_FILE, 0o600)

    terminal.emit_ok(f"ADO PAT saved to {ADO_PAT_FILE}")
    print(f"     {terminal.Colors.YELLOW}Note: Keep this file secure and do not commit it.{terminal.Colors.NC}")
    return 0


def cmd_ado_show_pat(args):
    """Show if ADO PAT is configured."""
    pat = get_ado_pat()
    if pat:
        masked = pat[:4] + '*' * (len(pat) - 8) + pat[-4:] if len(pat) > 8 else '****'
        terminal.emit_ok(f"ADO PAT is configured: {masked}")
        print(f"     Stored at: {ADO_PAT_FILE}")
    else:
        print(f"{terminal.Colors.YELLOW}ADO PAT is not configured{terminal.Colors.NC}")
        print("     Run: dev ado set-pat")
    return 0


def cmd_ado_clear_pat(args):
    """Clear the stored ADO PAT."""
    if ADO_PAT_FILE.exists():
        ADO_PAT_FILE.unlink()
        terminal.emit_ok("ADO PAT cleared")
    else:
        print(f"{terminal.Colors.YELLOW}No ADO PAT was configured{terminal.Colors.NC}")
    return 0


def _ado_host_from_url(url):
    """Return the ADO host from a git remote URL, or None if not an ADO host."""
    if not url:
        return None
    url = git_tools.strip_url_credentials(url)
    m = re.match(r'https://([^/]+)/', url)
    if not m:
        return None
    host = m.group(1).lower()
    if host == 'dev.azure.com' or host.endswith('.visualstudio.com'):
        return host
    return None


def _ado_credential_helper_value():
    """Return the git credential.helper value that invokes `dev ado
    credential-helper`.

    Uses an absolute interpreter + dev.py path rather than relying on `dev`
    being on PATH: tools that invoke git internally (notably multi-repo
    checkout managers like gclient) run git with a sanitized PATH that does
    NOT include dev_cli, so a bare `!dev ...` helper would silently fail
    and git would fall back to prompting for a username. We also prefer the
    stable home-linked copy (~/.dev_cli/dev.py) over the currently-running
    script so the helper hits a fast local file instead of a slow
    Windows-mounted path (/mnt/c/...) when invoked from WSL.
    """
    home_copy = Path.home() / '.dev_cli' / 'dev.py'
    legacy_home_copy = Path.home() / 'dev_cli' / 'dev.py'
    dev_py = next(
        (path for path in (home_copy, legacy_home_copy) if path.exists()),
        checkouts.resolve_context(dev_config.SCRIPT_DIR).primary_root / 'dev.py')
    py = shlex.quote(sys.executable or 'python3')
    script = shlex.quote(str(dev_py))
    return f'!{py} {script} ado credential-helper'


def _heal_ado_auth(repo_path):
    """Install a global, host-scoped git credential helper that supplies a fresh
    ADO bearer token on demand. Unlike a static http.extraheader, this re-fetches
    the token via `dev ado token` on every auth challenge, so it AUTO-HEALS when
    the token expires (as long as `az login` is still valid). Tools that invoke
    git internally (e.g. gclient sync, other repo-management wrappers) reuse
    it transparently.

    Returns the host that was healed, or None if the repo has no ADO remote.
    """
    host = _ado_host_from_url(git_tools.get_remote_url(repo_path))
    if not host:
        return None
    base = f'https://{host}'
    quiet = {'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL}
    # Remove any stale static header we may have set previously: a forced
    # extraheader always wins over the credential helper and would send an
    # expired token, defeating auto-heal.
    subprocess.run(['git', 'config', '--global', '--unset-all',
                    f'http.{base}/.extraheader'], **quiet)
    # Reset the helper list for this host. The leading empty entry drops any
    # inherited global helper (e.g. `store`) so an ephemeral token is never
    # cached to ~/.git-credentials and served stale later.
    subprocess.run(['git', 'config', '--global', '--unset-all',
                    f'credential.{base}.helper'], **quiet)
    subprocess.run(['git', 'config', '--global', '--add',
                    f'credential.{base}.helper', ''], **quiet)
    subprocess.run(['git', 'config', '--global', '--add',
                    f'credential.{base}.helper', _ado_credential_helper_value()],
                   **quiet)
    return host


def cmd_ado_git(args):
    """Run a git command with ADO bearer token authentication."""
    git_args = args.git_args
    if git_args and git_args[0] == '--':
        git_args = git_args[1:]
    if not git_args:
        print("Usage: dev ado git <git-command> [args...]")
        print("Example: dev ado git pull")
        return 1

    token = ado_client.get_ado_token()
    if not token:
        terminal.emit_error("Failed to get ADO token. Run: az login")
        return 1

    host = _heal_ado_auth(Path(os.getcwd()).resolve())
    if host:
        terminal.emit_ok(f"Installed auto-refreshing ADO auth for {host}; "
                         "other tools' git invocations will reuse it and re-heal on expiry")

    result = subprocess.run(
        ['git', '-c', f'http.extraheader=Authorization: Bearer {token}'] + git_args)
    return result.returncode


def cmd_ado_credential_helper(args):
    """git credential helper: supply a fresh ADO bearer token on demand.

    Invoked by git (configured via `dev ado git`) as `... credential-helper get`.
    Only `get` produces output; `store`/`erase` are no-ops. Outputs nothing but
    the credential protocol fields so git can parse it cleanly.
    """
    # Drain git's protocol input on stdin so it doesn't see a broken pipe.
    try:
        sys.stdin.read()
    except Exception:
        pass
    if getattr(args, 'op', 'get') != 'get':
        return 0
    token = ado_client.get_ado_token()
    if not token:
        return 1
    sys.stdout.write(f"username=ado\npassword={token}\n")
    return 0


def cmd_ado_token(args):
    """Get an ADO access token (cached)."""
    token = ado_client.get_ado_token()
    if not token:
        terminal.emit_error("Failed to get ADO token. Run: az login")
        return 1
    print(token)
    return 0


def _ado_item_ref(ref):
    for prefix, kind in (('refs/heads/', 'branch'), ('refs/tags/', 'tag')):
        if ref.startswith(prefix) and ref[len(prefix):].strip():
            return kind, ref[len(prefix):]
    if ref.startswith('refs/') or not ref.strip():
        raise ValueError('--ref must name a branch, refs/tags/<tag>, or a full commit SHA')
    return ('commit' if re.fullmatch(r'[0-9a-fA-F]{40}', ref) else 'branch'), ref


def cmd_ado_file(args):
    """Read text or item metadata from an Azure Repos repository without a checkout."""
    from dev_cli.dev import pipeline as pipelines  # pylint: disable=import-outside-toplevel
    try:
        if not args.repository.strip() or not args.path.strip():
            raise ValueError('Repository and item path must not be empty')
        path = '/' + args.path.strip('/')
        params = {'path': path, '$format': 'json', 'api-version': ado_client.ADO_API_VERSION}
        if not args.json:
            params.update(includeContent='true', includeContentMetadata='true')
        kind, version = _ado_item_ref(args.ref) if args.ref is not None else (None, None)
        if kind:
            params.update({'versionDescriptor.version': version, 'versionDescriptor.versionType': kind})
        org, project = pipelines.project(args)
        root = '/'.join(urllib.parse.quote(part, safe='') for part in (org, project))
        repo = urllib.parse.quote(args.repository, safe='')
        item = ado_client.ado_request('GET', f'https://dev.azure.com/{root}/_apis/git/repositories/{repo}/items?'
                                             f'{urllib.parse.urlencode(params)}')
        if (not isinstance(item, dict) or item.get('path') != path
                or not isinstance(item.get('commitId'), str) or not item['commitId']):
            raise ValueError('Invalid Git Item response for the requested path')
        if kind == 'commit' and item['commitId'].casefold() != version.casefold():
            raise ValueError('The returned Git Item did not match the requested commit')
        if args.json:
            print(json.dumps(item, indent=2))
            return 0
        if item.get('isFolder') or item.get('gitObjectType') == 'tree':
            raise ValueError('Item is a directory; use --json for its metadata')
        metadata = item.get('contentMetadata') or {}
        if not isinstance(metadata, dict):
            raise ValueError('Invalid Git Item content metadata')
        if metadata.get('isBinary'):
            raise ValueError('Item is binary; use --json for its metadata')
        content = item.get('content')
        if not isinstance(content, str):
            raise ValueError('Git Item response has no text content')
        sys.stdout.write(content.replace('\r\n', '\n'))
    except (OSError, ValueError) as error:
        terminal.emit_error(f'Cannot read ADO item {args.repository}:{args.path}: {error}')
        return 1
    return 0


def _work_item_id(value):
    """argparse type for an ADO work item ID; one invalid ID would make ADO reject the whole batch."""
    try:
        number = int(value)
    except ValueError:
        number = 0
    if not 1 <= number <= 2**31 - 1:
        raise argparse.ArgumentTypeError(f'invalid work item ID: {value}')
    return number


def cmd_ado_wi(args):
    """Show work items by ID, or the items a flat WIQL query returns, as text or JSON."""
    if args.wi_command == 'update':
        return cmd_ado_wi_update(args)
    from dev_cli.dev import pipeline as pipelines  # pylint: disable=import-outside-toplevel
    try:
        org, project = pipelines.project(args)
        if args.wi_command == 'query':
            if not 1 <= args.top <= 1000:
                raise ValueError('--top must be between 1 and 1000')
            base = f'https://dev.azure.com/{urllib.parse.quote(org)}/{urllib.parse.quote(project)}/_apis/wit'
            result = ado_client.ado_request('POST',
                                            f'{base}/wiql?$top={args.top}&api-version={ado_client.ADO_API_VERSION}',
                                            {'query': args.wiql})
            if not isinstance(result, dict) or result.get('queryResultType') != 'workItem':
                raise ValueError('Only flat WIQL queries (FROM WorkItems) are supported')
            ids = [item['id'] for item in result.get('workItems') or []]
        else:
            ids = list(dict.fromkeys(args.ids))
        rows, missing = read_work_items(org, project, ids) if ids else ([], [])
    except (OSError, ValueError) as error:
        terminal.emit_error(f'Cannot read work items: {error}')
        return 1
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        for row in rows:
            print(f"{row['id']} {row['type']} [{row['state']}] {row['title']}")
            print(f"  {row['assignedTo'] or 'unassigned'} | {row['iteration']} | {row['url']}")
            if row['prs']:
                print(f"  PRs: {', '.join(map(str, row['prs']))}")
        if not rows and not missing:
            print('No work items.')
    if missing:
        terminal.emit_error(f"Not found or not readable: {', '.join(map(str, missing))}")
        return 1
    return 0


WI_MARKDOWN_FIELDS = {'description': 'System.Description', 'repro': 'Microsoft.VSTS.TCM.ReproSteps'}


WI_FIELDS_API = '7.1-preview.3'  # the first version that reads and writes multilineFieldsFormat


def _wi_text_file(path, flag):
    try:
        text = sys.stdin.read() if path == '-' else Path(path).read_text(encoding='utf-8-sig')
    except (OSError, UnicodeError) as error:
        raise ValueError(f'cannot read {flag} {path}: {error}') from error
    if not text.strip():
        raise ValueError(f'{flag} {path} is empty')
    return text


def _wi_update_plan(item, args, texts):
    """The JSON Patch for an update, and the fields it expects to read back. Refuses (ValueError) to switch a field
    that already holds HTML to Markdown without --yes, since ADO can't switch a field back."""
    fields, formats = item.get('fields') or {}, item.get('multilineFieldsFormat') or {}
    ops = [{'op': 'test', 'path': '/rev', 'value': item['rev']}]
    expected = {}
    for flag, text in texts.items():
        field = WI_MARKDOWN_FIELDS[flag]
        current = fields.get(field) or ''
        if current.strip() and (formats.get(field) or 'html').lower() != 'markdown' and not args.yes:
            preview = ' '.join(re.sub(r'<[^>]+>', ' ', current).split())[:300]
            raise ValueError(f'{field} holds HTML that would switch to Markdown for good: "{preview}". '
                             'Pass --yes to convert it')
        ops += [{'op': 'add', 'path': f'/fields/{field}', 'value': text},
                {'op': 'add', 'path': f'/multilineFieldsFormat/{field}', 'value': 'Markdown'}]
        expected[field] = text
    for value, field in ((args.state, 'System.State'), (args.reason, 'System.Reason'),
                         (args.resolved_reason, 'Microsoft.VSTS.Common.ResolvedReason')):
        if value is not None:
            ops.append({'op': 'add', 'path': f'/fields/{field}', 'value': value})
            expected[field] = value
    return ops, expected


def _wi_mismatches(item, expected, markdown):
    """Fields the readback doesn't show as written. Text compares with line endings normalized and HTML entities
    decoded, since ADO stores a Markdown `&` as `&amp;`."""
    fields, formats = item.get('fields') or {}, item.get('multilineFieldsFormat') or {}

    def normal(text):
        return html.unescape(text.replace('\r\n', '\n')).strip()

    wrong = [field for field, value in expected.items() if normal(fields.get(field) or '') != normal(value)]
    return wrong + [f'{field} format' for field in markdown if (formats.get(field) or '').lower() != 'markdown']


def cmd_ado_wi_update(args):
    """Update a work item's Markdown fields, state and reasons, or add a Markdown comment, then read it back."""
    from dev_cli.dev import pipeline as pipelines  # pylint: disable=import-outside-toplevel
    texts = {flag: path for flag, path in (('description', args.description_file), ('repro', args.repro_file)) if path}
    if not texts and args.comment is None and all(value is None for value in (
            args.state, args.reason, args.resolved_reason)):
        terminal.emit_error('Nothing to update: give --description-file, --repro-file, --state, --reason, '
                            '--resolved-reason '
                            'or --comment')
        return 1
    if list(texts.values()).count('-') > 1:
        terminal.emit_error('Only one of --description-file and --repro-file can read stdin')
        return 1
    if args.comment is not None and not args.comment.strip():
        terminal.emit_error('--comment is empty')
        return 1
    try:
        org, project = pipelines.project(args)
        texts = {flag: _wi_text_file(path, f'--{flag}-file') for flag, path in texts.items()}
        if public_names.refuse_teammate_names(*texts.values(), args.comment):
            return 1
        base = f'https://dev.azure.com/{urllib.parse.quote(org)}/{urllib.parse.quote(project)}/_apis/wit/workitems/'
        url = f'{base}{args.id}?api-version={WI_FIELDS_API}'
        item = ado_client.ado_request('GET', url)
        if not isinstance(item, dict) or item.get('id') != args.id or 'rev' not in item:
            raise ValueError(f'could not read work item {args.id}')
        ops, expected = _wi_update_plan(item, args, texts)
        if len(ops) > 1:
            ado_client.ado_request('PATCH', url, ops, content_type='application/json-patch+json')
        comment = None
        if args.comment is not None:
            comment = ado_client.ado_request('POST',
                                             f'{base}{args.id}/comments?format=markdown&api-version=7.1-preview.4',
                                             {'text': args.comment})
            if not isinstance(comment, dict) or not comment.get('id'):
                raise OSError('ADO did not return the new comment')
        readback = ado_client.ado_request('GET', url)
        if not isinstance(readback, dict):
            raise OSError(f'could not read work item {args.id} back')
    except ado_client.AdoError as error:
        terminal.emit_error(f'Work item {args.id} not updated: {error}')
        return 1
    except (OSError, ValueError) as error:
        terminal.emit_error(f'Work item {args.id}: {error}')
        return 1
    wrong = _wi_mismatches(readback, expected, [WI_MARKDOWN_FIELDS[flag] for flag in texts])
    if wrong:
        terminal.emit_error(f"Work item {args.id} reads back differently for: {', '.join(wrong)}")
        return 1
    fields = readback.get('fields') or {}
    print(f"Updated {args.id} {fields.get('System.WorkItemType')} [{fields.get('System.State')}] "
          f"{fields.get('System.Title')} (rev {readback.get('rev')})")
    if comment:
        print(f"  Comment {comment['id']} added")
    print(f"  https://dev.azure.com/{urllib.parse.quote(org)}/{urllib.parse.quote(project)}/_workitems/edit/{args.id}")
    return 0


# The parsers `register` adds, for `git_help` and `run`.
_PARSERS = {}


def register(subparsers):
    """Add `dev ado` and its subcommands to the `dev` parser, as `dev -h` lists them."""
    ado_parser = subparsers.add_parser('ado', help='Azure DevOps integration')
    ado_sub = ado_parser.add_subparsers(dest='ado_command')

    set_pat_p = ado_sub.add_parser('set-pat', help='Set Azure DevOps PAT')
    set_pat_p.add_argument('pat', nargs='?', help='PAT value (will prompt if not provided)')

    ado_sub.add_parser('show-pat', help='Show if PAT is configured')
    ado_sub.add_parser('clear-pat', help='Clear stored PAT')

    # Git owns its options; NUL cannot occur in a real command-line argument.
    git_p = ado_sub.add_parser('git', help='Run git with ADO PAT auth',
                               prefix_chars='\0', add_help=False)
    git_p.add_argument('git_args', nargs=argparse.REMAINDER, help='Git command and arguments')

    ado_sub.add_parser('token', help='Get ADO access token (cached)')

    file_p = ado_sub.add_parser('file', help='Read repository text or Git Item metadata without a checkout')
    file_p.add_argument('repository', help='Azure Repos repository name or ID')
    file_p.add_argument('path', help='Repository-relative item path (Git-style forward slashes)')
    file_p.add_argument('--ref',
                        help='Branch, refs/tags/<tag>, or full commit SHA (default: remote default branch)')
    file_p.add_argument('--project', metavar='ORG/PROJECT',
                        help="ADO project (default: this repository's origin, else the only configured one)")
    file_p.add_argument('--json', action='store_true', help='Print Git Item metadata instead of file content')

    wi_p = ado_sub.add_parser('wi', help='Read work items by ID or flat WIQL query')
    wi_sub = wi_p.add_subparsers(dest='wi_command', required=True)
    wi_show_p = wi_sub.add_parser('show', help='Show work items with state, assignee, iteration, and linked PRs')
    wi_show_p.add_argument('ids', nargs='+', type=_work_item_id, help='Work item IDs')
    wi_query_p = wi_sub.add_parser('query', help='Show the work items a flat WIQL query returns')
    wi_query_p.add_argument('wiql', help='WIQL, e.g. "SELECT [System.Id] FROM WorkItems WHERE ..."')
    wi_query_p.add_argument('--top', type=int, default=50, help='Maximum items (default: 50, at most 1000)')
    wi_update_p = wi_sub.add_parser(
        'update', help='Set Markdown fields, state and reasons, or add a Markdown comment, then read it back',
        description='Markdown fields are stored with ADO\'s native Markdown format. ADO cannot switch a field back '
                    'to HTML, so a field that already holds HTML needs --yes.')
    wi_update_p.add_argument('id', type=_work_item_id, help='Work item ID')
    wi_update_p.add_argument('--description-file', metavar='FILE', help='Markdown for Description ("-" for stdin)')
    wi_update_p.add_argument('--repro-file', metavar='FILE', help='Markdown for Repro Steps ("-" for stdin)')
    wi_update_p.add_argument('--state', help='New state, e.g. Active, Resolved, Closed')
    wi_update_p.add_argument('--reason', help='System.Reason, for a transition that needs one')
    wi_update_p.add_argument('--resolved-reason', help="Resolved Reason, e.g. Fixed, Won't Fix, Duplicate")
    wi_update_p.add_argument('--comment', metavar='MARKDOWN', help='Add a Markdown comment')
    wi_update_p.add_argument('--yes', action='store_true',
                             help='Convert a field that already holds HTML to Markdown (one-way per item)')
    for parser_ in (wi_show_p, wi_query_p, wi_update_p):
        parser_.add_argument('--project', metavar='ORG/PROJECT',
                             help="ADO project (default: this repository's origin, else the only configured one)")
    for parser_ in (wi_show_p, wi_query_p):
        parser_.add_argument('--json', action='store_true',
                             help='Print id, type, state, reason, title, assignedTo, iteration, area, parent, prs, '
                                  'text (Description, plus Repro Steps for a Bug, as plain text), url')

    cred_p = ado_sub.add_parser('credential-helper',
                                help='git credential helper (internal; supplies ADO token)')
    cred_p.add_argument('op', nargs='?', default='get',
                        help='git credential operation (get/store/erase)')
    _PARSERS.update(ado=ado_parser, git=git_p)


def git_help(args):
    """Exit with `dev ado git`'s own help for `dev ado git -h`, before git or the workspace checks run."""
    if (args.ado_command == 'git'
            and args.git_args[:1] in (['-h'], ['--help'])):
        _PARSERS['git'].print_help()
        _PARSERS['git'].exit()


def run(args):
    """Run one `dev ado` subcommand, or print `dev ado`'s help when none was given."""
    cmd_map = {
        'set-pat': cmd_ado_set_pat,
        'show-pat': cmd_ado_show_pat,
        'clear-pat': cmd_ado_clear_pat,
        'git': cmd_ado_git,
        'token': cmd_ado_token,
        'file': cmd_ado_file,
        'wi': cmd_ado_wi,
        'credential-helper': cmd_ado_credential_helper,
    }
    if args.ado_command in cmd_map:
        return cmd_map[args.ado_command](args)
    else:
        _PARSERS['ado'].print_help()
    return 0


ADO_PAT_FILE = dev_config.DEV_TEMP_DIR / 'ado_pat.txt'


def _work_item_text(fields):
    """A work item's written text as plain text: its Description, and for a Bug also Repro Steps, where Bugs usually
    carry it."""
    parts = [fields.get('System.Description')]
    if fields.get('System.WorkItemType') == 'Bug':
        parts.append(fields.get('Microsoft.VSTS.TCM.ReproSteps'))
    return ' '.join(html.unescape(re.sub(r'<[^>]+>', ' ', ' '.join(filter(None, parts)))).split())


def _work_item_row(org, project, item):
    """The fields people read from a work item, plus the PR IDs linked through its native artifact links."""
    fields = item.get('fields') or {}
    prs = []
    for relation in item.get('relations') or []:
        url = urllib.parse.unquote(relation.get('url') or '')
        if relation.get('rel') == 'ArtifactLink' and url.startswith('vstfs:///Git/PullRequestId/'):
            prs.append(int(url.rsplit('/', 1)[-1]))
    return {
        'id': item['id'],
        'type': fields.get('System.WorkItemType'),
        'state': fields.get('System.State'),
        'reason': fields.get('System.Reason'),
        'title': fields.get('System.Title'),
        'assignedTo': (fields.get('System.AssignedTo') or {}).get('displayName'),
        'iteration': fields.get('System.IterationPath'),
        'area': fields.get('System.AreaPath'),
        'parent': fields.get('System.Parent'),
        'prs': sorted(prs),
        'text': _work_item_text(fields),
        'url': f'https://dev.azure.com/{urllib.parse.quote(org)}/{urllib.parse.quote(project)}/_workitems/edit/'
               f'{item["id"]}',
    }


def read_work_items(org, project, ids):
    """Read work items with their relations; raise naming any ID that is missing or not readable."""
    rows = {}
    base = f'https://dev.azure.com/{urllib.parse.quote(org)}/{urllib.parse.quote(project)}/_apis/wit/workitems'
    for start in range(0, len(ids), 200):
        chunk = ids[start:start + 200]
        query = urllib.parse.urlencode({'ids': ','.join(map(str, chunk)), '$expand': 'relations',
                                        'errorPolicy': 'omit', 'api-version': ado_client.ADO_API_VERSION})
        data = ado_client.ado_request('GET', f'{base}?{query}')
        if not isinstance(data, dict) or not isinstance(data.get('value'), list):
            raise ValueError('Invalid work item response')
        for item in data['value']:
            if isinstance(item, dict) and item.get('id') in chunk:
                rows[item['id']] = _work_item_row(org, project, item)
    missing = [work_item_id for work_item_id in ids if work_item_id not in rows]
    return [rows[work_item_id] for work_item_id in ids if work_item_id in rows], missing

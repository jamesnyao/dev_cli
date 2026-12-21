"""Tests for `dev ado`: git authentication, work items and files."""

import argparse
import json
import subprocess
import tempfile
import unittest
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
import dev
from dev_cli.dev import ado
from dev_cli.core import ado_client


class TestAdoGit(unittest.TestCase):

    @patch('dev_cli.core.ado_client.get_ado_token', return_value=None)
    def test_no_token_returns_error(self, mock_token):
        args = argparse.Namespace(git_args=['pull'])
        result = ado.cmd_ado_git(args)
        self.assertEqual(result, 1)

    @patch('dev_cli.core.ado_client.get_ado_token', return_value='test-token')
    def test_no_git_args_returns_error(self, mock_token):
        args = argparse.Namespace(git_args=[])
        result = ado.cmd_ado_git(args)
        self.assertEqual(result, 1)

    @patch('dev_cli.core.ado_client.get_ado_token', return_value='test-token')
    def test_strips_leading_doubledash(self, mock_token):
        args = argparse.Namespace(git_args=['--'])
        result = ado.cmd_ado_git(args)
        self.assertEqual(result, 1)

    @patch('subprocess.run')
    @patch('dev_cli.core.ado_client.get_ado_token', return_value='test-bearer-token')
    def test_runs_git_with_bearer_token(self, mock_token, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout='', stderr='')
        args = argparse.Namespace(git_args=['pull'])
        result = ado.cmd_ado_git(args)
        self.assertEqual(result, 0)
        call_args = mock_run.call_args[0][0]
        self.assertEqual(call_args[0], 'git')
        header_arg = [a for a in call_args if 'Authorization: Bearer' in a]
        self.assertEqual(len(header_arg), 1)
        self.assertIn('test-bearer-token', header_arg[0])
        self.assertIn('pull', call_args)

    @patch('subprocess.run')
    @patch('dev_cli.core.ado_client.get_ado_token', return_value='test-bearer-token')
    def test_passes_extra_git_args(self, mock_token, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout='', stderr='')
        args = argparse.Namespace(git_args=['pull', '--rebase'])
        result = ado.cmd_ado_git(args)
        self.assertEqual(result, 0)
        call_args = mock_run.call_args[0][0]
        self.assertIn('pull', call_args)
        self.assertIn('--rebase', call_args)

    @patch('subprocess.run')
    @patch('dev_cli.core.ado_client.get_ado_token', return_value='test-bearer-token')
    def test_clone_with_url(self, mock_token, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout='', stderr='')
        args = argparse.Namespace(git_args=['clone', 'https://dev.azure.com/org/proj/_git/repo'])
        result = ado.cmd_ado_git(args)
        self.assertEqual(result, 0)
        call_args = mock_run.call_args[0][0]
        self.assertIn('clone', call_args)
        self.assertIn('https://dev.azure.com/org/proj/_git/repo', call_args)


class TestAdoGitCli(unittest.TestCase):

    def setUp(self):
        self.token = self.enterContext(patch('dev_cli.core.ado_client.get_ado_token', return_value='parser-test-token'))
        self.enterContext(patch('dev_cli.dev.ado._heal_ado_auth', return_value=None))
        self.enterContext(patch('dev.trust_claude_workspace'))
        self.enterContext(patch('dev_cli.core.dev_config.get_base_path', return_value='.'))
        self.colors = self.enterContext(patch('dev_cli.core.terminal.Colors.configure'))
        self.run = self.enterContext(patch(
            'subprocess.run', return_value=subprocess.CompletedProcess([], 19)))

    def test_cli_forwards_git_arguments_unchanged(self):
        cases = (
            ('subcommand', [], ['status', '--short'], ['status', '--short']),
            ('directory', [], ['-C', 'repo with spaces', 'status'],
             ['-C', 'repo with spaces', 'status']),
            ('ordered-global-options', [],
             ['--no-pager', '-Couter', '-C', 'inner', '-c', 'example.value=',
              '-c', 'example.other=a "quoted" value', 'log'],
             ['--no-pager', '-Couter', '-C', 'inner', '-c', 'example.value=',
              '-c', 'example.other=a "quoted" value', 'log']),
            ('flag-only', [], ['--version'], ['--version']),
            ('wrapper-color-option', ['--no-color'], ['-C', 'repo', 'status'],
             ['-C', 'repo', 'status']),
            ('git-color-option', [], ['--no-color', 'status'], ['--no-color', 'status']),
            ('wrapper-separator', [], ['--', '-C', 'repo', 'status'], ['-C', 'repo', 'status']),
            ('git-separator', [], ['log', '--', '--help', 'file with spaces'],
             ['log', '--', '--help', 'file with spaces']),
            ('new-git-option', [], ['--future-git-option', 'log'], ['--future-git-option', 'log']),
            ('git-help-after-options', [], ['-C', 'repo', '--help'], ['-C', 'repo', '--help']),
            ('explicit-git-help', [], ['--', '--help'], ['--help']),
        )
        for case, wrapper, arguments, expected in cases:
            with self.subTest(case=case), patch('sys.argv', ['dev', *wrapper, 'ado', 'git', *arguments]):
                self.run.reset_mock()
                self.colors.reset_mock()
                self.assertEqual(dev.main(), 19)
                self.run.assert_called_once_with([
                    'git', '-c', 'http.extraheader=Authorization: Bearer parser-test-token', *expected])
                if wrapper:
                    self.colors.assert_called_once_with(False)
                else:
                    self.colors.assert_not_called()

    def test_cli_rejects_unknown_wrapper_options(self):
        for case, arguments in (
                ('root', ['--unknown-wrapper-option', 'ado', 'git', 'status']),
                ('ado', ['ado', '--unknown-wrapper-option', 'git', 'status']),
                ('other-command', ['repo', 'status', '--unknown-wrapper-option'])):
            with self.subTest(case=case), patch('sys.argv', ['dev', *arguments]), \
                    patch('sys.stderr', new_callable=StringIO) as error:
                with self.assertRaises(SystemExit) as raised:
                    dev.main()
                self.assertEqual(raised.exception.code, 2)
                self.assertIn('unrecognized arguments', error.getvalue())
        self.token.assert_not_called()
        self.run.assert_not_called()

    def test_cli_help_does_not_authenticate(self):
        for option in ('-h', '--help'):
            with self.subTest(option=option), patch('sys.argv', ['dev', 'ado', 'git', option]), \
                    patch('sys.stdout', new_callable=StringIO) as output:
                with self.assertRaises(SystemExit) as raised:
                    dev.main()
                self.assertEqual(raised.exception.code, 0)
                self.assertIn('usage: dev ado git', output.getvalue())
        self.token.assert_not_called()
        self.run.assert_not_called()

    def test_cli_empty_arguments_do_not_authenticate(self):
        for case, arguments in (('empty', []), ('separator-only', ['--'])):
            with self.subTest(case=case), patch('sys.argv', ['dev', 'ado', 'git', *arguments]), \
                    patch('sys.stdout', new_callable=StringIO) as output:
                self.assertEqual(dev.main(), 1)
                self.assertIn('Usage: dev ado git', output.getvalue())
        self.token.assert_not_called()
        self.run.assert_not_called()


class TestCmdAdoWiUpdate(unittest.TestCase):
    """dev ado wi update writes Markdown fields, state and reasons or a comment, then reads the item back."""

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.errors = self.enterContext(patch('sys.stderr', new_callable=StringIO))
        self.item = {'id': 7, 'rev': 4, 'fields': {'System.WorkItemType': 'Bug', 'System.State': 'Active',
                                                  'System.Title': 'Fix it'}, 'multilineFieldsFormat': {}}
        self.calls = []

        def request(method, url, body=None, **kwargs):
            self.calls.append((method, url, body, kwargs.get('content_type')))
            if method == 'PATCH':
                for op in body[1:]:
                    section, field = op['path'].split('/')[1:]
                    self.item.setdefault(section, {})[field] = op['value']
                self.item['rev'] += 1
            if method == 'POST':
                return {'id': 55, 'text': body['text']}
            return json.loads(json.dumps(self.item))

        self.request = self.enterContext(patch('dev_cli.core.ado_client.ado_request', side_effect=request))

    def update(self, **options):
        return ado.cmd_ado_wi(argparse.Namespace(**({
            'wi_command': 'update', 'id': 7, 'description_file': None, 'repro_file': None, 'state': None,
            'reason': None, 'resolved_reason': None, 'comment': None, 'yes': False,
            'project': 'contoso/Team Project'} | options)))

    def write(self, name, text):
        (self.tmp / name).write_text(text, encoding='utf-8')
        return str(self.tmp / name)

    def test_sets_markdown_fields_and_resolution_in_one_guarded_patch_then_reads_back(self):
        self.assertEqual(self.update(description_file=self.write('d.md', '## Symptom\n\n- x\n'),
                                     state='Resolved', resolved_reason='Fixed', comment='Fixed in **!42**'), 0)
        get, patch_, post, readback = self.calls
        self.assertEqual((get[0], patch_[0], post[0], readback[0]), ('GET', 'PATCH', 'POST', 'GET'))
        self.assertIn('/_apis/wit/workitems/7?api-version=7.1-preview.3', patch_[1])
        self.assertEqual(patch_[3], 'application/json-patch+json')
        self.assertEqual(patch_[2], [
            {'op': 'test', 'path': '/rev', 'value': 4},
            {'op': 'add', 'path': '/fields/System.Description', 'value': '## Symptom\n\n- x\n'},
            {'op': 'add', 'path': '/multilineFieldsFormat/System.Description', 'value': 'Markdown'},
            {'op': 'add', 'path': '/fields/System.State', 'value': 'Resolved'},
            {'op': 'add', 'path': '/fields/Microsoft.VSTS.Common.ResolvedReason', 'value': 'Fixed'}])
        self.assertIn('/workitems/7/comments?format=markdown', post[1])
        self.assertIn('Updated 7 Bug [Resolved] Fix it (rev 5)', self.output.getvalue())
        self.assertIn('Comment 55 added', self.output.getvalue())

    def test_existing_html_needs_yes_and_nothing_is_written_without_it(self):
        self.item['fields']['Microsoft.VSTS.TCM.ReproSteps'] = '<div>Open <b>the</b> page</div>'
        repro = self.write('r.md', '1. Open the page\n')
        self.assertEqual(self.update(repro_file=repro), 1)
        self.assertIn('holds HTML that would switch to Markdown for good: "Open the page"', self.errors.getvalue())
        self.assertEqual([call[0] for call in self.calls], ['GET'])
        self.assertEqual(self.update(repro_file=repro, yes=True), 0)
        self.assertEqual(self.item['multilineFieldsFormat']['Microsoft.VSTS.TCM.ReproSteps'], 'Markdown')

    def test_a_readback_that_differs_fails(self):
        def lossy(method, url, body=None, **_):
            if method == 'PATCH':
                return None
            return json.loads(json.dumps(self.item))
        self.request.side_effect = lossy
        self.assertEqual(self.update(state='Closed'), 1)
        self.assertIn('reads back differently for: System.State', self.errors.getvalue())

    def test_an_ampersand_that_ado_stores_as_an_entity_still_reads_back_as_written(self):
        text = '[README](https://x/y?path=README.md&version=GBmain&_a=preview)\n'

        def stores_entities(method, url, body=None, **_):
            if method == 'PATCH':
                self.item['fields']['System.Description'] = body[1]['value'].replace('&', '&amp;')
                self.item['multilineFieldsFormat']['System.Description'] = 'markdown'
            return json.loads(json.dumps(self.item))
        self.request.side_effect = stores_entities
        self.assertEqual(self.update(description_file=self.write('d.md', text)), 0)

    def test_without_project_the_repository_origin_names_it(self):
        origin = subprocess.CompletedProcess([], 0, 'https://dev.azure.com/contoso/Platform/_git/repo\n', '')
        with patch('dev_cli.dev.pipeline.subprocess.run', return_value=origin):
            self.assertEqual(self.update(comment='Done', project=None), 0)
        self.assertTrue(self.calls[0][1].startswith('https://dev.azure.com/contoso/Platform/'), self.calls[0][1])

    def test_inputs_are_checked_before_any_request(self):
        empty = self.write('e.md', '  \n')
        for options, message in (({}, 'Nothing to update'), ({'comment': ' '}, '--comment is empty'),
                                 ({'description_file': empty}, 'is empty'),
                                 ({'description_file': '-', 'repro_file': '-'}, 'can read stdin')):
            with self.subTest(message=message):
                with patch('dev_cli.dev.pipeline.project', return_value=('contoso', 'Team Project')):
                    self.assertEqual(self.update(**options), 1)
                self.assertIn(message, self.errors.getvalue())
        self.assertEqual(self.calls, [])

    def test_text_naming_a_teammate_is_refused_before_any_request(self):
        with patch('dev_cli.core.dev_config.load_config', return_value={'ai': {'team': {'blake': {}}}}), \
                patch('dev_cli.dev.pipeline.project', return_value=('contoso', 'Team Project')):
            self.assertEqual(self.update(description_file=self.write('d.md', 'Blake found it\n')), 1)
            self.assertEqual(self.update(comment='Over to blake'), 1)
        self.assertIn('Not sent: the text names teammates (blake)', self.errors.getvalue())
        self.assertEqual(self.calls, [])

    def test_ado_rejections_are_reported_with_their_detail(self):
        self.request.side_effect = ado_client.AdoError("ADO PATCH failed (400): TF401320: Rule Error for field Resolved "
                                                "Reason", 400)
        self.assertEqual(self.update(state='Resolved'), 1)
        self.assertIn('Work item 7 not updated: ADO PATCH failed (400): TF401320', self.errors.getvalue())


class TestCmdAdoWi(unittest.TestCase):

    def setUp(self):
        self.request = self.enterContext(patch('dev_cli.core.ado_client.ado_request'))
        self.output = self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.errors = self.enterContext(patch('sys.stderr', new_callable=StringIO))
        self.item = {'id': 7, 'fields': {
            'System.WorkItemType': 'Bug', 'System.State': 'Active', 'System.Title': 'Fix it',
            'System.AssignedTo': {'displayName': 'Ada'}, 'System.IterationPath': 'Team\\S1', 'System.Parent': 3,
        }, 'relations': [
            {'rel': 'ArtifactLink', 'url': 'vstfs:///Git/PullRequestId/p%2Fr%2F42'},
            {'rel': 'ArtifactLink', 'url': 'vstfs:///Git/Commit/p%2Fr%2Fabc'},
            {'rel': 'System.LinkTypes.Hierarchy-Reverse', 'url': 'https://x/_apis/wit/workItems/3'},
        ]}

    def run_wi(self, command, **options):
        return ado.cmd_ado_wi(argparse.Namespace(**({
            'wi_command': command, 'ids': [], 'wiql': '', 'top': 50, 'project': 'contoso/Team Project',
            'json': True} | options)))

    def test_text_is_plain_description_and_for_a_bug_also_repro_steps(self):
        fields = {'System.WorkItemType': 'Bug', 'System.Description': '<p>Seen &amp; logged</p>',
                  'Microsoft.VSTS.TCM.ReproSteps': '<div>Open\n<b>it</b></div>'}
        self.assertEqual(ado._work_item_text(fields), 'Seen & logged Open it')
        self.assertEqual(ado._work_item_text({**fields, 'System.WorkItemType': 'Deliverable'}), 'Seen & logged')
        self.assertEqual(ado._work_item_text({'System.WorkItemType': 'Bug'}), '')

    def test_show_reads_relations_and_reports_unreadable_ids(self):
        self.request.return_value = {'value': [self.item, None]}
        self.assertEqual(self.run_wi('show', ids=[7, 8, 7]), 1)
        method, url = self.request.call_args.args
        parsed = urlsplit(url)
        self.assertEqual((method, parsed.path), ('GET', '/contoso/Team%20Project/_apis/wit/workitems'))
        self.assertEqual(parse_qs(parsed.query)['ids'], ['7,8'])
        self.assertEqual(parse_qs(parsed.query)['errorPolicy'], ['omit'])
        [row] = json.loads(self.output.getvalue())
        self.assertEqual((row['id'], row['state'], row['assignedTo'], row['parent'], row['prs']),
                         (7, 'Active', 'Ada', 3, [42]))
        self.assertTrue(row['url'].endswith('/contoso/Team%20Project/_workitems/edit/7'))
        self.assertIn('Not found or not readable: 8', self.errors.getvalue())

    def test_query_reads_flat_wiql_results_and_rejects_link_queries(self):
        self.request.side_effect = [{'queryResultType': 'workItem', 'workItems': [{'id': 7}]},
                                    {'value': [self.item]}]
        self.assertEqual(self.run_wi('query', wiql='SELECT [System.Id] FROM WorkItems', top=5), 0)
        method, url, body = self.request.call_args_list[0].args
        self.assertEqual((method, body), ('POST', {'query': 'SELECT [System.Id] FROM WorkItems'}))
        self.assertIn('$top=5', url)
        self.assertEqual([row['id'] for row in json.loads(self.output.getvalue())], [7])
        self.request.side_effect = [{'queryResultType': 'workItemLink', 'workItemRelations': []}]
        self.assertEqual(self.run_wi('query', wiql='SELECT [System.Id] FROM WorkItemLinks'), 1)
        self.assertIn('Only flat WIQL', self.errors.getvalue())

    def test_cli_rejects_ids_ado_would_fail_the_batch_for(self):
        for bad in ('0', '99999999999', 'x'):
            with self.subTest(bad=bad), patch('sys.argv', ['dev', 'ado', 'wi', 'show', '7', bad]), \
                    patch('dev.trust_claude_workspace'), patch('dev_cli.core.dev_config.get_base_path', return_value='.'), \
                    self.assertRaises(SystemExit) as exit_:
                dev.main()
            self.assertEqual(exit_.exception.code, 2)
            self.assertIn(f'invalid work item ID: {bad}', self.errors.getvalue())
        self.request.assert_not_called()


class TestCmdAdoFile(unittest.TestCase):

    def setUp(self):
        self.request = self.enterContext(patch('dev_cli.core.ado_client.ado_request'))
        self.output = self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.errors = self.enterContext(patch('sys.stderr', new_callable=StringIO))
        self.commit = 'a' * 40
        self.item = {'path': '/folder/a & b.txt', 'commitId': self.commit, 'gitObjectType': 'blob',
                     'content': 'first\r\nsecond'}
        self.request.return_value = self.item

    def read(self, **options):
        return ado.cmd_ado_file(argparse.Namespace(**({
            'repository': 'A repo', 'path': 'folder/a & b.txt', 'project': 'contoso/Team Project',
            'ref': None, 'json': False,
        } | options)))

    def query(self):
        method, url = self.request.call_args.args
        self.assertEqual(method, 'GET')
        parsed = urlsplit(url)
        self.assertEqual(parsed.path, '/contoso/Team%20Project/_apis/git/repositories/A%20repo/items')
        return parse_qs(parsed.query)

    def test_reads_text_without_checkout_using_the_remote_default_when_ref_omitted(self):
        with patch('subprocess.run') as subprocess_run:
            self.assertEqual(self.read(), 0)
        subprocess_run.assert_not_called()
        self.assertEqual(self.output.getvalue(), 'first\nsecond')
        self.assertEqual(self.query(), {
            'path': ['/folder/a & b.txt'], '$format': ['json'], 'api-version': ['7.1'],
            'includeContent': ['true'], 'includeContentMetadata': ['true'],
        })

    def test_encodes_branches_tags_and_full_commit_refs_with_the_right_version_type(self):
        for label, ref, version, kind in (
                ('short branch', 'user/a&b', 'user/a&b', 'branch'),
                ('full branch', 'refs/heads/main', 'main', 'branch'),
                ('tag', 'refs/tags/v1.0', 'v1.0', 'tag'),
                ('commit', self.commit.upper(), self.commit.upper(), 'commit')):
            with self.subTest(label=label):
                self.assertEqual(self.read(ref=ref), 0)
                query = self.query()
                self.assertEqual(query['versionDescriptor.version'], [version])
                self.assertEqual(query['versionDescriptor.versionType'], [kind])

    def test_json_reads_directory_metadata_without_requesting_content(self):
        item = {'path': '/folder', 'commitId': self.commit, 'gitObjectType': 'tree', 'isFolder': True}
        self.request.return_value = item
        self.assertEqual(self.read(path='/folder/', json=True), 0)
        self.assertEqual(json.loads(self.output.getvalue()), item)
        self.assertEqual(self.query(), {'path': ['/folder'], '$format': ['json'], 'api-version': ['7.1']})

    def test_empty_text_file_succeeds_without_added_output(self):
        self.request.return_value = dict(self.item, content='')
        self.assertEqual(self.read(), 0)
        self.assertEqual(self.output.getvalue(), '')
        self.assertEqual(self.errors.getvalue(), '')

    def test_unavailable_or_wrong_file_never_prints_contents(self):
        for label, item, diagnostic in (
                ('wrong commit', dict(self.item, commitId='b' * 40), 'did not match the requested commit'),
                ('wrong path', dict(self.item, path='/other.txt'), 'Invalid Git Item response'),
                ('no text', dict(self.item, content=None), 'has no text content'),
                ('directory', dict(self.item, isFolder=True), 'Item is a directory'),
                ('binary', dict(self.item, contentMetadata={'isBinary': True}), 'Item is binary')):
            with self.subTest(label=label):
                self.request.return_value = item
                self.assertEqual(self.read(ref=self.commit), 1)
                self.assertEqual(self.output.getvalue(), '')
                self.assertIn(diagnostic, self.errors.getvalue())
                self.errors.seek(0)
                self.errors.truncate()
        self.request.side_effect = TimeoutError('read timed out')
        self.assertEqual(self.read(), 1)
        self.assertEqual(self.output.getvalue(), '')
        self.assertIn('read timed out', self.errors.getvalue())

    def test_unsupported_explicit_ref_fails_before_making_a_request(self):
        self.assertEqual(self.read(ref='refs/heads/'), 1)
        self.assertIn('--ref must name a branch', self.errors.getvalue())
        self.request.assert_not_called()

    def test_ado_file_dispatches_repo_path_and_options(self):
        with patch('sys.argv', ['dev', 'ado', 'file', 'repo', '/item', '--ref', 'main',
                               '--project', 'contoso/Project', '--json']), \
                patch('dev.trust_claude_workspace'), patch('dev_cli.core.dev_config.get_base_path', return_value='.'), \
                patch('dev_cli.dev.ado.cmd_ado_file', return_value=7) as dispatch:
            self.assertEqual(dev.main(), 7)
        args = dispatch.call_args.args[0]
        self.assertEqual((args.repository, args.path, args.ref, args.project, args.json),
                         ('repo', '/item', 'main', 'contoso/Project', True))

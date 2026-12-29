"""Tests for `dev pr`: create, describe, diff, policy, show, tag, comments and push."""

import argparse
import json
import os
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timezone
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
import dev
from dev_cli.dev import pr as dev_pr
from dev_cli.core import ado_client
from dev_cli.dev.pr import policies
from dev_cli.dev.work import join as work_join


def setUpModule():
    # Commands here run the real load_config(), which sets the configured user name; later modules expect the default.
    restore = patch.dict('dev_cli.core.user._STATE')
    restore.start()
    unittest.addModuleCleanup(restore.stop)


class TestRequirePr(unittest.TestCase):

    def require(self, context):
        with patch('dev_cli.dev.pr.resolve_pr_context', return_value=context), patch('dev_cli.core.terminal.emit_error') as error:
            return dev_pr._require_pr(argparse.Namespace()), error

    def test_a_failed_lookup_adds_no_second_error(self):
        target, error = self.require(None)
        self.assertIsNone(target)
        error.assert_not_called()

    def test_a_branch_without_a_pr_reports_it(self):
        target, error = self.require(('contoso', 'Platform', 'repo', 'main', None, 'az', None))
        self.assertIsNone(target)
        error.assert_called_once_with('No active PR found for this branch')

    def test_a_resolved_pr_returns_its_location_and_id(self):
        target, error = self.require(('contoso', 'Platform', 'repo', 'main', 42, 'az', None))
        self.assertEqual(target, ('contoso', 'Platform', 'repo', 42))
        error.assert_not_called()


class TestAdoPrMentions(unittest.TestCase):

    URL = 'https://dev.azure.com/contoso/Platform/_git/repo/pullrequest/123'

    def mention(self, text, org='contoso', project='Platform'):
        return dev_pr._ado_pr_mentions(text, org, project)

    def test_same_project_pr_links_become_mentions(self):
        for label, text, expected in (
                ('bare', f'Follows {self.URL}.', 'Follows !123.'),
                ('trailing-slash', f'{self.URL}/', '!123'),
                ('autolink', f'<{self.URL}>', '!123'),
                ('labelled-with-id', f'[PR 123]({self.URL})', '!123'),
                ('labelled', f'Stacked on [the base]({self.URL})', 'Stacked on the base (!123)'),
                ('case-and-user', 'https://me@dev.azure.com/CONTOSO/platform/_git/repo/pullrequest/123', '!123'),
                ('visualstudio', 'https://contoso.visualstudio.com/DefaultCollection/Platform/_git/repo/pullrequest/123',
                 '!123'),
                ('encoded-project', 'https://dev.azure.com/contoso/My%20Project/_git/r/pullrequest/7', '!7')):
            with self.subTest(case=label):
                project = 'My Project' if label == 'encoded-project' else 'Platform'
                self.assertEqual(self.mention(text, project=project), (expected, 1))

    def test_deep_links_other_projects_and_code_are_kept(self):
        for label, text in (
                ('files-deep-link', f'{self.URL}?_a=files&path=/dev.py'),
                ('fragment', f'{self.URL}#discussion'),
                ('deeper-path', f'{self.URL}/files'),
                ('other-project', 'https://dev.azure.com/contoso/Tools/_git/repo/pullrequest/123'),
                ('other-org', 'https://dev.azure.com/fabrikam/Platform/_git/repo/pullrequest/123'),
                ('inline-code', f'`{self.URL}`'),
                ('code-block', f'```\n{self.URL}\n```'),
                ('html-attribute', f'<a href="{self.URL}">x</a>'),
                ('not-a-pr', 'https://dev.azure.com/contoso/Platform/_git/repo/commit/abc')):
            with self.subTest(case=label):
                self.assertEqual(self.mention(text), (text, 0))


class TestPrHistory(unittest.TestCase):
    def thread(self, kind, time, text, deleted=False):
        return {'properties': {'CodeReviewThreadType': {'$value': kind}}, 'publishedDate': time, 'isDeleted': deleted,
                'comments': [{'content': text}]}

    def test_history_keeps_state_changes_oldest_first_and_skips_the_rest(self):
        threads = [self.thread('StatusUpdate', '2026-12-16T21:50:13Z', 'Ada updated the pull request status to Abandoned'),
                   self.thread('IsDraftUpdate', '2026-12-16T18:45:39Z', 'Ada published the pull request.'),
                   self.thread('RefUpdate', '2026-12-16T18:00:00Z', 'The reference was updated.'),
                   self.thread('AutoCompleteUpdate', '2026-12-16T18:46:30Z', 'Ada set auto-complete', deleted=True),
                   {'comments': [{'content': 'A review comment'}]}]
        self.assertEqual([item['text'] for item in dev_pr._pr_history(threads)],
                         ['Ada published the pull request.', 'Ada updated the pull request status to Abandoned'])

    def test_unreadable_threads_print_unknown_not_an_empty_history(self):
        entry = {'id': 1, 'draft': False, 'status': 'active', 'mergeStatus': None, 'mergeCommit': None, 'title': 't',
                 'repository': 'r', 'source': 's', 'sourceCommit': None, 'target': 'm', 'targetCommit': None,
                 'autoComplete': False, 'labels': [], 'workItems': [], 'reviewers': [], 'url': 'u', 'history': None}
        with patch('builtins.print') as printed:
            dev_pr._print_pr_show(entry)
        self.assertIn('  history: unknown (could not read the PR threads)', [call.args[0] for call in printed.call_args_list])


class TestCmdPrLink(unittest.TestCase):

    def test_links_use_each_prs_resolved_repository_and_report_missing_ones(self):
        def resolve(args):
            if args.id == 99:
                return None
            args.resolved_pr = {'title': 'Fix [it]'}
            return ('contoso', 'My Project', {1: 'tools.infra', 2: 'tools'}[args.id], 'b', args.id, 'az', None)

        with patch('dev_cli.dev.pr.resolve_pr_context', side_effect=resolve), \
                patch('sys.stdout', new_callable=StringIO) as out:
            rc = dev_pr.cmd_pr_link(argparse.Namespace(id=1, ids=[2, 1, 99]))
        self.assertEqual(rc, 1)
        self.assertEqual(out.getvalue().splitlines(), [
            r'[PR 1 Fix \[it\]](https://dev.azure.com/contoso/My%20Project/_git/tools.infra/pullrequest/1)',
            r'[PR 2 Fix \[it\]](https://dev.azure.com/contoso/My%20Project/_git/tools/pullrequest/2)'])


class TestCmdPrDesc(unittest.TestCase):

    def setUp(self):
        self.remember = self.enterContext(patch('dev_cli.dev.pr._remember_description'))
        self.pending = self.enterContext(patch('dev_cli.dev.pr._remember_pending'))

    def _make_args(self, **kwargs):
        defaults = dict(description=None, repo=None, branch=None, id=None)
        defaults.update(kwargs)
        return argparse.Namespace(**defaults)

    @patch('dev_cli.core.ado_client.get_ado_token', return_value='fake-token')
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_no_input_reads_description(self, mock_ctx, mock_token):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        pr_json = json.dumps({'description': 'existing desc'}).encode()
        mock_resp = type('R', (), {'read': lambda self: pr_json, '__enter__': lambda self: self, '__exit__': lambda *a: None})()
        with patch('urllib.request.urlopen', return_value=mock_resp):
            rc = dev_pr.cmd_pr_desc(self._make_args())
        self.assertEqual(rc, 0)

    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_no_pr_found_returns_error(self, mock_ctx):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', None, 'az', None)
        rc = dev_pr.cmd_pr_desc(self._make_args())
        self.assertEqual(rc, 1)

    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_empty_description_reads_current(self, mock_ctx):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        pr_json = json.dumps({'description': 'existing desc'}).encode()
        mock_resp = type('R', (), {
            'read': lambda self: pr_json,
            '__enter__': lambda self: self,
            '__exit__': lambda *a: None,
        })()
        with patch('dev_cli.core.ado_client.get_ado_token', return_value='fake-token'), \
             patch('urllib.request.urlopen', return_value=mock_resp):
            rc = dev_pr.cmd_pr_desc(self._make_args(description=[]))
        self.assertEqual(rc, 0)

    @patch('dev_cli.dev.pr._print_pr_description', return_value=0)
    @patch('subprocess.run')
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_description_updates(self, mock_ctx, mock_run, mock_print):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        mock_run.return_value = type('R', (), {'returncode': 0})()
        rc = dev_pr.cmd_pr_desc(self._make_args(description=['new desc']))
        self.assertEqual(rc, 0)
        mock_print.assert_called_once()

    @patch('dev_cli.dev.pr._print_pr_description', return_value=0)
    @patch('subprocess.run')
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_multiline_description_updates(self, mock_ctx, mock_run, mock_print):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        mock_run.return_value = type('R', (), {'returncode': 0})()
        rc = dev_pr.cmd_pr_desc(self._make_args(description=['# Title', 'Body', '', '- item']))
        self.assertEqual(rc, 0)
        mock_print.assert_called_once()

    @patch('dev_cli.dev.pr._print_pr_description', return_value=0)
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_description_pr_links_are_sent_as_mentions(self, mock_ctx, _print):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        sent = []

        def run(cmd, **_kwargs):
            with open(cmd[cmd.index('--description') + 1][1:], encoding='utf-8') as f:
                sent.append(f.read())
            return type('R', (), {'returncode': 0})()

        with patch('subprocess.run', side_effect=run), patch('sys.stdout', new_callable=StringIO):
            dev_pr.cmd_pr_desc(self._make_args(
                description=['Base: https://dev.azure.com/contoso/Platform/_git/repo/pullrequest/41']))
        self.assertEqual(sent, ['Base: !41'])
        self.pending.assert_called_once_with('contoso', 42, 'Base: !41', None)
        self.remember.assert_called_once_with('contoso', 'Platform', 'repo', 42, 'Base: !41', None)

    @patch('dev_cli.dev.pr.resolve_pr_context', return_value=('contoso', 'Platform', 'repo', 'main', 42, 'az', None))
    def test_a_title_alone_is_set_recorded_with_the_live_description_and_warned(self, _ctx):
        live = {'pullRequestId': 42, 'description': 'Body.'}
        with patch('subprocess.run', return_value=type('R', (), {'returncode': 0})()) as run, \
                patch('dev_cli.dev.pr.fetch_pr', return_value=live), patch('dev_cli.dev.pr._print_pr_description', return_value=0), \
                patch('sys.stdout', new_callable=StringIO) as out:
            self.assertEqual(dev_pr.cmd_pr_desc(self._make_args(title='[A] Fix x, add y')), 0)
        command = run.call_args.args[0]
        self.assertEqual(command[command.index('--title') + 1], '[A] Fix x, add y')
        self.assertNotIn('--description', command)
        self.pending.assert_called_once_with('contoso', 42, 'Body.', '[A] Fix x, add y')
        self.remember.assert_called_once_with('contoso', 'Platform', 'repo', 42, 'Body.', '[A] Fix x, add y')
        self.assertIn('Title: the title joins changes (",")', out.getvalue())

    @patch('dev_cli.dev.pr.resolve_pr_context', return_value=('contoso', 'Platform', 'repo', 'main', 42, 'az', None))
    def test_a_description_breaking_an_exact_rule_is_not_sent_and_check_reads_the_live_one(self, _ctx):
        own = {'pullRequestId': 42, 'repository': {'project': {'id': 'pid'}}, 'description': 'Fix it.\n\n'
               'Test run: https://dev.azure.com/contoso/Platform/_build/results?buildId=9'}
        with patch('subprocess.run') as run, patch('sys.stderr', new_callable=StringIO) as err, \
                patch('dev_cli.dev.pr.fetch_pr', return_value=own), \
                patch('dev_cli.dev.pr.policies.fetch_pr_policy_evaluations', return_value=[{'context': {'buildId': 9}}]):
            self.assertEqual(dev_pr.cmd_pr_desc(self._make_args(description=['Fix it \u2014 now.'])), 1)
            run.assert_not_called()
            self.assertIn('an em or en dash', err.getvalue())
            self.assertEqual(dev_pr.cmd_pr_desc(self._make_args(check=True)), 1)
            self.assertIn("test run 9 is one of the PR's own policy runs", err.getvalue())
            with patch('sys.stdout', new_callable=StringIO):
                self.assertEqual(dev_pr.cmd_pr_desc(self._make_args(description=['Fix it.'], check=True)), 0)
        self.remember.assert_not_called()


class TestRememberDescription(unittest.TestCase):
    def test_what_the_tooling_wrote_is_recorded_as_ado_stored_it(self):
        from dev_cli.dev.pr import descriptions  # pylint: disable=import-outside-toplevel
        record = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'record.json'
        with patch.object(descriptions, 'RECORD', record), \
                patch('dev_cli.dev.pr.fetch_pr', return_value={'description': 'Fix it.\r\n'}):
            dev_pr._remember_description('contoso', 'Platform', 'repo', 42, 'Fix it.')
        self.assertEqual(descriptions.written('contoso', 42, record), {descriptions.fingerprint('Fix it.')})

    @patch('dev_cli.dev.pr.resolve_pr_context', return_value=('contoso', 'Platform', 'repo', 'main', 42, 'az', None))
    def test_reviewed_records_the_named_live_text_and_refuses_one_that_changed_since(self, _ctx):
        from dev_cli.dev.pr import descriptions  # pylint: disable=import-outside-toplevel
        record = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'record.json'
        descriptions.remember('contoso', 42, 'Ours.', record, title='[A] Ours')
        live = {'pullRequestId': 42, 'description': 'His.', 'title': '[A] Ours'}
        his = descriptions.fingerprint('His.')
        args = argparse.Namespace(description=None, repo=None, branch=None, id=42)
        with patch.object(descriptions, 'RECORD', record), patch('dev_cli.dev.pr.fetch_pr', return_value=live), \
                patch('sys.stdout', new_callable=StringIO), patch('sys.stderr', new_callable=StringIO) as err:
            for stale in (descriptions.fingerprint('An older edit.')[:12], his[:7]):
                self.assertEqual(dev_pr.cmd_pr_desc(argparse.Namespace(**vars(args), reviewed=[stale])), 1)
            self.assertIn('changed after the review', err.getvalue())
            self.assertEqual(descriptions.written('contoso', 42, record), {descriptions.fingerprint('Ours.')})
            self.assertEqual(dev_pr.cmd_pr_desc(argparse.Namespace(**vars(args), reviewed=[his[:12].upper()])), 0)
        self.assertEqual(descriptions.written('contoso', 42, record), {his})
        self.assertEqual(descriptions.titles('contoso', 42, record), {descriptions.fingerprint('[A] Ours')})


class TestParseBoolArg(unittest.TestCase):

    def test_true_values(self):
        for v in ('true', 'True', 'TRUE', 't', 'yes', 'y', '1'):
            self.assertTrue(dev_pr._parse_bool_arg(v), f"expected True for {v!r}")

    def test_false_values(self):
        for v in ('false', 'False', 'FALSE', 'f', 'no', 'n', '0'):
            self.assertFalse(dev_pr._parse_bool_arg(v), f"expected False for {v!r}")

    def test_none_is_true(self):
        self.assertTrue(dev_pr._parse_bool_arg(None))

    def test_passthrough_bool(self):
        self.assertTrue(dev_pr._parse_bool_arg(True))
        self.assertFalse(dev_pr._parse_bool_arg(False))

    def test_invalid_raises(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            dev_pr._parse_bool_arg('maybe')


class TestCmdPrCreate(unittest.TestCase):

    def _make_args(self, **kwargs):
        defaults = dict(title=None, description_file=None, repo=None,
                        branch=None, id=None, draft=True)
        defaults.update(kwargs)
        return argparse.Namespace(**defaults)

    def _ctx(self):
        return ('contoso', 'Platform', 'repo', 'feature-branch', None,
                'az', lambda *a: (0, 'main'))

    @patch('subprocess.run')
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_default_is_draft_true(self, mock_ctx, mock_run):
        mock_ctx.return_value = self._ctx()
        mock_run.return_value = type('R', (), {'returncode': 0})()
        rc = dev_pr.cmd_pr_create(self._make_args(title='T'))
        self.assertEqual(rc, 0)
        cmd = mock_run.call_args[0][0]
        self.assertIn('--draft', cmd)
        idx = cmd.index('--draft')
        self.assertEqual(cmd[idx + 1], 'true')

    @patch('subprocess.run')
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_draft_false_is_active(self, mock_ctx, mock_run):
        mock_ctx.return_value = self._ctx()
        mock_run.return_value = type('R', (), {'returncode': 0})()
        rc = dev_pr.cmd_pr_create(self._make_args(title='T', draft=False))
        self.assertEqual(rc, 0)
        cmd = mock_run.call_args[0][0]
        self.assertIn('--draft', cmd)
        idx = cmd.index('--draft')
        self.assertEqual(cmd[idx + 1], 'false')

    @patch('subprocess.run')
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_existing_pr_short_circuits(self, mock_ctx, mock_run):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feature-branch', 99,
                                 'az', lambda *a: (0, 'main'))
        rc = dev_pr.cmd_pr_create(self._make_args(title='T'))
        self.assertEqual(rc, 0)
        mock_run.assert_not_called()


class TestNativePrCreate(unittest.TestCase):

    def setUp(self):
        self.remember = self.enterContext(patch('dev_cli.dev.pr._remember_description'))
        self.args = argparse.Namespace(title='Next layer', description_file=None, repo=None,
                                       branch=None, id=None, draft=True, base_pr=42)
        self.git = Mock(return_value=(0, 'Commit title'))
        self.context = self.enterContext(patch('dev_cli.dev.pr.resolve_pr_context', return_value=(
            'contoso', 'Platform', 'repo', 'feature/child', None, 'az', self.git)))
        self.fetch = self.enterContext(patch('dev_cli.dev.pr.fetch_pr'))
        self.post = self.enterContext(patch('dev_cli.core.ado_client.ado_post_json', return_value={'pullRequestId': 99}))
        self.patch = self.enterContext(patch('dev_cli.core.ado_client.ado_patch_json'))
        self.parent = {'pullRequestId': 42, 'status': 'active', 'targetRefName': 'refs/heads/release'}
        self.child = {
            'pullRequestId': 99, 'basePullRequestId': 42, 'sourceRefName': 'refs/heads/feature/child',
            'targetRefName': 'refs/heads/release', 'isDraft': True,
        }
        self.fetch.side_effect = [self.parent, self.child]

    def test_creates_native_draft_against_the_base_ultimate_target(self):
        self.args.description_file = '-'
        with patch('sys.stdin', StringIO('Layer details')), patch('sys.stdout', new_callable=StringIO) as out:
            self.assertEqual(dev_pr.cmd_pr_create(self.args), 0)
        url, body = self.post.call_args.args
        self.assertIn('supportsIterations=true&api-version=7.2-preview.2', url)
        self.assertEqual(body, {
            'sourceRefName': 'refs/heads/feature/child', 'targetRefName': 'refs/heads/release',
            'basePullRequestId': 42, 'title': 'Next layer', 'description': 'Layer details', 'isDraft': True,
        })
        self.assertEqual(self.fetch.call_args.args[-1], 99)
        self.assertIn('/_git/repo/pullrequest/99', out.getvalue())
        self.patch.assert_not_called()

    def test_description_pr_links_are_created_as_mentions(self):
        self.args.description_file = '-'
        text = 'After https://dev.azure.com/contoso/Platform/_git/repo/pullrequest/42'
        with patch('sys.stdin', StringIO(text)), patch('sys.stdout', new_callable=StringIO):
            self.assertEqual(dev_pr.cmd_pr_create(self.args), 0)
        self.assertEqual(self.post.call_args.args[1]['description'], 'After !42')

    def test_native_creation_respects_explicit_active_and_default_title(self):
        self.args.draft = False
        self.args.title = None
        self.parent['status'] = 'completed'
        self.child['isDraft'] = False
        self.assertEqual(dev_pr.cmd_pr_create(self.args), 0)
        self.assertIs(self.post.call_args.args[1]['isDraft'], False)
        self.assertEqual(self.post.call_args.args[1]['title'], 'Commit title')
        self.git.assert_called_once_with('log', '-1', '--format=%s')

    def test_existing_matching_native_pr_is_idempotent(self):
        self.context.return_value = ('contoso', 'Platform', 'repo', 'feature/child', 99, 'az', None)
        self.assertEqual(dev_pr.cmd_pr_create(self.args), 0)
        self.post.assert_not_called()
        self.patch.assert_not_called()

    def test_existing_ordinary_or_different_native_pr_is_not_relinked(self):
        self.context.return_value = ('contoso', 'Platform', 'repo', 'feature/child', 99, 'az', None)
        for label, base_id, target in (
                ('ordinary-pr', None, 'refs/heads/release'),
                ('different-base', 41, 'refs/heads/release'),
                ('different-target', 42, 'refs/heads/other')):
            with self.subTest(case=label):
                self.fetch.side_effect = [
                    self.parent, {'basePullRequestId': base_id, 'targetRefName': target},
                ]
                self.assertEqual(dev_pr.cmd_pr_create(self.args), 1)
        self.post.assert_not_called()
        self.patch.assert_not_called()

    def test_unavailable_or_abandoned_parent_never_creates(self):
        for label, parent in (('unavailable', None), ('malformed', []),
                              ('abandoned', {**self.parent, 'status': 'abandoned'})):
            with self.subTest(case=label):
                self.fetch.side_effect = [parent]
                self.assertEqual(dev_pr.cmd_pr_create(self.args), 1)
        self.post.assert_not_called()

    def test_invalid_base_id_never_reads_or_creates(self):
        for base_id in (0, -1):
            with self.subTest(base_id=base_id):
                self.args.base_pr = base_id
                self.assertEqual(dev_pr.cmd_pr_create(self.args), 1)
        self.fetch.assert_not_called()
        self.post.assert_not_called()

    def test_failed_creation_is_not_reported_as_success(self):
        self.post.return_value = None
        self.assertEqual(dev_pr.cmd_pr_create(self.args), 1)
        self.assertEqual(self.fetch.call_count, 1)
        self.assertEqual(self.post.call_count, 1)

    def test_failed_persisted_verification_reports_created_pr_without_replacing_it(self):
        for label, verified in (('unavailable', None), ('missing-base', {**self.child, 'basePullRequestId': None})):
            with self.subTest(case=label), patch('sys.stderr', new_callable=StringIO) as error:
                self.fetch.side_effect = [self.parent, verified]
                self.assertEqual(dev_pr.cmd_pr_create(self.args), 1)
                self.assertIn('/pullrequest/99', error.getvalue())
        self.patch.assert_not_called()


class TestPrCreateFixSquadCap(unittest.TestCase):
    """A new fix-squad or unclassified PR waits while the open fix-squad PRs reach the cap; other work doesn't."""

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        work = root / 'work.txt'
        work.write_text('# Work In Progress\n\n(2) Found - id: found - owner: Ada\n'
                        '(2) Asked - id: asked - owner: Ada\n(2) Spotted - id: spotted - owner: Ada\n'
                        '(2) Unsorted - id: unsorted - owner: Ada\n', encoding='utf-8')
        (root / 'wip').mkdir()
        for entry, kind in (('found', '- Kind: fix-squad\n'), ('asked', '- Kind: requested\n'),
                            ('spotted', '- Kind: team-found\n'), ('unsorted', '')):
            (root / 'wip' / f'wip-{entry}.md').write_text(
                f'# {entry}\n\n## Work tracking\n\n- Priority: P2\n{kind}- Owner: Ada\n- State: active\n'
                f'- Impact: unproven\n\n## Design and goals\n\nBranch `user/dev/{entry}`.\n', encoding='utf-8')
        self.enterContext(patch('dev_cli.core.dev_config.load_config', return_value={
            'workBoard': 'contoso/Platform', 'workLists': {str(work): 'work'}}))
        self.open_prs = ({11, 12, 13, 14, 15}, set())
        self.reads = []

        def reader(path):
            self.reads.append(path)
            if isinstance(self.open_prs, Exception):
                raise self.open_prs
            return self.open_prs
        self.enterContext(patch('dev_cli.dev.work.join.fix_squad_reader', return_value=reader))
        self.enterContext(patch('dev_cli.dev.pr._remember_description'))
        self.run = self.enterContext(patch('subprocess.run', return_value=Mock(returncode=0)))
        self.error = self.enterContext(patch('dev_cli.core.terminal.emit_error'))
        self.warn = self.enterContext(patch('dev_cli.core.terminal.emit_warn'))

    def create(self, branch, over_cap=None):
        with patch('dev_cli.dev.pr.resolve_pr_context', return_value=(
                'contoso', 'Platform', 'repo', branch, None, 'az', lambda *a: (0, 'main'))):
            return dev_pr.cmd_pr_create(argparse.Namespace(
                title='Fix the cache', description_file=None, repo=None, branch=None, id=None, draft=True,
                over_cap=over_cap), hold=work_join.new_pr_hold)

    def test_fix_squad_work_at_the_cap_is_not_opened(self):
        self.assertEqual(self.create('user/dev/found'), 1)
        self.run.assert_not_called()
        refusal = self.error.call_args.args[0]
        self.assertIn('Kind is fix-squad', refusal)
        self.assertIn('FIXSQUAD HOLD', refusal)
        self.assertIn('--over-cap', refusal)

    def test_a_reason_opens_it_and_is_printed(self):
        self.assertEqual(self.create('user/dev/found', over_cap='the outage fix cannot wait'), 0)
        self.run.assert_called_once()
        self.assertIn('the outage fix cannot wait', self.warn.call_args.args[0])

    def test_work_no_wip_classifies_counts_as_unknown(self):
        for branch in ('user/dev/elsewhere', 'user/dev/unsorted'):
            with self.subTest(branch=branch):
                self.assertEqual(self.create(branch), 1)
                self.assertIn('counts as unknown', self.error.call_args.args[0])
        self.run.assert_not_called()

    def test_a_failed_cap_read_refuses(self):
        self.open_prs = OSError('board unreachable')
        self.assertEqual(self.create('user/dev/found'), 1)
        self.assertIn("couldn't be read (board unreachable)", self.error.call_args.args[0])
        self.run.assert_not_called()

    def test_requested_or_team_found_work_or_room_under_the_cap_opens(self):
        self.assertEqual(self.create('user/dev/asked'), 0)
        self.assertEqual(self.create('user/dev/spotted'), 0)
        self.assertEqual(self.reads, [])
        self.open_prs = ({11, 12, 13, 14}, set())
        self.assertEqual(self.create('user/dev/found'), 0)
        self.assertEqual(self.run.call_count, 3)
        self.error.assert_not_called()


class TestCmdPrStack(unittest.TestCase):

    def setUp(self):
        self.args = argparse.Namespace(id=99, repo=None, branch=None, json=False)
        self.context = self.enterContext(patch('dev_cli.dev.pr.resolve_pr_context', return_value=(
            'contoso', 'Platform', 'repo', 'feature/child', 99, 'az', None)))
        self.stack = {
            'stackId': 7,
            'entries': [
                {'pullRequestId': 42, 'title': 'Parent', 'status': 'completed'},
                {'pullRequestId': 99, 'basePullRequestId': 42, 'title': 'Child',
                 'status': 'active', 'isDraft': True},
            ],
        }
        self.get = self.enterContext(patch('dev_cli.core.ado_client.ado_get_json', return_value=self.stack))
        self.post = self.enterContext(patch('dev_cli.core.ado_client.ado_post_json'))
        self.patch = self.enterContext(patch('dev_cli.core.ado_client.ado_patch_json'))

    def test_lists_native_members_in_server_order_with_full_urls(self):
        with patch('sys.stdout', new_callable=StringIO) as out:
            self.assertEqual(dev_pr.cmd_pr_stack(self.args), 0)
        text = out.getvalue()
        self.assertIn('ADO PR stack 7', text)
        self.assertLess(text.index('Parent'), text.index('Child'))
        self.assertIn('Child (draft)', text)
        self.assertIn('https://dev.azure.com/contoso/Platform/_git/repo/pullrequest/99', text)
        self.assertTrue(self.get.call_args.args[0].endswith('/99/stack?api-version=7.2-preview.1'))
        self.post.assert_not_called()
        self.patch.assert_not_called()

    def test_json_preserves_native_stack_metadata(self):
        self.args.json = True
        with patch('sys.stdout', new_callable=StringIO) as out:
            self.assertEqual(dev_pr.cmd_pr_stack(self.args), 0)
        self.assertEqual(json.loads(out.getvalue()), self.stack)

    def test_standalone_pr_is_explicit(self):
        self.get.return_value = {'entries': []}
        with patch('sys.stdout', new_callable=StringIO) as out:
            self.assertEqual(dev_pr.cmd_pr_stack(self.args), 0)
        self.assertIn('not in a native ADO stack', out.getvalue())

    def test_failed_or_malformed_reads_are_not_standalone_success(self):
        for label, data in (
                ('unavailable', None), ('wrong-entries', {'entries': 'bad'}),
                ('missing-id', {'entries': [{}]}),
                ('missing-stack-id', {'entries': [{'pullRequestId': 99}]})):
            with self.subTest(case=label):
                self.get.return_value = data
                self.assertEqual(dev_pr.cmd_pr_stack(self.args), 1)

    def test_missing_pr_selection_never_calls_api(self):
        self.context.return_value = ('contoso', 'Platform', 'repo', 'feature/child', None, 'az', None)
        self.assertEqual(dev_pr.cmd_pr_stack(self.args), 1)
        self.get.assert_not_called()


class TestCmdPrDiff(unittest.TestCase):

    def test_pr_git_read_preserves_status_and_strips_only_stdout(self):
        response = subprocess.CompletedProcess([], 3, ' origin/main\n', 'not stdout')
        with patch('subprocess.run', return_value=response) as run:
            result = dev_pr._read_pr_git('working repo', 'rev-parse', '--abbrev-ref', 'origin/HEAD')
        self.assertEqual(result, (3, 'origin/main'))
        run.assert_called_once_with(
            ['git', '--no-pager', '-C', 'working repo', 'rev-parse', '--abbrev-ref', 'origin/HEAD'],
            capture_output=True, text=True)

    def _make_args(self, **kwargs):
        defaults = dict(repo=None, branch=None, id=None, diff_args=[])
        defaults.update(kwargs)
        return argparse.Namespace(**defaults)

    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_returns_error_when_no_context(self, mock_ctx):
        mock_ctx.return_value = None
        rc = dev_pr.cmd_pr_diff(self._make_args())
        self.assertEqual(rc, 1)

    @patch('subprocess.run')
    @patch('dev_cli.core.ado_client.get_ado_token', return_value='fake-token')
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_fetches_target_from_pr_api(self, mock_ctx, mock_token, mock_run):
        git_fn = lambda *a: (0, '')
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', git_fn)
        pr_json = json.dumps({'targetRefName': 'refs/heads/main'}).encode()
        mock_resp = type('R', (), {
            'read': lambda self: pr_json,
            '__enter__': lambda self: self,
            '__exit__': lambda *a: None,
        })()
        mock_run.return_value = type('R', (), {'returncode': 0})()
        with patch('urllib.request.urlopen', return_value=mock_resp):
            rc = dev_pr.cmd_pr_diff(self._make_args())
        self.assertEqual(rc, 0)
        diff_call = [c for c in mock_run.call_args_list if 'diff' in c[0][0]]
        self.assertTrue(len(diff_call) > 0)
        self.assertIn('origin/main...HEAD', ' '.join(diff_call[-1][0][0]))

    @patch('subprocess.run')
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_falls_back_to_default_branch(self, mock_ctx, mock_run):
        def git_fn(*cmd_args):
            if 'rev-parse' in cmd_args:
                return 0, 'origin/main'
            return 0, ''
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', None, 'az', git_fn)
        mock_run.return_value = subprocess.CompletedProcess([], 0, stdout='origin/main\n', stderr='')
        rc = dev_pr.cmd_pr_diff(self._make_args())
        self.assertEqual(rc, 0)

    @patch('subprocess.run')
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_id_mode_uses_remote_refs(self, mock_ctx, mock_run):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', None, 'az', None)
        mock_run.return_value = subprocess.CompletedProcess([], 0, stdout='origin/master\n', stderr='')
        rc = dev_pr.cmd_pr_diff(self._make_args())
        self.assertEqual(rc, 0)
        diff_call = [c for c in mock_run.call_args_list if 'diff' in c[0][0]]
        self.assertTrue(len(diff_call) > 0)
        self.assertIn('origin/feat', ' '.join(diff_call[-1][0][0]))

    @patch('subprocess.run')
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_extra_args_passed_to_git_diff(self, mock_ctx, mock_run):
        git_fn = lambda *a: (0, 'origin/main')
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', None, 'az', git_fn)
        mock_run.return_value = subprocess.CompletedProcess([], 0, stdout='origin/main\n', stderr='')
        rc = dev_pr.cmd_pr_diff(self._make_args(diff_args=['--', '--stat']))
        self.assertEqual(rc, 0)
        diff_call = [c for c in mock_run.call_args_list if 'diff' in c[0][0]]
        self.assertTrue(len(diff_call) > 0)
        self.assertIn('--stat', diff_call[-1][0][0])


    @patch('dev_cli.dev.pr.fetch_pr')
    @patch('subprocess.run')
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_reuses_resolved_pr_without_refetch(self, mock_ctx, mock_run, mock_fetch):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', None)
        mock_run.return_value = subprocess.CompletedProcess([], 0, stdout='origin/master\n', stderr='')
        args = self._make_args(resolved_pr={'targetRefName': 'refs/heads/main'})
        rc = dev_pr.cmd_pr_diff(args)
        self.assertEqual(rc, 0)
        mock_fetch.assert_not_called()
        diff_call = [c for c in mock_run.call_args_list if 'diff' in c[0][0]]
        self.assertTrue(len(diff_call) > 0)
        self.assertIn('origin/main...origin/feat', ' '.join(diff_call[-1][0][0]))


class TestCmdPrReviewDoc(unittest.TestCase):
    """dev pr review-doc writes a formatted local review from the reviewers' JSON, or nothing."""

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.errors = self.enterContext(patch('sys.stderr', new_callable=StringIO))
        self.lint = self.enterContext(patch('dev_cli.dev.md.cmd_md', return_value=0))
        self.review = {
            'reviewers': ['Area owner', 'Security'], 'verdict': 'Comment, no blockers', 'risk': 'Low',
            'summary': 'Adds a cache.', 'change': 'Nothing blocks it.',
            'why': 'Builds fetch the tool [from the store](https://x/y) every time.',
            'risks': ['Only one | template line changes.'],
            'comments': [{'label': 'Optional, Low', 'file': 'a/b.yml', 'line': 12, 'text': 'Could you pin it?'}]}

        def resolve(lookup):
            lookup.resolved_pr = {'title': 'Add [cache]', 'sourceRefName': 'refs/heads/user/x/cache',
                                  'targetRefName': 'refs/heads/main', 'createdBy': {'displayName': 'Ada'},
                                  'lastMergeSourceCommit': {'commitId': 'e33c34b108bf2cee'}}
            return ('contoso', 'Platform', 'repo one', 'feature', 5, 'az', None)

        self.resolve = self.enterContext(patch('dev_cli.dev.pr.resolve_pr_context', side_effect=resolve))

    def write(self, review=None):
        path = self.tmp / 'review.json'
        path.write_text(json.dumps(self.review if review is None else review), encoding='utf-8')
        return str(path)

    def run_doc(self, review=None, out='out/5.md'):
        return dev_pr.cmd_pr_review_doc(argparse.Namespace(id=5, input=self.write(review),
                                                        out=out and str(self.tmp / out)))

    def test_writes_the_header_and_every_section_in_order(self):
        self.assertEqual(self.run_doc(), 0)
        self.assertEqual((self.tmp / 'out' / '5.md').read_text(encoding='utf-8'), '''# Review: PR 5

[PR 5 Add \\[cache\\]](https://dev.azure.com/contoso/Platform/_git/repo%20one/pullrequest/5)

- **What it does:** Adds a cache.
- **Verdict:** Comment, no blockers
- **What must change:** Nothing blocks it.

| | |
| --- | --- |
| Author | Ada |
| Repository | repo one, `user/x/cache` → `main` |
| Head | `e33c34b108` |
| Reviewers | Area owner, Security |
| Risk | **Low** |

## Why it's needed

Builds fetch the tool [from the store](https://x/y) every time.

## Risk

- Only one | template line changes.

## Proposed comments

1. Optional, Low, `a/b.yml:12`:

   > Could you pin it?

Nothing has been posted or voted.
''')
        self.assertEqual(list((self.tmp / 'out').iterdir()), [self.tmp / 'out' / '5.md'])
        self.assertNotIn('Review readability', self.errors.getvalue())

    def test_warns_on_long_paragraphs_and_file_refs_outside_the_comments(self):
        review = {**self.review, 'change': 'Drop the retry in src/build/fetch.py:40.',
                  'why': ' '.join(['The store throttles every build that fetches the tool.'] * 8)}
        self.assertEqual(self.run_doc(review), 0)
        warnings = [line for line in self.errors.getvalue().splitlines() if 'Review readability' in line]
        self.assertEqual(len(warnings), 2, warnings)
        self.assertIn('why has a 5-line paragraph', warnings[0])
        self.assertIn('change names src/build/fetch.py:40', warnings[1])

    def test_no_comments_still_ends_with_the_closing_line(self):
        self.assertEqual(self.run_doc({**self.review, 'comments': []}), 0)
        self.assertTrue((self.tmp / 'out' / '5.md').read_text(encoding='utf-8').endswith(
            '## Proposed comments\n\nNone.\n\nNothing has been posted or voted.\n'))

    def test_a_missing_or_malformed_section_writes_nothing_and_reads_no_pr(self):
        cases = ({key: value for key, value in self.review.items() if key != 'why'}, {**self.review, 'extra': 1},
                 {**self.review, 'risk': 'Severe'}, {**self.review, 'summary': 'One.\nTwo.'},
                 {**self.review, 'change': 'One.\nTwo.'},
                 {**self.review, 'risks': []}, {**self.review, 'comments': [{'label': 'Low', 'file': 'a', 'line': 0,
                                                                              'text': 'x'}]})
        for review in cases:
            with self.subTest(review=review):
                self.assertEqual(self.run_doc(review), 1)
        self.assertIn('Review not written', self.errors.getvalue())
        self.assertFalse((self.tmp / 'out').exists())
        self.resolve.assert_not_called()

    def test_lint_failure_keeps_no_file_and_the_folder_comes_from_config(self):
        self.lint.return_value = 1
        self.assertEqual(self.run_doc(), 1)
        self.assertEqual(list((self.tmp / 'out').iterdir()), [])
        self.lint.return_value = 0
        with patch('dev_cli.core.dev_config.load_config', return_value={}):
            self.assertEqual(self.run_doc(out=None), 1)
        self.assertIn('set pr.reviewDir', self.errors.getvalue())
        with patch('dev_cli.core.dev_config.load_config', return_value={'pr': {'reviewDir': str(self.tmp / 'reviews')}}):
            self.assertEqual(self.run_doc(out=None), 0)
        self.assertTrue((self.tmp / 'reviews' / '5.md').exists())


class TestCmdPrPolicy(unittest.TestCase):

    def setUp(self):
        self.pr = {'repository': {'project': {'id': 'project-id'}}}
        self.ctx = self.enterContext(patch('dev_cli.dev.pr.resolve_pr_context', return_value=(
            'contoso', 'Platform', 'repo', 'feature', 42, 'az', None)))
        self.config = self.enterContext(patch('dev_cli.core.dev_config.load_config', return_value={}))
        self.fetch = self.enterContext(patch('dev_cli.dev.pr.policies.fetch_pr_policy_evaluations', return_value=[]))
        self.get = self.enterContext(patch('dev_cli.core.ado_client.ado_get_json'))
        self.post = self.enterContext(patch('dev_cli.core.ado_client.ado_post_json'))
        self.output = self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.errors = self.enterContext(patch('sys.stderr', new_callable=StringIO))

    def _args(self, json_output=False):
        return argparse.Namespace(id=42, repo=None, branch=None, resolved_pr=self.pr, json=json_output)

    @staticmethod
    def _policy(number, status='running', **settings):
        return {
            'evaluationId': f'evaluation-{number}', 'status': status,
            'context': {'buildId': number + 100},
            'configuration': {
                'id': number, 'isEnabled': True, 'isBlocking': True,
                'settings': settings or {'statusGenre': 'ci', 'statusName': f'check-{number}'},
            },
        }

    def test_prints_only_unique_outstanding_run_links_without_detail_requests(self):
        self.fetch.return_value = [
            self._policy(1, 'queued'), self._policy(2, 'running'),
            self._policy(3, 'rejected'), self._policy(4, 'broken'),
            self._policy(5, 'approved'), self._policy(6, 'notApplicable'),
            self._policy(7, minimumApproverCount=2),
            self._policy(8, 'running'), self._policy(1, 'rejected'),
        ]
        self.fetch.return_value[6]['context'] = {}
        self.fetch.return_value[7]['configuration']['isBlocking'] = False
        self.assertEqual(dev_pr.cmd_pr_policy(self._args()), 0)
        self.assertEqual(self.output.getvalue(), ''.join(
            f'https://dev.azure.com/contoso/Platform/_build/results?buildId={build_id}\n'
            for build_id in (101, 102, 103, 104, 108)))
        self.fetch.assert_called_once_with('contoso', 'project-id', 42)
        self.get.assert_not_called()
        self.post.assert_not_called()

    def test_exclusions_match_names_not_substrings_and_skip_disabled_policies(self):
        self.config.return_value = {'pr': {'policyExclude': ['external approval', 'legacy-*']}}
        self.fetch.return_value = [
            self._policy(1, statusName='EXTERNAL APPROVAL'),
            self._policy(2, statusName='external approval tests'),
            self._policy(3, statusName='legacy-lint'),
            self._policy(4), self._policy(5),
        ]
        self.fetch.return_value[-2]['configuration']['isEnabled'] = False
        self.fetch.return_value[-1]['configuration']['isDeleted'] = True
        self.assertEqual(dev_pr.cmd_pr_policy(self._args()), 0)
        self.assertEqual(self.output.getvalue(),
                         'https://dev.azure.com/contoso/Platform/_build/results?buildId=102\n')

    def _wait_args(self, timeout=None, queue=None):
        return argparse.Namespace(id=42, repo=None, branch=None, resolved_pr=self.pr, json=False, wait=True,
                                  timeout=timeout, queue=queue)

    @staticmethod
    def _presence(status, commit):
        return {'evaluationId': 'presence', 'status': status, 'context': {'evaluatedSourceCommit': commit},
                'configuration': {'id': 6017423, 'isEnabled': True, 'isBlocking': True, 'settings': {},
                                  'type': {'displayName': 'Proof Of Presence'}}}

    def test_proof_of_presence_shows_even_when_excluded_until_it_passes_for_the_head(self):
        # 17809434 was rejected at its head d1a039de69 and 17907725 approved at 0318d4b01d (R's 12-17 reads); the
        # private config excludes the policy by name, which keeps it out of readiness views but not out of here.
        self.config.return_value = {'pr': {'policyExclude': ['POP', 'Proof Of Presence']}}
        rejected, passed = 'd1a039de69518be8de9721bec97584b411ddab1d', '0318d4b01d495f73315449751894d2d56d3d2426'
        page = 'https://dev.azure.com/contoso/Platform/_git/repo/pullrequest/42'
        cases = [(rejected, self._presence('rejected', rejected), f'Proof of presence needed (policy rejected): {page}\n'),
                 (passed, self._presence('approved', passed), ''),
                 (rejected, self._presence('approved', passed),
                  f'Proof of presence needed (it passed for 0318d4b01d, not head d1a039de69): {page}\n')]
        for head, presence, printed in cases:
            with self.subTest(status=presence['status'], head=head[:10]):
                self.pr['lastMergeSourceCommit'] = {'commitId': head}
                self.fetch.return_value = [presence]
                self.output.truncate(0)
                self.output.seek(0)
                self.assertEqual(dev_pr.cmd_pr_policy(self._args()), 0)
                self.assertEqual(self.output.getvalue(), printed)
        self.output.truncate(0)
        self.output.seek(0)
        self.assertEqual(dev_pr.cmd_pr_policy(self._args(json_output=True)), 0)
        self.assertEqual([(entry['name'], entry['status']) for entry in json.loads(self.output.getvalue())],
                         [('Proof Of Presence', 'approved')])

    def _build(self, number, status, **context):
        policy = self._policy(number, status, buildDefinitionId=number + 70, displayName=f'Build {number}')
        policy['context'].update(context)
        return policy

    def test_wait_polls_until_blocking_builds_finish_and_ignores_reviewer_policies(self):
        reviewers = self._policy(9, 'queued')  # a non-build policy that only a person can change
        self.fetch.side_effect = [[self._build(1, 'running'), reviewers], [self._build(1, 'approved'), reviewers]]
        with patch('dev_cli.dev.pr.time.sleep') as sleep:
            self.assertEqual(dev_pr.cmd_pr_policy(self._wait_args()), 0)
        sleep.assert_called_once_with(dev_pr.PR_POLICY_WAIT_SECONDS)
        entries = json.loads(self.output.getvalue())
        self.assertEqual([(entry['name'], entry['status'], entry['needsRun']) for entry in entries],
                         [('Build 1', 'approved', False), ('ci/check-9', 'queued', None)])

    def test_wait_fails_on_a_rejected_or_expired_build_and_times_out_with_its_own_code(self):
        for build in (self._build(1, 'rejected'), self._build(1, 'approved', isExpired=True)):
            with self.subTest(status=build['status']):
                self.fetch.side_effect = None
                self.fetch.return_value = [build]
                self.assertEqual(dev_pr.cmd_pr_policy(self._wait_args()), 1)
                self.assertIn('failed or need a run: Build 1', self.errors.getvalue())
        # A pass that ADO still accepts on a newer target isn't a failure.
        self.fetch.return_value = [self._build(1, 'approved', buildIsNotCurrent=True)]
        self.assertEqual(dev_pr.cmd_pr_policy(self._wait_args()), 0)
        self.fetch.return_value = [self._build(1, 'running')]
        with patch('dev_cli.dev.pr.time.sleep') as sleep, patch('dev_cli.dev.pr.time.monotonic', side_effect=[0, 0, 300]):  # 5 min
            self.assertEqual(dev_pr.cmd_pr_policy(self._wait_args(timeout=5)), 2)
        sleep.assert_called_once_with(dev_pr.PR_POLICY_WAIT_SECONDS)
        self.assertIn('Timed out after 5 min; still pending: Build 1', self.errors.getvalue())
        self.assertEqual(json.loads(self.output.getvalue().split('\n]\n')[-2] + '\n]')[0]['status'], 'running')

    def test_wait_gives_a_just_queued_build_a_start_grace_then_reports_it_never_ran(self):
        unstarted = self._build(1, 'queued')
        unstarted['context'] = {}
        self.fetch.return_value = [unstarted]
        grace = dev_pr.PR_POLICY_START_GRACE_SECONDS
        with patch('dev_cli.dev.pr.time.sleep') as sleep, patch('dev_cli.dev.pr.time.monotonic', side_effect=[0, 0, grace]):
            self.assertEqual(dev_pr.cmd_pr_policy(self._wait_args()), 1)
        sleep.assert_called_once_with(dev_pr.PR_POLICY_WAIT_SECONDS)
        self.assertIn('failed or need a run: Build 1', self.errors.getvalue())

    def test_wait_options_are_checked_before_any_read(self):
        self.assertEqual(dev_pr.cmd_pr_policy(self._wait_args(queue=[])), 1)
        no_wait = self._args()
        no_wait.timeout = 5
        self.assertEqual(dev_pr.cmd_pr_policy(no_wait), 1)
        self.assertEqual(dev_pr.cmd_pr_policy(self._wait_args(timeout=0)), 1)
        self.fetch.assert_not_called()

    def test_json_lists_every_included_evaluation_with_its_blocking_flag_and_link(self):
        self.config.return_value = {'pr': {'policyExclude': ['legacy-*']}}
        self.fetch.return_value = [self._policy(1, 'approved'), self._policy(2, 'queued', displayName='Build'),
                                   self._policy(3, statusName='legacy-lint'), self._policy(4, 'notApplicable'),
                                   self._policy(5, 'approved', buildDefinitionId=77, displayName='Accepted',
                                                queueOnSourceUpdateOnly=True, validDuration=720),
                                   self._policy(6, 'approved', buildDefinitionId=78, displayName='Current'),
                                   self._policy(7, 'approved', buildDefinitionId=79, displayName='Expired'),
                                   self._policy(8, 'approved', buildDefinitionId=80, displayName='Immediate',
                                                queueOnSourceUpdateOnly=False, validDuration=0)]
        self.fetch.return_value[1]['context'] = {}
        self.fetch.return_value[1]['configuration']['settings']['buildDefinitionId'] = 76
        self.fetch.return_value[3]['configuration']['isBlocking'] = False
        self.fetch.return_value[4]['context']['buildIsNotCurrent'] = True
        self.fetch.return_value[6]['context'].update(buildIsNotCurrent=True, isExpired=True)
        self.fetch.return_value[7]['context']['buildIsNotCurrent'] = True
        self.assertEqual(dev_pr.cmd_pr_policy(self._args(json_output=True)), 0)
        link = 'https://dev.azure.com/contoso/Platform/_build/results?buildId='

        def entry(name, status, build, definition=None, expired=None, current=None, needs=None, blocks=False,
                  blocking=True):
            return {'name': name, 'status': status, 'blocking': blocking, 'url': build and f'{link}{build}',
                    'definitionId': definition, 'buildId': build, 'expired': expired,
                    'notCurrent': None if current is None else not current, 'needsRun': needs,
                    'blocksCompletion': blocks}

        self.assertEqual(json.loads(self.output.getvalue()), [
            entry('ci/check-1', 'approved', 101),
            entry('Build', 'queued', None, 76, False, True, True, True),
            entry('ci/check-4', 'notApplicable', 104, blocking=False),
            # Not current under a timed expiry that hasn't elapsed: ADO still accepts it, so nothing is needed.
            entry('Accepted', 'approved', 105, 77, False, False, False),
            entry('Current', 'approved', 106, 78, False, True, False),
            # Expired passes and immediate-expiry policies on a newer target block completion even though approved.
            entry('Expired', 'approved', 107, 79, True, False, True, True),
            entry('Immediate', 'approved', 108, 80, True, False, True, True)])
        # A record without a status is an error, never a partial list.
        self.output.truncate(0)
        self.output.seek(0)
        del self.fetch.return_value[0]['status']
        self.assertEqual(dev_pr.cmd_pr_policy(self._args(json_output=True)), 1)
        self.assertEqual(self.output.getvalue(), '')

    def test_unnamed_pipeline_needs_no_build_lookup(self):
        self.config.return_value = {'pr': {'policyExclude': ['external approval']}}
        self.fetch.return_value = [self._policy(1, buildDefinitionId=77)]
        self.assertEqual(dev_pr.cmd_pr_policy(self._args()), 0)
        self.assertEqual(self.output.getvalue(),
                         'https://dev.azure.com/contoso/Platform/_build/results?buildId=101\n')
        self.get.assert_not_called()

    def test_errors_never_look_like_an_empty_successful_list(self):
        for config in ({'pr': []}, {'pr': {'policyExclude': 'skip'}},
                       {'pr': {'policyExclude': ['']}}):
            with self.subTest(config=config):
                self.config.return_value = config
                self.assertEqual(dev_pr.cmd_pr_policy(self._args()), 1)
        self.config.return_value = {}
        self.fetch.side_effect = ValueError('unavailable')
        self.assertEqual(dev_pr.cmd_pr_policy(self._args()), 1)
        self.assertEqual(self.output.getvalue(), '')
        self.assertIn('unavailable', self.errors.getvalue())
        self.post.assert_not_called()

    def test_no_pr_and_missing_project_fail(self):
        self.ctx.return_value = None
        self.assertEqual(dev_pr.cmd_pr_policy(self._args()), 1)
        self.ctx.return_value = ('contoso', 'Platform', 'repo', 'feature', None, 'az', None)
        self.assertEqual(dev_pr.cmd_pr_policy(self._args()), 1)
        self.ctx.return_value = ('contoso', 'Platform', 'repo', 'feature', 42, 'az', None)
        self.pr['repository'] = {}
        self.assertEqual(dev_pr.cmd_pr_policy(self._args()), 1)
        self.fetch.assert_not_called()

    def test_draft_checks_without_runs_and_empty_results_produce_no_links(self):
        for records in ([], [self._policy(1, 'queued'), self._policy(2, 'running')]):
            for record in records:
                record['context'] = {}
            self.fetch.return_value = records
            self.assertEqual(dev_pr.cmd_pr_policy(self._args()), 0)
        self.assertEqual(self.output.getvalue(), '')
        self.get.assert_not_called()
        self.post.assert_not_called()

    def test_evaluation_pagination_uses_project_artifact(self):
        with patch('dev_cli.core.ado_client.ado_request') as get:
            page = [self._policy(i) for i in range(100)]
            get.side_effect = [{'value': page}, {'value': [self._policy(100)]}]
            records = self._real_fetch('contoso', 'project-id', 42)
        self.assertEqual(len(records), 101)
        self.assertEqual(get.call_count, 2)
        query = parse_qs(urlsplit(get.call_args_list[1].args[1]).query)
        self.assertEqual(query['artifactId'], ['vstfs:///CodeReview/CodeReviewId/project-id/42'])
        self.assertEqual(query['$skip'], ['100'])
        self.assertEqual(query['api-version'], ['7.1-preview.1'])

    _real_fetch = staticmethod(policies.fetch_pr_policy_evaluations)

    def test_malformed_evaluation_response_fails(self):
        for response in (None, {}, {'value': None}, {'value': [None]}):
            with self.subTest(response=response), patch('dev_cli.core.ado_client.ado_request', return_value=response):
                with self.assertRaises(ValueError):
                    self._real_fetch('contoso', 'project-id', 42)


class TestCmdPrList(unittest.TestCase):

    def setUp(self):
        self.args = argparse.Namespace(project='contoso/Platform', json=True)
        self.request = self.enterContext(patch('dev_cli.core.ado_client.ado_request'))
        self.enterContext(patch('dev_cli.core.dev_config.load_config', return_value={'pr': {'policyExclude': ['legacy-*']}}))
        self.output = self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.errors = self.enterContext(patch('sys.stderr', new_callable=StringIO))
        self.identity = {'authenticatedUser': {'id': 'current-user'}, 'authorizedUser': {'id': 'different-user'}}

    @staticmethod
    def _pr(pr_id, repo, draft):
        return {
            'pullRequestId': pr_id, 'repository': {'name': repo, 'project': {'id': 'project-id'}},
            'title': f'Change {pr_id}', 'status': 'active', 'isDraft': draft,
            'sourceRefName': 'refs/heads/feature', 'targetRefName': 'refs/heads/main',
            'createdBy': {'id': 'current-user'},
        }

    @staticmethod
    def _policy(evaluation, status, name, **configuration):
        return {'evaluationId': evaluation, 'status': status,
                'configuration': {'settings': {'displayName': name}, **configuration}}

    def test_lists_authenticated_active_prs_across_repos_and_pages_with_policy_counts(self):
        self.request.side_effect = [
            self.identity, {'value': [self._pr(42, 'Client', True)]}, {'value': [self._pr(41, 'Server', False)]},
            {'value': []},
            {'value': [self._policy('a', 'approved', 'lint'), self._policy('b', 'rejected', 'legacy-check'),
                       self._policy('c', 'queued', 'tests'), self._policy('d', 'broken', 'disabled', isEnabled=False)]},
            {'value': [self._policy('e', 'notApplicable', 'other-branch')]},
        ]
        self.assertEqual(dev_pr.cmd_pr_list(self.args), 0)
        self.assertEqual(json.loads(self.output.getvalue()), [
            {'id': 42, 'repository': 'Client', 'title': 'Change 42', 'draft': True,
             'source': 'refs/heads/feature', 'target': 'refs/heads/main',
             'url': 'https://dev.azure.com/contoso/Platform/_git/Client/pullrequest/42',
             'policies': {'approved': 1, 'queued': 1}},
            {'id': 41, 'repository': 'Server', 'title': 'Change 41', 'draft': False,
             'source': 'refs/heads/feature', 'target': 'refs/heads/main',
             'url': 'https://dev.azure.com/contoso/Platform/_git/Server/pullrequest/41', 'policies': {}},
        ])
        calls = self.request.call_args_list
        self.assertTrue(all(call.args[0] == 'GET' for call in calls))
        self.assertEqual(urlsplit(calls[0].args[1]).path, '/contoso/_apis/connectionData')
        for offset, index in enumerate((1, 2, 3)):
            url = urlsplit(calls[index].args[1])
            self.assertEqual(url.path, '/contoso/Platform/_apis/git/pullrequests')
            self.assertEqual(parse_qs(url.query), {
                '$skip': [str(offset)], '$top': ['100'], 'api-version': ['7.1'],
                'searchCriteria.creatorId': ['current-user'], 'searchCriteria.status': ['active'],
            })
        policy = parse_qs(urlsplit(calls[4].args[1]).query)
        self.assertEqual(policy['artifactId'], ['vstfs:///CodeReview/CodeReviewId/project-id/42'])
        self.assertEqual(policy['$skip'], ['0'])

    def test_unavailable_or_overlapping_discovery_page_never_prints_a_complete_list(self):
        page = {'value': [self._pr(42, 'Client', True)]}
        for label, second, diagnostic in (
                ('timeout', TimeoutError('page read timed out'), 'page read timed out'),
                ('overlap', page, 'pagination did not advance'),
                ('missing values', {}, 'Invalid Azure DevOps list')):
            with self.subTest(label=label):
                self.request.side_effect = [self.identity, page, second]
                self.assertEqual(dev_pr.cmd_pr_list(self.args), 1)
                self.assertEqual(self.output.getvalue(), '')
                self.assertIn('Incomplete PR discovery:', self.errors.getvalue())
                self.assertIn(diagnostic, self.errors.getvalue())
                self.errors.seek(0)
                self.errors.truncate()

    def test_rejects_missing_identity_or_unverified_pr_metadata(self):
        pr = self._pr(42, 'Client', True)
        pr.pop('isDraft')
        for label, replies, diagnostic in (
                ('no identity', [dict(self.identity, authenticatedUser={})], 'authenticated Azure DevOps user'),
                ('unknown draft', [self.identity, {'value': [pr]}, {'value': []}], 'Incomplete metadata'),
                ('wrong author', [self.identity, {'value': [dict(pr, isDraft=True, createdBy={'id': 'other'})]},
                                  {'value': []}], 'did not match the active-author query')):
            with self.subTest(label=label):
                self.request.side_effect = replies
                self.assertEqual(dev_pr.cmd_pr_list(self.args), 1)
                self.assertEqual(self.output.getvalue(), '')
                self.assertIn(diagnostic, self.errors.getvalue())
                self.errors.seek(0)
                self.errors.truncate()

    def test_incomplete_policy_lookup_keeps_prs_but_never_reports_partial_counts(self):
        self.request.side_effect = [
            self.identity, {'value': [self._pr(42, 'Client', True), self._pr(41, 'Server', False)]}, {'value': []},
            {'value': [self._policy(f'check-{i}', 'approved', 'lint') for i in range(100)]},
            TimeoutError('policy page timed out'), {'value': [self._policy('running', 'running', 'tests')]},
        ]
        self.assertEqual(dev_pr.cmd_pr_list(self.args), 1)
        self.assertEqual([(row['id'], row['policies']) for row in json.loads(self.output.getvalue())],
                         [(42, None), (41, {'running': 1})])
        self.assertIn('PR 42 policy summary unavailable: policy page timed out', self.errors.getvalue())

    def test_without_project_the_repository_origin_names_it(self):
        self.args.project = None
        self.request.side_effect = [self.identity, {'value': []}]
        origin = subprocess.CompletedProcess([], 0, 'https://dev.azure.com/contoso/Platform/_git/repo\n', '')
        with patch('dev_cli.dev.pipeline.subprocess.run', return_value=origin):
            self.assertEqual(dev_pr.cmd_pr_list(self.args), 0)
        self.assertIn('https://dev.azure.com/contoso/Platform/', self.request.call_args_list[1].args[1])

    def test_empty_list_distinguishes_verified_no_owned_prs(self):
        self.request.side_effect = [self.identity, {'value': []}]
        self.assertEqual(dev_pr.cmd_pr_list(self.args), 0)
        self.assertEqual(json.loads(self.output.getvalue()), [])
        self.assertEqual(self.errors.getvalue(), '')

    def test_text_reports_draft_state_and_no_policy_evaluations(self):
        self.args.json = False
        self.request.side_effect = [
            self.identity, {'value': [self._pr(42, 'Client', True)]}, {'value': []}, {'value': []},
        ]
        self.assertEqual(dev_pr.cmd_pr_list(self.args), 0)
        line = self.output.getvalue()
        self.assertIn('Client PR 42 [draft]', line)
        self.assertIn('policies: no evaluations', line)


class TestCmdPrTag(unittest.TestCase):

    def setUp(self):
        self.enterContext(patch('dev_cli.dev.pr.resolve_pr_context', return_value=(
            'contoso', 'Platform', 'repo', 'feature', 42, 'az', None)))
        self.names = self.enterContext(patch('dev_cli.dev.pr._pr_tag_names', return_value={'working', 'feature'}))
        self.post = self.enterContext(patch('dev_cli.core.ado_client.ado_post_json', return_value={'name': 'done'}))
        self.delete = self.enterContext(patch('dev_cli.dev.pr._delete_pr_tag'))
        self.output = self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.errors = self.enterContext(patch('sys.stderr', new_callable=StringIO))

    @staticmethod
    def _args(**kwargs):
        return argparse.Namespace(**dict(
            {'id': 42, 'repo': None, 'branch': None, 'json': True,
             'add': None, 'remove': None, 'expect': None}, **kwargs))

    def test_list_is_read_only(self):
        self.assertEqual(dev_pr.cmd_pr_tag(self._args()), 0)
        self.assertEqual(json.loads(self.output.getvalue()), ['feature', 'working'])
        self.post.assert_not_called()
        self.delete.assert_not_called()

    def test_transition_preserves_unrelated_tags_and_verifies_result(self):
        self.names.side_effect = [
            {'working', 'feature'}, {'working', 'done', 'feature'}, {'done', 'feature'}]
        self.assertEqual(dev_pr.cmd_pr_tag(self._args(add='done', remove='working', expect='working')), 0)
        self.assertEqual(self.post.call_args.args[1], {'name': 'done'})
        self.assertIn('/labels/working?', self.delete.call_args.args[0])
        self.assertEqual(json.loads(self.output.getvalue()), ['done', 'feature'])
        self.assertEqual(self.names.call_count, 3)

    def test_missing_expected_tag_or_failed_read_prevents_writes(self):
        for failure in (False, True):
            with self.subTest(failure=failure):
                self.names.return_value = {'stop', 'feature'}
                self.names.side_effect = ValueError('offline') if failure else None
                self.assertEqual(dev_pr.cmd_pr_tag(
                    self._args(add='done', remove='working', expect='working')), 1)
        self.post.assert_not_called()
        self.delete.assert_not_called()
        self.assertEqual(self.output.getvalue(), '')

    def test_manual_removal_during_transition_stops_further_writes(self):
        for observed in ({'stop', 'feature', 'done'}, {'working', 'stop', 'feature', 'done'}):
            with self.subTest(observed=observed):
                self.names.side_effect = [{'working', 'feature'}, observed]
                self.assertEqual(dev_pr.cmd_pr_tag(self._args(
                    add='done', remove='working', expect='working')), 1)
        self.delete.assert_not_called()
        self.assertIn('changed; stopping', self.errors.getvalue())

    def test_idempotent_update_and_encoded_removal(self):
        self.assertEqual(dev_pr.cmd_pr_tag(self._args(add='feature', remove='absent')), 0)
        self.post.assert_not_called()
        self.delete.assert_not_called()
        self.names.side_effect = [{'topic / ready'}, set()]
        self.assertEqual(dev_pr.cmd_pr_tag(self._args(remove='topic / ready')), 0)
        self.assertIn('/labels/topic%20%2F%20ready?', self.delete.call_args.args[0])

    def test_failed_post_and_unverified_result_fail(self):
        self.post.return_value = None
        self.assertEqual(dev_pr.cmd_pr_tag(self._args(add='done')), 1)
        self.post.return_value = {'name': 'done'}
        self.assertEqual(dev_pr.cmd_pr_tag(self._args(add='done')), 1)
        self.assertEqual(self.output.getvalue(), '')

    def test_invalid_arguments_do_not_mutate(self):
        for kwargs in ({'add': ' '}, {'add': 'x', 'remove': 'x'}):
            self.assertEqual(dev_pr.cmd_pr_tag(self._args(**kwargs)), 1)
        self.names.assert_not_called()
        self.post.assert_not_called()
        self.delete.assert_not_called()


class TestCmdPrShow(unittest.TestCase):
    PR = {'pullRequestId': 42, 'repository': {'name': 'my repo'}, 'title': 'Fix it', 'status': 'active',
          'isDraft': True, 'sourceRefName': 'refs/heads/user/a/fix', 'targetRefName': 'refs/heads/main',
          'lastMergeSourceCommit': {'commitId': 'a' * 40}, 'lastMergeTargetCommit': {'commitId': 'b' * 40},
          'lastMergeCommit': {'commitId': 'c' * 40}, 'mergeStatus': 'succeeded',
          'createdBy': {'displayName': 'Alfa'}, 'creationDate': '2026-12-14T10:00:00Z',
          'reviewers': [{'displayName': 'Gamma', 'vote': 10, 'isRequired': True}, {'displayName': 'Beta', 'vote': 0}],
          'workItemRefs': [{'id': '123'}, {'id': '456'}]}

    def setUp(self):
        self.ctx = self.enterContext(patch('dev_cli.dev.pr.resolve_pr_context', return_value=(
            'contoso', 'Platform', 'my repo', 'fix', 42, 'az', None)))
        self.request = self.enterContext(patch('dev_cli.core.ado_client.ado_request', return_value=dict(self.PR)))
        self.tags = self.enterContext(patch('dev_cli.dev.pr._pr_tag_names', return_value={'working', 'reviewed'}))
        self.threads = self.enterContext(patch('dev_cli.dev.pr._fetch_pr_threads', return_value=[]))
        self.output = self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.errors = self.enterContext(patch('sys.stderr', new_callable=StringIO))

    def _args(self, json_output=False):
        return argparse.Namespace(id=42, repo=None, branch=None, json=json_output)

    def test_json_has_the_live_revision_merge_reviewers_labels_and_work_items(self):
        self.assertEqual(dev_pr.cmd_pr_show(self._args(json_output=True)), 0)
        method, url = self.request.call_args.args
        self.assertEqual(method, 'GET')
        self.assertIn('/repositories/my%20repo/pullrequests/42?includeWorkItemRefs=true', url)
        self.assertIn('/repositories/my%20repo/pullrequests/42/labels?', self.tags.call_args.args[0])
        shown = json.loads(self.output.getvalue())
        self.assertEqual({key: shown[key] for key in ('draft', 'sourceCommit', 'mergeStatus', 'labels', 'workItems')},
                         {'draft': True, 'sourceCommit': 'a' * 40, 'mergeStatus': 'succeeded', 'labels': ['reviewed', 'working'],
                          'workItems': [123, 456]})
        self.assertEqual(shown['reviewers'], [{'name': 'Gamma', 'required': True, 'vote': 'approved'},
                                              {'name': 'Beta', 'required': False, 'vote': 'no vote'}])
        self.assertEqual(shown['url'], 'https://dev.azure.com/contoso/Platform/_git/my%20repo/pullrequest/42')

    def test_text_names_the_state_and_short_revisions(self):
        self.assertEqual(dev_pr.cmd_pr_show(self._args()), 0)
        lines = self.output.getvalue().splitlines()
        self.assertEqual(lines[0], 'PR 42 [draft] Fix it')
        self.assertEqual(lines[1], '  my repo: refs/heads/user/a/fix @ aaaaaaaa -> refs/heads/main @ bbbbbbbb')
        self.assertEqual(lines[5], '  reviewers: Gamma (approved, required); Beta (no vote)')

    def test_a_failed_or_mismatched_read_prints_nothing_and_fails(self):
        for response in (OSError('timed out'), ado_client.AdoError('ADO GET failed (404): gone', 404),
                         {**self.PR, 'pullRequestId': 7}, {'pullRequestId': 42}):
            with self.subTest(response=response):
                self.request.side_effect = response if isinstance(response, Exception) else None
                self.request.return_value = response
                self.assertEqual(dev_pr.cmd_pr_show(self._args(json_output=True)), 1)
        # Unreadable tags are unknown, not "no tags".
        self.request.side_effect, self.request.return_value = None, dict(self.PR)
        self.tags.side_effect = ValueError('Failed to fetch PR tags')
        self.assertEqual(dev_pr.cmd_pr_show(self._args(json_output=True)), 1)
        self.assertEqual(self.output.getvalue(), '')
        self.assertIn('Cannot read PR !42', self.errors.getvalue())


class TestPrPolicyQueue(unittest.TestCase):

    def setUp(self):
        self.pr = {'repository': {'project': {'id': 'project-id'}}}
        self.enterContext(patch('dev_cli.dev.pr.resolve_pr_context', return_value=(
            'contoso', 'Platform', 'repo', 'feature', 42, 'az', None)))
        self.config = self.enterContext(patch('dev_cli.core.dev_config.load_config', return_value={}))
        self.fetch = self.enterContext(patch('dev_cli.dev.pr.policies.fetch_pr_policy_evaluations', return_value=[]))
        self.output = self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.errors = self.enterContext(patch('sys.stderr', new_callable=StringIO))
        self.request = self.enterContext(patch('dev_cli.core.ado_client.ado_request', return_value={
            'status': 'queued', 'context': {'buildId': 900}}))

    _policy = staticmethod(TestCmdPrPolicy._policy)

    def _build(self, definition, status='approved', name=None, **context):
        record = self._policy(definition, status, buildDefinitionId=definition,
                              **({'displayName': name} if name else {}))
        record['configuration']['type'] = {'displayName': 'Build'}
        record['context'] = {'buildId': definition + 100, **context}
        return record

    def queue(self, *selectors):
        return dev_pr.cmd_pr_policy(argparse.Namespace(id=42, repo=None, branch=None, resolved_pr=self.pr,
                                                    json=False, queue=list(selectors)))

    def queued(self):
        return [call.args[1].split('/evaluations/')[1].split('?')[0] for call in self.request.call_args_list
                if call.args[0] == 'PATCH']

    def test_queues_only_build_policies_that_need_a_run_and_holds_configured_ones(self):
        self.config.return_value = {'pr': {'policyQueueHold': [198012]}}
        status = self._policy(9, 'rejected')
        status['configuration']['type'] = {'displayName': 'Status'}
        never_run = self._build(4, 'queued')
        never_run['context'] = {}
        manual = self._build(198012, 'rejected')  # triggered by hand only, so ADO never requeues it with the others
        manual['configuration']['settings']['manualQueueOnly'] = True
        self.fetch.return_value = [
            self._build(1, 'rejected', 'Validation'), self._build(2, isExpired=True),
            self._build(3, buildIsNotCurrent=True), never_run,
            self._build(5, 'running'), self._build(6), status, manual,
        ]
        self.assertEqual(self.queue(), 0)
        # A pass that is only not current is still accepted, so a bare --queue leaves it.
        self.assertEqual(self.queued(), ['evaluation-1', 'evaluation-2', 'evaluation-4'])
        self.assertEqual(self.request.call_args.args[0], 'PATCH')
        self.assertIn('Queued Validation (definition 1): https://dev.azure.com/contoso/Platform/_build/results'
                      '?buildId=900', self.output.getvalue())
        self.assertIn('Held: Build (definition 198012)', self.output.getvalue())

    def test_bare_queue_skips_optional_builds_that_a_selector_can_still_pick(self):
        optional = self._build(86064, 'rejected', 'Integration Tests')
        optional['configuration']['isBlocking'] = False
        self.fetch.return_value = [self._build(1, 'rejected', 'Validation'), optional, self._build(2, name='Lint')]
        self.assertEqual(self.queue(), 0)
        self.assertEqual(self.queued(), ['evaluation-1'])
        self.request.reset_mock()
        self.assertEqual(self.queue('86064', 'Lint'), 0)
        self.assertEqual(self.queued(), ['evaluation-86064'])
        self.assertIn('Current, still accepted, or running: Lint (definition 2)', self.output.getvalue())

    def test_a_selector_refreshes_a_pass_that_is_only_not_current(self):
        self.fetch.return_value = [self._build(1, name='Validation', buildIsNotCurrent=True), self._build(2, name='Lint')]
        self.assertEqual(self.queue('Validation', 'Lint'), 0)
        self.assertEqual(self.queued(), ['evaluation-1'])
        self.assertIn('Current, still accepted, or running: Lint (definition 2)', self.output.getvalue())

    def test_a_capacity_limit_holds_a_definition_while_enough_runs_are_active_even_when_selected(self):
        self.config.return_value = {'pr': {'policyQueueLimit': {'35537': 3}}}
        self.fetch.return_value = [self._build(35537, 'rejected', 'Integration Pump Validation'),
                                   self._build(58946, 'rejected', 'pr_checks')]
        active = {'count': 3}

        def request(method, url, body=None, **_):
            if method == 'GET':
                self.assertIn('/_apis/build/builds?definitions=35537&statusFilter=inProgress,notStarted', url)
                return {'value': [{'id': 167000 + run} for run in range(active['count'])]}
            return {'status': 'queued', 'context': {'buildId': 900}}
        self.request.side_effect = request
        for selectors in ((), ('35537',)):
            with self.subTest(selectors=selectors):
                self.request.reset_mock()
                self.assertEqual(self.queue(*selectors), 0)
                self.assertNotIn('evaluation-35537', self.queued())
        self.assertIn('Held: Integration Pump Validation (definition 35537): 3 of 3 concurrent runs active '
                      '(167000, 167001, 167002); queue again when one finishes', self.output.getvalue())
        self.assertNotIn('No selected build policy needs a run', self.output.getvalue())
        # A second evaluation of the same definition counts the run this invocation just queued.
        second = self._build(35537, 'rejected', 'Integration Pump Validation')
        second['evaluationId'] = 'evaluation-second'
        self.fetch.return_value.append(second)
        active['count'] = 2
        self.request.reset_mock()
        self.assertEqual(self.queue(), 0)
        self.assertEqual(self.queued(), ['evaluation-35537', 'evaluation-58946'])
        self.assertIn('3 of 3 concurrent runs active (167000, 167001, 900)', self.output.getvalue())

    def test_an_unreadable_capacity_count_queues_nothing_for_that_definition(self):
        self.config.return_value = {'pr': {'policyQueueLimit': {'35537': 3}}}
        self.fetch.return_value = [self._build(35537, 'rejected', 'Integration Pump Validation')]
        self.request.side_effect = lambda method, *_, **__: (_ for _ in ()).throw(OSError('timed out')) \
            if method == 'GET' else {'status': 'queued'}
        self.assertEqual(self.queue(), 1)
        self.assertEqual(self.queued(), [])
        self.assertIn('Held: Integration Pump Validation (definition 35537); could not read active runs: timed out',
                      self.errors.getvalue())
        self.config.return_value = {'pr': {'policyQueueLimit': {'35537': 0}}}
        self.assertEqual(self.queue(), 1)
        self.assertIn('pr.policyQueueLimit must map', self.errors.getvalue())

    def test_selectors_pick_by_definition_or_name_and_release_a_held_policy_only_when_exact(self):
        self.config.return_value = {'pr': {'policyQueueHold': [198012]}}
        self.fetch.return_value = [self._build(35537, 'rejected', 'Integration Pump Validation'),
                                   self._build(58946, 'rejected', 'pr_checks - PR validation'),
                                   self._build(198012, 'rejected')]
        self.assertEqual(self.queue('integration*', '*'), 1)  # ADO would start the held one with them
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.queue('198012'), 0)
        self.assertEqual(self.queued(), ['evaluation-198012'])
        self.request.reset_mock()
        self.assertEqual(self.queue('198012', 'integration*'), 0)
        self.assertEqual(self.queued(), ['evaluation-35537', 'evaluation-198012'])

    def test_an_expired_held_policy_refuses_queueing_any_other_since_ado_would_requeue_it_too(self):
        # Requeueing a PR's two other expired build policies made ADO requeue its expired, held validation too, a
        # deploy, though --queue held it.
        self.config.return_value = {'pr': {'policyQueueHold': [198012]}}
        batch = self._build(198012, name='PR Validation Batch', isExpired=True)
        self.fetch.return_value = [self._build(35537, name='Integration Pump Validation', isExpired=True),
                                   self._build(58946, name='pr_checks - PR validation', isExpired=True), batch]
        for selectors in ((), ('35537',), ('pr_checks*',)):
            with self.subTest(selectors=selectors):
                self.assertEqual(self.queue(*selectors), 1)
                self.assertEqual(self.queued(), [])
        self.assertIn('Nothing queued: PR Validation Batch (definition 198012) is held and needs a run',
                      self.errors.getvalue())
        self.assertIn('would start PR Validation Batch (definition 198012) too', self.errors.getvalue())
        batch['context'] = {'buildId': 300}  # current: ADO has nothing of it to requeue
        self.assertEqual(self.queue(), 0)
        self.assertEqual(self.queued(), ['evaluation-35537', 'evaluation-58946'])

    def test_failed_requests_return_nonzero_and_say_whether_a_run_may_have_started(self):
        self.fetch.return_value = [self._build(1, 'rejected', 'A'), self._build(2, 'rejected', 'B')]
        self.request.side_effect = [ado_client.AdoError('ADO PATCH failed (403)', 403), OSError('timed out')]
        self.assertEqual(self.queue(), 1)
        self.assertIn('A (definition 1) was rejected', self.errors.getvalue())
        self.assertIn('B (definition 2) failed; it may still have started', self.errors.getvalue())

    def test_json_and_queue_are_exclusive_before_any_read(self):
        args = argparse.Namespace(id=42, repo=None, branch=None, resolved_pr=self.pr, json=True, queue=[])
        self.assertEqual(dev_pr.cmd_pr_policy(args), 1)
        self.fetch.assert_not_called()
        self.request.assert_not_called()


class TestPrPolicyAndTagWiring(unittest.TestCase):

    def test_pr_list_accepts_project_and_json_without_a_pr_id(self):
        with patch('sys.argv', ['dev', 'pr', 'list', '--project', 'contoso/Platform', '--json']), \
                patch('dev.trust_claude_workspace'), patch('dev_cli.core.dev_config.get_base_path', return_value='.'), \
                patch('dev_cli.dev.pr.cmd_pr_list', return_value=7) as dispatch:
            self.assertEqual(dev.main(), 7)
        self.assertEqual(dispatch.call_args.args[0].project, 'contoso/Platform')
        self.assertTrue(dispatch.call_args.args[0].json)

    def test_cli_dispatch_and_flags(self):
        for command, flags, handler in (
                ('policy', ['--json'], 'cmd_pr_policy'),
                ('show', ['--json'], 'cmd_pr_show'),
                ('stack', ['--json'], 'cmd_pr_stack'),
                ('tag', ['--json', '--add', 'done', '--remove', 'working', '--expect', 'working'],
                 'cmd_pr_tag')):
            with self.subTest(command=command), \
                    patch('sys.argv', ['dev', 'pr', command, '--id', '42', *flags]), \
                    patch('dev.trust_claude_workspace'), patch('dev_cli.core.dev_config.get_base_path', return_value='.'), \
                    patch(f'dev_cli.dev.pr.{handler}', return_value=7) as dispatch:
                self.assertEqual(dev.main(), 7)
                self.assertEqual(dispatch.call_args.args[0].id, 42)
                self.assertTrue(dispatch.call_args.args[0].json)

    def test_native_base_pr_create_flag_reaches_handler(self):
        with patch('sys.argv', ['dev', 'pr', 'create', '--base-pr', '42', '--title', 'Next layer']), \
                patch('dev.trust_claude_workspace'), patch('dev_cli.core.dev_config.get_base_path', return_value='.'), \
                patch('dev_cli.dev.pr.cmd_pr_create', return_value=7) as dispatch:
            self.assertEqual(dev.main(), 7)
        self.assertEqual(dispatch.call_args.args[0].base_pr, 42)
        self.assertIs(dispatch.call_args.args[0].draft, True)
        self.assertIs(dispatch.call_args.kwargs['hold'], work_join.new_pr_hold)


class TestPrCommentHashes(unittest.TestCase):

    def setUp(self):
        self.ctx = self.enterContext(patch('dev_cli.dev.pr.resolve_pr_context', return_value=(
            'contoso', 'Platform', 'repo', 'feature', 42, 'az', None)))
        self.fetch = self.enterContext(patch('dev_cli.dev.pr._fetch_pr_threads'))
        self.post = self.enterContext(patch('dev_cli.dev.pr._post_pr_comment'))
        self.record = self.enterContext(patch('dev_cli.dev.pr._record_pr_comment_snapshot'))
        self.output = self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.errors = self.enterContext(patch('sys.stderr', new_callable=StringIO))
        self.thread = {
            'id': 100, 'status': 'active', 'threadContext': {'filePath': '/src/a.py'},
            'comments': [{'id': 1, 'content': 'Original feedback', 'author': {'displayName': 'Reviewer'}}],
        }

    @staticmethod
    def _args(**kwargs):
        return argparse.Namespace(**dict({'id': 42, 'repo': None, 'branch': None, 'hash': True}, **kwargs))

    def _scan(self, threads):
        self.fetch.return_value = threads
        self.output.seek(0)
        self.output.truncate()
        self.assertEqual(dev_pr.cmd_pr_comments(self._args()), 0)
        lines = self.output.getvalue().splitlines()
        for line in lines:
            self.assertRegex(line, r'^\d+/\d+ [0-9a-f]{64}$')
        return dict(line.split() for line in lines)

    def test_canonical_json_and_row_order_are_stable(self):
        other = {'id': 200, 'status': 'active',
                 'comments': [{'id': 2, 'content': 'Second'}, {'id': 1, 'content': 'First'}]}
        baseline = self._scan([other, self.thread])
        self.assertEqual(list(baseline), ['100/1', '200/1', '200/2'])
        reordered = dict(reversed(list(self.thread.items())))
        reordered['comments'] = [dict(reversed(list(self.thread['comments'][0].items())))]
        other['comments'].reverse()
        self.assertEqual(self._scan([reordered, other]), baseline)
        self.assertNotIn('Original feedback', self.output.getvalue())

    def test_json_edits_and_thread_context_changes_invalidate_hash(self):
        baseline = self._scan([self.thread])
        changed = json.loads(json.dumps(self.thread))
        changed['comments'][0]['content'] = 'Updated feedback'
        self.assertNotEqual(self._scan([changed]), baseline)
        changed = json.loads(json.dumps(self.thread))
        changed['threadContext']['filePath'] = '/src/b.py'
        self.assertNotEqual(self._scan([changed]), baseline)
        changed = json.loads(json.dumps(self.thread))
        changed['status'] = 'pending'
        self.assertNotEqual(self._scan([changed]), baseline)

    def test_each_scan_refetches_and_detects_deletion_resolution_and_reopening(self):
        self.thread['comments'].append({'id': 2, 'content': 'A new reply'})
        self.assertEqual(set(self._scan([self.thread])), {'100/1', '100/2'})
        self.thread['comments'][1]['isDeleted'] = True
        self.assertEqual(set(self._scan([self.thread])), {'100/1'})
        self.thread['status'] = 'fixed'
        self.assertEqual(self._scan([self.thread]), {})
        self.thread['status'] = 'active'
        self.assertEqual(set(self._scan([self.thread])), {'100/1'})
        self.thread['isDeleted'] = True
        self.assertEqual(self._scan([self.thread]), {})
        self.assertEqual(self.fetch.call_count, 5)
        self.post.assert_not_called()

    def test_resolved_and_activity_threads_are_omitted_but_bot_comments_remain(self):
        hidden = []
        for status in ('fixed', 'wontFix', 'closed', 'byDesign'):
            thread = json.loads(json.dumps(self.thread))
            thread['status'] = status
            hidden.append(thread)
        activity = json.loads(json.dumps(self.thread))
        activity['properties'] = {'CodeReviewThreadType': {}}
        self.thread['comments'][0]['commentType'] = 'system'
        self.assertEqual(set(self._scan([*hidden, activity, self.thread])), {'100/1'})

    def test_deleted_comment_content_is_not_displayed_in_normal_mode(self):
        self.thread['comments'].append({'id': 2, 'content': 'Deleted feedback', 'isDeleted': True})
        self.fetch.return_value = [self.thread]
        self.assertEqual(dev_pr.cmd_pr_comments(self._args(hash=False)), 0)
        self.assertIn('Original feedback', self.output.getvalue())
        self.assertNotIn('Deleted feedback', self.output.getvalue())

    def test_hash_mode_rejects_posting_options_without_writes(self):
        for options in ({'message': ['reply']}, {'reply': 100}, {'resolve': True},
                        {'file': '/src/a.py'}, {'line': 1}, {'parent': 2}):
            with self.subTest(options=options):
                self.assertEqual(dev_pr.cmd_pr_comments(self._args(**options)), 1)
        self.ctx.assert_not_called()
        self.post.assert_not_called()
        self.assertEqual(self.output.getvalue(), '')

    def test_failed_or_invalid_fetch_does_not_print_a_snapshot(self):
        self.fetch.return_value = None
        self.assertEqual(dev_pr.cmd_pr_comments(self._args()), 1)
        self.fetch.return_value = [self.thread, {'comments': [{'content': 'Missing IDs'}]}]
        self.assertEqual(dev_pr.cmd_pr_comments(self._args()), 1)
        self.assertEqual(self.output.getvalue(), '')
        self.assertIn('Cannot hash', self.errors.getvalue())

    def test_malformed_api_response_is_not_an_empty_snapshot(self):
        for response in (None, {}, [], {'value': None}, {'value': [None]}):
            with self.subTest(response=response), patch('dev_cli.core.ado_client.ado_get_json', return_value=response):
                self.assertIsNone(self._real_fetch('contoso', 'Platform', 'repo', 42))
        with patch('dev_cli.core.ado_client.ado_get_json', return_value={'value': []}):
            self.assertEqual(self._real_fetch('contoso', 'Platform', 'repo', 42), [])

    _real_fetch = staticmethod(dev_pr._fetch_pr_threads)

    def _json(self, threads, **options):
        self.fetch.return_value = threads
        self.output.seek(0)
        self.output.truncate()
        self.assertEqual(dev_pr.cmd_pr_comments(self._args(hash=False, json=True, **options)), 0)
        return json.loads(self.output.getvalue())

    def test_json_lists_threads_with_the_hash_mode_digests(self):
        self.thread['threadContext']['rightFileStart'] = {'line': 7}
        self.thread['comments'].append({'id': 2, 'parentCommentId': 1, 'content': 'Fixed', 'commentType': 'text'})
        resolved = {'id': 200, 'status': 'fixed', 'comments': [{'id': 1, 'content': 'Done'}]}
        hashes = self._scan([self.thread, resolved])
        rows = self._json([self.thread, resolved])
        self.assertEqual([(row['id'], row['status'], row['resolved'], row['file'], row['line']) for row in rows],
                         [(100, 'active', False, '/src/a.py', 7), (200, 'fixed', True, None, None)])
        self.assertEqual([(c['id'], c['parentId'], c['author'], c['content']) for c in rows[0]['comments']],
                         [(1, None, 'Reviewer', 'Original feedback'), (2, 1, None, 'Fixed')])
        self.assertEqual({f"100/{c['id']}": c['hash'] for c in rows[0]['comments']}, hashes)
        self.assertEqual([row['id'] for row in self._json([self.thread, resolved], active=True)], [100])

    def test_json_rejects_hash_history_and_posting_without_reading(self):
        for options in ({'hash': True}, {'hash': False, 'history': True},
                        {'hash': False, 'message': ['reply']}, {'hash': False, 'reply': 100}):
            with self.subTest(options=options):
                self.assertEqual(dev_pr.cmd_pr_comments(self._args(**{'json': True, **options})), 1)
        self.ctx.assert_not_called()
        self.fetch.assert_not_called()
        self.post.assert_not_called()

    def test_cli_hash_flag(self):
        with patch('sys.argv', ['dev', 'pr', 'comments', '--id', '42', '--hash']), \
                patch('dev.trust_claude_workspace'), patch('dev_cli.core.dev_config.get_base_path', return_value='.'), \
                patch('dev_cli.dev.pr.cmd_pr_comments', return_value=0) as command:
            self.assertEqual(dev.main(), 0)
            self.assertTrue(command.call_args.args[0].hash)


class TestPrCommentHistory(unittest.TestCase):

    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch('dev_cli.core.dev_config.DEV_TEMP_DIR', Path(self.directory)))
        self.enterContext(patch.dict(os.environ, {'COPILOT_AGENT_SESSION_ID': 'owning-session'}))
        self.ctx = ('contoso', 'Platform', 'repo', 'feature', 42, 'az', None)
        self.enterContext(patch('dev_cli.dev.pr.resolve_pr_context', return_value=self.ctx))
        self.pr = self.enterContext(patch('dev_cli.dev.pr.fetch_pr', return_value={
            'lastMergeSourceCommit': {'commitId': 'source-sha'}}))
        self.fetch = self.enterContext(patch('dev_cli.dev.pr._fetch_pr_threads', return_value=[{
            'id': 100, 'status': 'active',
            'comments': [{'id': 1, 'content': 'Do not store this body'}],
        }]))
        self.output = self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.errors = self.enterContext(patch('sys.stderr', new_callable=StringIO))
        self.path = dev_pr._pr_comment_history_path(self.ctx)

    @staticmethod
    def _args(**kwargs):
        return argparse.Namespace(**dict({'id': 42, 'repo': None, 'branch': None}, **kwargs))

    def test_all_read_modes_record_commit_hashes_and_automatic_session_without_bodies(self):
        for flags in ({}, {'active': True}, {'hash': True}):
            self.assertEqual(dev_pr.cmd_pr_comments(self._args(**flags)), 0)
        entries = json.loads(self.path.read_text(encoding='utf-8'))
        self.assertEqual(len(entries), 3)
        for entry in entries:
            self.assertEqual(entry['commit'], 'source-sha')
            self.assertEqual(entry['sessionId'], 'owning-session')
            self.assertEqual(set(entry['hashes']), {'100/1'})
            self.assertEqual(datetime.fromisoformat(entry['timestamp']).utcoffset().total_seconds(), 0)
            self.assertNotIn('wip', entry)
        self.assertNotIn('Do not store this body', self.path.read_text(encoding='utf-8'))

    def test_history_defaults_to_last_ten_and_does_not_fetch_or_record(self):
        for number in range(12):
            self.pr.return_value = {'lastMergeSourceCommit': {'commitId': f'commit-{number}'}}
            self.assertEqual(dev_pr.cmd_pr_comments(self._args(hash=True)), 0)
        saved = self.path.read_bytes()
        self.fetch.reset_mock()
        self.pr.reset_mock()
        for limit, expected_count in ((None, 10), (2, 2)):
            self.output.seek(0)
            self.output.truncate()
            self.assertEqual(dev_pr.cmd_pr_comments(self._args(history=True, last=limit)), 0)
            headings = [line for line in self.output.getvalue().splitlines() if ' commit ' in line]
            self.assertEqual(len(headings), expected_count)
            self.assertIn('commit commit-11 session owning-session', headings[0])
            self.assertIn(f'commit commit-{12 - expected_count} ', headings[-1])
            self.assertIn('  100/1 ', self.output.getvalue())
        self.assertEqual(self.path.read_bytes(), saved)
        self.fetch.assert_not_called()
        self.pr.assert_not_called()

    def test_retains_exactly_the_latest_thousand_entries(self):
        self.assertEqual(dev_pr.cmd_pr_comments(self._args(hash=True)), 0)
        template = json.loads(self.path.read_text(encoding='utf-8'))[0]
        self.path.write_text(json.dumps([
            dict(template, commit=f'old-{index}') for index in range(1000)]), encoding='utf-8')
        self.assertEqual(dev_pr.cmd_pr_comments(self._args(hash=True)), 0)
        entries = json.loads(self.path.read_text(encoding='utf-8'))
        self.assertEqual(len(entries), 1000)
        self.assertEqual(entries[0]['commit'], 'old-1')
        self.assertEqual(entries[-1]['commit'], 'source-sha')

    def test_concurrent_writers_preserve_both_entries(self):
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(dev_pr._record_pr_comment_snapshot, self.ctx, self._args(),
                                   [(100, index, str(index) * 64)]) for index in (1, 2)]
            for future in futures:
                future.result()
        entries = json.loads(self.path.read_text(encoding='utf-8'))
        self.assertEqual(len(entries), 2)
        self.assertEqual({key for entry in entries for key in entry['hashes']}, {'100/1', '100/2'})

    def test_absent_session_is_not_guessed_and_pr_histories_are_separate(self):
        with patch.dict(os.environ, {'COPILOT_AGENT_SESSION_ID': ''}):
            self.assertEqual(dev_pr.cmd_pr_comments(self._args(hash=True)), 0)
        self.assertIsNone(json.loads(self.path.read_text(encoding='utf-8'))[0]['sessionId'])
        other = (*self.ctx[:4], 43, *self.ctx[5:])
        self.assertNotEqual(dev_pr._pr_comment_history_path(other), self.path)
        self.assertEqual(dev_pr._read_pr_comment_history(dev_pr._pr_comment_history_path(other)), [])

    def test_failed_fetch_or_write_does_not_replace_existing_history(self):
        self.assertEqual(dev_pr.cmd_pr_comments(self._args(hash=True)), 0)
        saved = self.path.read_bytes()
        self.output.seek(0)
        self.output.truncate()
        with patch('dev_cli.dev.pr._fetch_pr_threads', return_value=None):
            self.assertEqual(dev_pr.cmd_pr_comments(self._args(hash=True)), 1)
        with patch('dev_cli.dev.pr.fetch_pr', return_value=None):
            self.assertEqual(dev_pr.cmd_pr_comments(self._args(hash=True)), 1)
        with patch.object(Path, 'replace', side_effect=OSError('disk unavailable')):
            self.assertEqual(dev_pr.cmd_pr_comments(self._args(hash=True)), 1)
        self.assertEqual(self.path.read_bytes(), saved)
        self.assertEqual(list(self.path.parent.glob('*.tmp')), [])
        self.assertEqual(self.output.getvalue(), '')

    def test_corrupt_history_is_reported_not_silently_reset(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text('broken json', encoding='utf-8')
        self.assertEqual(dev_pr.cmd_pr_comments(self._args(history=True)), 1)
        self.assertEqual(dev_pr.cmd_pr_comments(self._args(hash=True)), 1)
        self.assertEqual(self.path.read_text(encoding='utf-8'), 'broken json')

    def test_invalid_history_flags_and_posting_do_not_create_entries(self):
        for flags in ({'last': 1}, {'history': True, 'last': 0}, {'history': True, 'last': -1},
                      {'history': True, 'hash': True}, {'history': True, 'active': True},
                      {'history': True, 'message': ['write']}):
            self.assertEqual(dev_pr.cmd_pr_comments(self._args(**flags)), 1)
        self.fetch.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_history_flags_parse(self):
        with patch('sys.argv', ['dev', 'pr', 'comments', '--id', '42', '--history', '--last', '2']), \
                patch('dev.trust_claude_workspace'), patch('dev_cli.core.dev_config.get_base_path', return_value='.'), \
                patch('dev_cli.dev.pr.cmd_pr_comments', return_value=0) as command:
            self.assertEqual(dev.main(), 0)
            self.assertTrue(command.call_args.args[0].history)
            self.assertEqual(command.call_args.args[0].last, 2)


class TestCmdPrComments(unittest.TestCase):

    def setUp(self):
        self.enterContext(patch('dev_cli.dev.pr._record_pr_comment_snapshot'))

    def _make_args(self, **kwargs):
        defaults = dict(repo=None, branch=None, id=None)
        defaults.update(kwargs)
        return argparse.Namespace(**defaults)

    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_returns_error_when_no_context(self, mock_ctx):
        mock_ctx.return_value = None
        rc = dev_pr.cmd_pr_comments(self._make_args())
        self.assertEqual(rc, 1)

    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_no_pr_id_returns_error(self, mock_ctx):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', None, 'az', None)
        rc = dev_pr.cmd_pr_comments(self._make_args())
        self.assertEqual(rc, 1)

    @patch('dev_cli.dev.pr._fetch_pr_threads', return_value=None)
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_fetch_failure_returns_error(self, mock_ctx, mock_threads):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        rc = dev_pr.cmd_pr_comments(self._make_args())
        self.assertEqual(rc, 1)

    @patch('dev_cli.dev.pr._fetch_pr_threads', return_value=[])
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_no_active_threads_returns_ok(self, mock_ctx, mock_threads):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        from io import StringIO
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev_pr.cmd_pr_comments(self._make_args())
        self.assertEqual(rc, 0)
        self.assertIn('no human or bot comment threads', buf.getvalue())

    @patch('dev_cli.dev.pr._fetch_pr_threads')
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_active_threads_include_ids(self, mock_ctx, mock_threads):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        mock_threads.return_value = [
            {
                'id': 100,
                'status': 'active',
                'threadContext': {
                    'filePath': '/src/foo.py',
                    'rightFileStart': {'line': 42, 'offset': 1},
                },
                'comments': [
                    {
                        'id': 1,
                        'commentType': 'text',
                        'author': {'displayName': 'Alice'},
                        'publishedDate': '2026-06-04T12:34:56.789Z',
                        'content': 'Nit: rename this var',
                    },
                    {
                        'id': 2,
                        'parentCommentId': 1,
                        'commentType': 'text',
                        'author': {'displayName': 'Bob'},
                        'publishedDate': '2026-06-04T13:00:00.000Z',
                        'content': 'Agreed',
                    },
                ],
            },
            {
                'id': 200,
                'status': 'fixed',
                'comments': [{'id': 9, 'commentType': 'text', 'content': 'old'}],
            },
            {
                'id': 300,
                'status': 'active',
                'properties': {'CodeReviewThreadType': {'$value': 'VoteUpdate'}},
                'comments': [{
                    'id': 10,
                    'commentType': 'system',
                    'author': {'displayName': 'System'},
                    'publishedDate': '2026-06-04T14:00:00Z',
                    'content': 'voted',
                }],
            },
            {
                'id': 350,
                'status': 'fixed',
                'comments': [{
                    'id': 11,
                    'commentType': 'system',
                    'author': {'displayName': 'GitOps (Git LowPriv)'},
                    'publishedDate': '2026-06-04T14:30:00Z',
                    'content': 'PR Assistant bot finding',
                }],
            },
            {
                'id': 400,
                'comments': [{
                    'id': 1,
                    'commentType': 'text',
                    'author': {'displayName': 'Carol'},
                    'publishedDate': '2026-06-04T15:00:00Z',
                    'content': 'No status thread',
                }],
            },
            {
                'id': 500,
                'status': 'byDesign',
                'comments': [{'id': 1, 'commentType': 'text', 'content': 'wontfix'}],
            },
            {
                'id': 600,
                'status': 'active',
                'isDeleted': True,
                'comments': [{'id': 1, 'commentType': 'text', 'content': 'deleted'}],
            },
        ]
        from io import StringIO
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev_pr.cmd_pr_comments(self._make_args())
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn('PR !42', out)
        self.assertIn('thread 100', out)
        self.assertIn('#1', out)
        self.assertIn('#2', out)
        self.assertIn('reply to #1', out)
        self.assertIn('/src/foo.py:42', out)
        self.assertIn('Alice', out)
        self.assertIn('Bob', out)
        self.assertIn('Nit: rename this var', out)
        # Resolved threads (human/bot) are now shown and labelled resolved
        self.assertIn('thread 200', out)
        self.assertIn('old', out)
        self.assertIn('thread 500', out)
        self.assertIn('wontfix', out)
        self.assertIn('resolved', out)
        # Threads with null/missing status are treated as open
        self.assertIn('thread 400', out)
        self.assertIn('No status thread', out)
        # ADO system-activity threads (CodeReviewThreadType) are hidden as noise
        self.assertNotIn('thread 300', out)
        self.assertNotIn('voted', out)
        # Bot review comments are shown even when commentType is 'system'
        self.assertIn('thread 350', out)
        self.assertIn('PR Assistant bot finding', out)
        # Deleted threads are hidden
        self.assertNotIn('thread 600', out)
        self.assertNotIn('deleted', out)

    @patch('dev_cli.dev.pr._fetch_pr_threads')
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_active_flag_hides_resolved_threads(self, mock_ctx, mock_threads):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        mock_threads.return_value = [
            {
                'id': 100,
                'status': 'active',
                'comments': [{
                    'id': 1, 'commentType': 'text',
                    'author': {'displayName': 'Alice'},
                    'publishedDate': '2026-06-04T12:00:00Z',
                    'content': 'still open',
                }],
            },
            {
                'id': 200,
                'status': 'fixed',
                'comments': [{
                    'id': 2, 'commentType': 'text',
                    'author': {'displayName': 'Bob'},
                    'publishedDate': '2026-06-04T13:00:00Z',
                    'content': 'already fixed',
                }],
            },
            {
                'id': 500,
                'status': 'byDesign',
                'comments': [{
                    'id': 3, 'commentType': 'text',
                    'author': {'displayName': 'Carol'},
                    'publishedDate': '2026-06-04T14:00:00Z',
                    'content': 'by design',
                }],
            },
        ]
        from io import StringIO
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev_pr.cmd_pr_comments(self._make_args(active=True))
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        # Active thread is shown
        self.assertIn('thread 100', out)
        self.assertIn('still open', out)
        # Resolved threads are hidden with --active
        self.assertNotIn('thread 200', out)
        self.assertNotIn('already fixed', out)
        self.assertNotIn('thread 500', out)
        self.assertNotIn('by design', out)

    @patch('dev_cli.dev.pr._fetch_pr_threads')
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_active_flag_no_active_threads_message(self, mock_ctx, mock_threads):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        mock_threads.return_value = [{
            'id': 200,
            'status': 'fixed',
            'comments': [{
                'id': 2, 'commentType': 'text',
                'author': {'displayName': 'Bob'},
                'publishedDate': '2026-06-04T13:00:00Z',
                'content': 'already fixed',
            }],
        }]
        from io import StringIO
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev_pr.cmd_pr_comments(self._make_args(active=True))
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn('no active (unresolved) comment threads', out)

    @patch('dev_cli.dev.pr._fetch_pr_threads')
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_pr_level_thread_no_file(self, mock_ctx, mock_threads):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        mock_threads.return_value = [{
            'id': 500,
            'status': 'active',
            'comments': [{
                'id': 7,
                'commentType': 'text',
                'author': {'displayName': 'BuildBot'},
                'publishedDate': '2026-01-01T00:00:00Z',
                'content': 'Build failed.',
            }],
        }]
        from io import StringIO
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev_pr.cmd_pr_comments(self._make_args())
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn('PR-level', out)
        self.assertIn('thread 500', out)
        self.assertIn('#7', out)
        self.assertIn('BuildBot', out)
        self.assertIn('Build failed.', out)

    @patch('dev_cli.dev.pr._fetch_pr_threads')
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_mixed_thread_keeps_system_entries(self, mock_ctx, mock_threads):
        # A thread with at least one human/bot comment is kept, and its
        # interleaved system entries are shown for context.
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'main', 42, 'az', None)
        mock_threads.return_value = [{
            'id': 700,
            'status': 'active',
            'comments': [
                {
                    'id': 1,
                    'commentType': 'text',
                    'author': {'displayName': 'Dave'},
                    'publishedDate': '2026-01-01T00:00:00Z',
                    'content': 'Please fix',
                },
                {
                    'id': 2,
                    'commentType': 'system',
                    'author': {'displayName': 'System'},
                    'publishedDate': '2026-01-01T01:00:00Z',
                    'content': 'resolved the thread',
                },
            ],
        }]
        from io import StringIO
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev_pr.cmd_pr_comments(self._make_args())
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn('thread 700', out)
        self.assertIn('Please fix', out)
        self.assertIn('resolved the thread', out)


class TestPrCommentPosting(unittest.TestCase):

    def _make_args(self, **kwargs):
        defaults = dict(repo=None, branch=None, id=None, message=[],
                        reply=None, parent=1, file=None, line=None, resolve=False)
        defaults.update(kwargs)
        return argparse.Namespace(**defaults)

    def test_apply_bot_prefix_adds_marker(self):
        out = dev_pr._apply_bot_prefix('hello world')
        self.assertTrue(out.startswith('Code-review-bot:'))
        self.assertIn('hello world', out)

    @patch('dev_cli.dev.pr._post_pr_thread_reply')
    @patch('dev_cli.dev.pr._post_pr_thread_new')
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_text_posts_only_with_an_explicit_post_or_reply(self, ctx, new, reply):
        for label, options, expected in (
                ('stray id', {'message': ['17892846']}, 'Nothing posted'),
                ('anchored text', {'message': ['x'], 'file': 'a.cs'}, 'Nothing posted'),
                ('post and reply', {'message': ['x'], 'post': True, 'reply': 7}, 'existing one'),
                ('empty post', {'post': True}, 'needs comment text'),
                ('empty reply', {'reply': 7}, '--reply needs comment text or --resolve')):
            with self.subTest(case=label), patch('sys.stderr', new_callable=StringIO) as errors:
                self.assertEqual(dev_pr.cmd_pr_comments(self._make_args(**options)), 1)
                self.assertIn(expected, errors.getvalue())
        ctx.assert_not_called()
        new.assert_not_called()
        reply.assert_not_called()

    def test_apply_bot_prefix_not_duplicated(self):
        already = 'Code-review-bot:\nalready stamped'
        self.assertEqual(dev_pr._apply_bot_prefix(already), already)

    def test_apply_bot_prefix_not_duplicated_with_leading_space(self):
        # A message that already carries the marker (even indented) is not re-stamped.
        out = dev_pr._apply_bot_prefix('  Code-review-bot: inline note')
        self.assertEqual(out.count('Code-review-bot:'), 1)

    @patch('dev_cli.dev.pr._post_pr_thread_new', return_value={'id': 1})
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_posting_pre_prefixed_message_not_doubled(self, mock_ctx, mock_new):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', None)
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev_pr.cmd_pr_comments(self._make_args(message=['Code-review-bot:', 'noted'], post=True))
        self.assertEqual(rc, 0)
        content = mock_new.call_args[0][4]
        self.assertEqual(content.count('Code-review-bot:'), 1)

    @patch('dev_cli.dev.pr._post_pr_thread_new', return_value={'id': 555})
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_posting_new_pr_level_thread_stamps_prefix(self, mock_ctx, mock_new):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', None)
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev_pr.cmd_pr_comments(self._make_args(message=['some', 'feedback'], post=True))
        self.assertEqual(rc, 0)
        content = mock_new.call_args[0][4]
        self.assertTrue(content.startswith('Code-review-bot:'))
        self.assertIn('some\nfeedback', content)

    @patch('dev_cli.dev.pr._post_pr_thread_reply', return_value={'id': 9})
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_posting_reply_uses_thread_and_parent(self, mock_ctx, mock_reply):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', None)
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev_pr.cmd_pr_comments(self._make_args(message=['ack'], reply=700, parent=2))
        self.assertEqual(rc, 0)
        pos = mock_reply.call_args[0]
        self.assertEqual(pos[4], 700)  # thread_id
        self.assertEqual(pos[5], 2)    # parent_id
        self.assertTrue(pos[6].startswith('Code-review-bot:'))

    @patch('dev_cli.dev.pr._post_pr_thread_new', return_value={'id': 1})
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_posting_file_anchored_thread(self, mock_ctx, mock_new):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', None)
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev_pr.cmd_pr_comments(self._make_args(message=['bug here'], file='src/a.cs', line=10, post=True))
        self.assertEqual(rc, 0)
        self.assertEqual(mock_new.call_args[0][5], 'src/a.cs')
        self.assertEqual(mock_new.call_args[0][6], 10)

    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_line_without_file_errors(self, mock_ctx):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', None)
        rc = dev_pr.cmd_pr_comments(self._make_args(message=['x'], line=5))
        self.assertEqual(rc, 1)

    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_reply_with_file_errors(self, mock_ctx):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', None)
        rc = dev_pr.cmd_pr_comments(self._make_args(message=['x'], reply=1, file='src/a.cs'))
        self.assertEqual(rc, 1)

    @patch('dev_cli.dev.pr._set_pr_thread_status', return_value={'id': 700})
    @patch('dev_cli.dev.pr._post_pr_thread_reply', return_value={'id': 9})
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_reply_with_resolve_marks_thread_fixed(self, mock_ctx, mock_reply, mock_status):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', None)
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev_pr.cmd_pr_comments(self._make_args(message=['done'], reply=700, resolve=True))
        self.assertEqual(rc, 0)
        mock_reply.assert_called_once()
        self.assertEqual(mock_status.call_args[0][4], 700)   # thread_id
        self.assertEqual(mock_status.call_args[0][5], 'fixed')

    @patch('dev_cli.dev.pr._set_pr_thread_status', return_value={'id': 700})
    @patch('dev_cli.dev.pr._post_pr_thread_reply')
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_resolve_without_message_skips_reply(self, mock_ctx, mock_reply, mock_status):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', None)
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev_pr.cmd_pr_comments(self._make_args(reply=700, resolve=True))
        self.assertEqual(rc, 0)
        mock_reply.assert_not_called()
        self.assertEqual(mock_status.call_args[0][4], 700)

    @patch('dev_cli.dev.pr._set_pr_thread_status', return_value={'id': 812})
    @patch('dev_cli.dev.pr._post_pr_thread_new', return_value={'id': 812})
    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_new_thread_with_resolve_marks_created_thread_fixed(self, mock_ctx, mock_new, mock_status):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', None)
        buf = StringIO()
        with patch('sys.stdout', buf):
            rc = dev_pr.cmd_pr_comments(self._make_args(message=['summary'], resolve=True, post=True))
        self.assertEqual(rc, 0)
        mock_new.assert_called_once()
        self.assertEqual(mock_status.call_args[0][4], 812)
        self.assertEqual(mock_status.call_args[0][5], 'fixed')

    @patch('dev_cli.dev.pr.resolve_pr_context')
    def test_resolve_without_message_or_reply_errors(self, mock_ctx):
        mock_ctx.return_value = ('contoso', 'Platform', 'repo', 'feat', 42, 'az', None)
        rc = dev_pr.cmd_pr_comments(self._make_args(resolve=True))
        self.assertEqual(rc, 1)


class TestPushPresence(unittest.TestCase):
    """After a push reads back, dev pr push says when the new head still needs the author's Proof of Presence."""

    def push(self, head, presence):
        args = argparse.Namespace(id=17809434, pin='a..b', conflict_fix=False)
        pr = {'lastMergeSourceCommit': {'commitId': head}, 'repository': {'project': {'id': 'pid'}}}
        with patch('dev_cli.dev.pr._push_target', return_value=('contoso', 'Platform', 'tools.service', {}, Path('.'), 'feat')), \
                patch('dev_cli.dev.pr._push_problem', return_value=None), patch('dev_cli.dev.pr._git_out', return_value=head), \
                patch('dev_cli.dev.pr._push_hold', return_value=None), \
                patch('dev_cli.dev.pr._push_command', return_value=['push']), \
                patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, '', '')), \
                patch('dev_cli.dev.pr.fetch_pr', return_value=pr), \
                patch('dev_cli.dev.pr.policies.fetch_pr_policy_evaluations', side_effect=[presence] if not isinstance(presence, Exception)
                      else presence), \
                patch('sys.stdout', new_callable=StringIO), patch('sys.stderr', new_callable=StringIO) as err:
            return dev_pr.cmd_pr_push(args), err.getvalue()

    def test_a_push_succeeds_and_names_proof_of_presence_still_needed_with_the_pr_link(self):
        # 17809434's PoP was rejected half a second after each push, at the pushed commit (R's 12-17 reads).
        head = 'd1a039de69518be8de9721bec97584b411ddab1d'
        page = 'https://dev.azure.com/contoso/Platform/_git/tools.service/pullrequest/17809434'
        rejected = TestCmdPrPolicy._presence('rejected', head)  # pylint: disable=protected-access
        older = TestCmdPrPolicy._presence('approved', '53f604a5afd1eff0044dc681577bb968102a5228')  # pylint: disable=protected-access
        current = TestCmdPrPolicy._presence('approved', head)  # pylint: disable=protected-access
        self.assertEqual(self.push(head, [rejected]),
                         (0, f'[WARN] Pushed; Proof of presence still needed (policy rejected): {page}\n'))
        self.assertIn('(it passed for 53f604a5af, not head d1a039de69)', self.push(head, [older])[1])
        self.assertIn("(couldn't read its policies: reset)", self.push(head, OSError('reset'))[1])
        self.assertEqual(self.push(head, [current]), (0, ''))


class TestPushPrState(unittest.TestCase):
    """dev pr push reads the PR again just before it writes, and reports the branch and the PR apart (12-28: a push
    wrote the branch 6.3 seconds after its PR was abandoned, while the frozen PR head read as nothing pushed)."""

    BASE, HEAD = 'b' * 40, 'c' * 40

    def push(self, *reads):
        args = argparse.Namespace(id=17929381, pin=f'{self.BASE}..{"d" * 40}', conflict_fix=False)
        served = []

        def fetch(*_):  # each read in turn, then the last one again
            served.append(reads[min(len(served), len(reads) - 1)])
            return served[-1]

        def git(repo, *cmd, **_):
            return f'{self.HEAD}\trefs/heads/feat' if cmd[0] == 'ls-remote' else self.HEAD
        with patch('dev_cli.dev.pr._push_target', return_value=('o', 'p', 'r', {}, Path('.'), 'feat')), \
                patch('dev_cli.dev.pr._push_problem', return_value=None), patch('dev_cli.dev.pr._git_out', git), \
                patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, '', '')) as run, \
                patch('dev_cli.dev.pr.fetch_pr', fetch), patch('time.sleep') as sleep, \
                patch('sys.stdout', new_callable=StringIO), patch('sys.stderr', new_callable=StringIO) as err:
            status = dev_pr.cmd_pr_push(args)
        return status, err.getvalue(), run.call_count, sleep.call_count

    def pr(self, status='active', head=BASE, source='refs/heads/feat'):
        return {'status': status, 'sourceRefName': source, 'lastMergeSourceCommit': {'commitId': head}}

    def test_a_pr_closed_or_moved_before_the_push_gets_no_write(self):
        for read, why in ((self.pr('abandoned'), 'the PR is abandoned'), (self.pr('completed'), 'the PR is completed'),
                          (None, "the PR's state can't be read"), ({}, "the PR's state can't be read"),
                          (self.pr(source='refs/heads/other'), "the PR's source is now refs/heads/other, not feat"),
                          (self.pr(head='e' * 40), f"the PR's head is {'e' * 10}, not the reviewed {'b' * 10}")):
            with self.subTest(why=why):
                self.assertEqual(self.push(read), (1, f'[X] Not pushed: {why}; nothing was written\n', 0, 0))

    def test_a_pr_closed_after_the_check_still_shows_the_written_branch_and_its_closed_state(self):
        status, err, writes, _ = self.push(self.pr(), self.pr('abandoned'))
        self.assertEqual((status, writes), (1, 1))
        self.assertEqual(err, f"[X] Pushed {'c' * 10}: branch feat reads {'c' * 10}. PR 17929381 is abandoned, so "
                              f"its head stays {'b' * 10}\n")


class TestPushReview(unittest.TestCase):
    """dev pr push-review pins the published tip and the reviewed tree; dev pr push refuses anything else."""

    def git(self, repo, *args):
        return subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()

    def clone(self, name):
        repo = self.root / name
        self.git(self.root, 'clone', '--quiet', str(self.origin), name)
        self.git(repo, 'config', 'user.email', 'dev@example.com')
        self.git(repo, 'config', 'user.name', 'Dev')
        return repo

    def setUp(self):
        # The review line names the configured user; an earlier test's load_config() must not choose it.
        self.enterContext(patch.dict('dev_cli.core.user._STATE', name='User'))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.origin = self.root / 'origin.git'
        self.git(self.root, 'init', '--quiet', '--bare', str(self.origin))
        self.work = self.clone('work')
        self.git(self.work, 'checkout', '--quiet', '-b', 'feat')
        (self.work / 'a.txt').write_text('one\n', encoding='utf-8')
        self.git(self.work, 'add', 'a.txt')
        self.git(self.work, 'commit', '--quiet', '-m', 'Base')
        self.git(self.work, 'push', '--quiet', 'origin', 'feat')

    def test_the_pin_covers_uncommitted_and_untracked_work_and_the_push_refuses_any_other_state(self):
        (self.work / 'a.txt').write_text('two\n', encoding='utf-8')
        (self.work / 'b.txt').write_text('new\n', encoding='utf-8')
        state = dev_pr._push_state(self.work, 'feat')
        self.assertEqual(state['base'], self.git(self.work, 'rev-parse', 'origin/feat'))
        self.assertTrue(state['dirty'])
        self.assertEqual(state['commits'], [])
        self.assertIn('+new', state['diff'])
        self.assertIn('b.txt', state['stat'])
        pin = f"{state['base']}..{state['tree']}"
        self.assertIn('uncommitted', dev_pr._push_problem(self.work, 'feat', pin))
        self.git(self.work, 'add', '--all')
        self.git(self.work, 'commit', '--quiet', '-m', 'Change')
        self.assertIsNone(dev_pr._push_problem(self.work, 'feat', pin))
        (self.work / 'c.txt').write_text('late\n', encoding='utf-8')
        self.git(self.work, 'add', '--all')
        self.git(self.work, 'commit', '--quiet', '-m', 'Late')
        self.assertIn('differs from the approved', dev_pr._push_problem(self.work, 'feat', pin))
        self.git(self.work, 'reset', '--quiet', '--hard', 'HEAD~1')
        other = self.clone('other')
        self.git(other, 'checkout', '--quiet', 'feat')
        (other / 'd.txt').write_text('theirs\n', encoding='utf-8')
        self.git(other, 'add', '--all')
        self.git(other, 'commit', '--quiet', '-m', 'Theirs')
        self.git(other, 'push', '--quiet', 'origin', 'feat')
        self.assertIn('published branch moved', dev_pr._push_problem(self.work, 'feat', pin))
        self.assertIn('the pin must be', dev_pr._push_problem(self.work, 'feat', 'abc..def'))

    def test_a_rewrite_is_pinned_to_its_commit_and_leased_on_the_reviewed_tip(self):
        published = self.git(self.work, 'rev-parse', 'HEAD')
        (self.work / 'a.txt').write_text('rewritten\n', encoding='utf-8')
        self.git(self.work, 'commit', '--quiet', '--amend', '--only', '-m', 'Base, reworded')  # leaves the edit out
        with self.assertRaisesRegex(ValueError, 'commit the whole rewrite'):
            dev_pr._push_state(self.work, 'feat')
        self.git(self.work, 'commit', '--quiet', '--amend', '-am', 'Base, rewritten')
        state = dev_pr._push_state(self.work, 'feat')
        self.assertTrue(state['rewrite'])
        pin = dev_pr._push_pin(state)
        self.assertEqual(pin, f"{published}..{state['head']}:{state['tree']}")
        self.assertIsNone(dev_pr._push_problem(self.work, 'feat', pin))
        self.assertIn('does not cover', dev_pr._push_problem(self.work, 'feat', f"{published}..{state['tree']}"))
        (self.work / 'b.txt').write_text('late\n', encoding='utf-8')
        self.git(self.work, 'add', '--all')
        self.git(self.work, 'commit', '--quiet', '-m', 'Late')
        self.assertIn('differs from the approved', dev_pr._push_problem(self.work, 'feat', pin))
        self.git(self.work, 'reset', '--quiet', '--hard', 'HEAD~1')
        command = dev_pr._push_command('feat', pin)
        self.assertIn(f'--force-with-lease=refs/heads/feat:{published}', command)
        self.assertNotIn('--force-with-lease', ' '.join(dev_pr._push_command('feat', f"{published}..{state['tree']}")))
        other = self.clone('other')
        self.git(other, 'checkout', '--quiet', 'feat')
        (other / 'c.txt').write_text('theirs\n', encoding='utf-8')
        self.git(other, 'add', '--all')
        self.git(other, 'commit', '--quiet', '-m', 'Theirs')
        self.git(other, 'push', '--quiet', 'origin', 'feat')
        self.assertIn('published branch moved', dev_pr._push_problem(self.work, 'feat', pin))
        moved = subprocess.run(['git', '-C', str(self.work), *command], capture_output=True, text=True, check=False)
        self.assertNotEqual(moved.returncode, 0)  # the lease alone refuses a branch that moved
        self.git(other, 'push', '--quiet', '--force', 'origin', f'{published}:refs/heads/feat')
        self.git(self.work, *command)
        self.assertEqual(self.git(self.work, 'ls-remote', 'origin', 'refs/heads/feat').split()[0], state['head'])

    def test_a_conflict_fix_only_merges_the_target_and_keeps_the_prs_own_change(self):
        def write(repo, text, message, *flags):
            (repo / 'f.txt').write_text(text, encoding='utf-8')
            self.git(repo, 'add', 'f.txt')
            self.git(repo, 'commit', '--quiet', *flags, '-m', message)
        problem = lambda: dev_pr._conflict_fix_problem(self.work, 'pr', 'refs/heads/main')  # noqa: E731
        self.git(self.work, 'checkout', '--quiet', '-b', 'main')
        write(self.work, 'a\nb\nc\nd\n', 'Target')
        self.git(self.work, 'push', '--quiet', 'origin', 'main')
        self.git(self.work, 'checkout', '--quiet', '-b', 'pr')
        write(self.work, 'a\nb\nC\nd\n', 'The PR')
        self.git(self.work, 'push', '--quiet', 'origin', 'pr')
        other = self.clone('other')
        self.git(other, 'checkout', '--quiet', 'main')
        write(other, 'a\nB\nc\nd\n', 'Beside the PR')  # the line next to the PR's, so the merge conflicts
        self.git(other, 'push', '--quiet', 'origin', 'main')
        self.assertIn('nothing to push', problem())
        self.git(self.work, 'fetch', '--quiet', 'origin')
        self.assertNotEqual(subprocess.run(['git', '-C', str(self.work), 'merge', '--quiet', 'origin/main'],
                                           capture_output=True, check=False).returncode, 0)
        write(self.work, 'a\nB\nC\nd\n', 'Merge main')
        fixed = self.git(self.work, 'rev-parse', 'HEAD')
        self.assertIsNone(problem())
        write(self.work, 'a\nB\nCC\nd\n', 'Merge main', '--amend')
        self.assertIn("changes the PR's own change", problem())
        write(self.work, 'a\nB\n  C\nd\n', 'Merge main', '--amend')  # whitespace is part of the change too
        self.assertIn("changes the PR's own change", problem())
        self.git(self.work, 'reset', '--quiet', '--hard', fixed)
        (self.work / 'f.txt').write_text('dirty\n', encoding='utf-8')
        self.assertIn('uncommitted', problem())
        self.git(self.work, 'checkout', '--', 'f.txt')
        (self.work / 'g.txt').write_text('g\n', encoding='utf-8')
        self.git(self.work, 'add', 'g.txt')
        self.git(self.work, 'commit', '--quiet', '-m', 'More')
        self.assertIn('is not a merge of main', problem())
        self.git(self.work, 'checkout', '--quiet', '-b', 'side', 'origin/main')
        self.git(self.work, 'commit', '--quiet', '--allow-empty', '-m', 'Not on main')
        self.git(self.work, 'checkout', '--quiet', 'pr')
        self.git(self.work, 'reset', '--quiet', '--hard', fixed)
        self.git(self.work, 'merge', '--quiet', '--no-ff', '-m', 'Merge side', 'side')
        self.assertIn('is not a merge of main', problem())

    def test_a_review_at_the_prs_commit_holds_after_a_conflict_fix_and_not_after_a_change(self):
        # 17871204: rows at 2f30e5876f carry to 0f126cb445, which only merged master into it.
        def write(text, message):
            (self.work / 'f.txt').write_text(text, encoding='utf-8')
            self.git(self.work, 'add', 'f.txt')
            self.git(self.work, 'commit', '--quiet', '-m', message)

        def same(head, pin):
            pr = {'sourceRefName': 'refs/heads/pr', 'targetRefName': 'refs/heads/main',
                  'lastMergeSourceCommit': {'commitId': head}}
            with patch.object(dev_pr, '_find_local_repo_path', return_value=str(self.work)):
                return dev_pr._unchanged_since('o', 'p', 'r', pr)(pin)
        self.git(self.work, 'checkout', '--quiet', '-b', 'main')
        write('a\nb\nc\nd\n', 'Target')
        self.git(self.work, 'push', '--quiet', 'origin', 'main')
        self.git(self.work, 'checkout', '--quiet', '-b', 'pr')
        write('a\nb\nC\nd\n', 'The PR')
        reviewed = self.git(self.work, 'rev-parse', 'HEAD')
        other = self.clone('other')
        self.git(other, 'checkout', '--quiet', 'main')
        (other / 'f.txt').write_text('a\nB\nc\nd\n', encoding='utf-8')
        self.git(other, 'commit', '--quiet', '-am', 'Beside the PR')
        self.git(other, 'push', '--quiet', 'origin', 'main')
        self.git(self.work, 'fetch', '--quiet', 'origin')
        subprocess.run(['git', '-C', str(self.work), 'merge', '--quiet', 'origin/main'], capture_output=True, check=False)
        write('a\nB\nC\nd\n', 'Merge main')
        fixed = self.git(self.work, 'rev-parse', 'HEAD')
        self.git(self.work, 'push', '--quiet', 'origin', 'pr')
        self.assertTrue(same(fixed, reviewed[:10]))
        write('a\nB\nCC\nd\n', 'Move a comment')
        self.git(self.work, 'push', '--quiet', 'origin', 'pr')
        self.assertFalse(same(self.git(self.work, 'rev-parse', 'HEAD'), reviewed[:10]))
        self.assertFalse(same(fixed, '0123456789'))

    def test_a_rewrite_document_says_so_in_plain_words(self):
        (self.work / 'a.txt').write_text('rewritten\n', encoding='utf-8')
        self.git(self.work, 'commit', '--quiet', '--amend', '-am', 'Base, rewritten')
        state = dev_pr._push_state(self.work, 'feat')
        text = dev_pr._push_review_markdown(7, '[PR 7 Fix](https://x)', {
            'sourceRefName': 'refs/heads/feat', 'targetRefName': 'refs/heads/main', 'isDraft': False}, 'repo', state)
        self.assertIn(', rewrites history', text.splitlines()[0])
        self.assertIn('**rewrites history**: the published commits are replaced', text)
        self.assertIn(f'dev pr push --id 7 --pin {dev_pr._push_pin(state)}', text)
        self.assertNotIn('git push', text)

    def test_the_document_carries_the_diff_and_the_push_command(self):
        (self.work / 'a.txt').write_text('two\n', encoding='utf-8')
        state = dev_pr._push_state(self.work, 'feat')
        text = dev_pr._push_review_markdown(7, '[PR 7 Fix](https://x)', {
            'sourceRefName': 'refs/heads/feat', 'targetRefName': 'refs/heads/main', 'isDraft': False}, 'repo', state)
        self.assertIn('| State | published |', text)
        self.assertEqual(text.splitlines()[0], f"- [ ] User approves: push to PR 7, pin {state['base'][:10]}.."
                                               f"{state['tree'][:10]}, commit after review (uncommitted changes)")
        self.assertIn('````diff\n', text)
        self.assertIn('+two', text)
        self.assertIn(f"dev pr push --id 7 --pin {state['base']}..{state['tree']}", text)

    def test_an_edit_in_the_same_clock_tick_as_the_index_reaches_the_reviewed_tree(self):
        # Windows' clock ticks every ~15 ms, so a same-size edit right after an index write can keep the size and time
        # the index recorded; git rehashes it only because the index's own time falls in that tick too.
        index, edited = self.work / '.git' / 'index', self.work / 'a.txt'
        tick = edited.stat().st_mtime_ns
        edited.write_text('two\n', encoding='utf-8')
        for path in (edited, index):
            os.utime(path, ns=(tick, tick))
        self.assertIn('+two', dev_pr._push_state(self.work, 'feat')['diff'])

    def test_a_merge_of_the_target_is_reviewed_against_the_target_not_its_history(self):
        # 18025898: a temporary branch at one upstream commit, with the target's whole history merged in locally.
        def commit(name, message):
            (self.work / name).write_text(f'{name}\n', encoding='utf-8')
            self.git(self.work, 'add', name)
            self.git(self.work, 'commit', '--quiet', '-m', message)
        self.git(self.work, 'checkout', '--quiet', '-b', 'main')
        commit('m1.txt', 'Target one')
        commit('m2.txt', 'Target two')
        self.git(self.work, 'push', '--quiet', 'origin', 'main')
        self.git(self.work, 'checkout', '--quiet', 'feat')
        commit('u.txt', 'Upstream')
        self.git(self.work, 'push', '--quiet', 'origin', 'feat')
        (self.work / 'u.txt').write_text('edited\n', encoding='utf-8')
        state = dev_pr._push_state(self.work, 'feat', 'main')
        self.assertEqual((state['merged'], state['since']), (0, state['base']))  # nothing of the target: unchanged
        self.git(self.work, 'checkout', '--quiet', '--', 'u.txt')
        self.git(self.work, 'merge', '--quiet', '--no-edit', 'origin/main')
        state = dev_pr._push_state(self.work, 'feat', 'main')
        self.assertEqual(len(state['commits']), 1)
        self.assertIn('Merge', state['commits'][0])
        self.assertEqual(state['merged'], 2)
        self.assertEqual(state['since'], self.git(self.work, 'rev-parse', 'origin/main'))
        self.assertIn('u.txt', state['stat'])
        self.assertNotIn('m1.txt', state['stat'] + state['diff'])
        text = dev_pr._push_review_markdown(7, '[PR 7 Fix](https://x)', {
            'sourceRefName': 'refs/heads/feat', 'targetRefName': 'refs/heads/main', 'isDraft': False}, 'repo', state)
        self.assertIn('| Pushes | 1 commit(s), plus 2 already in `main` |', text)
        self.assertIn(f"| Diff | against `main`, from their merge base `{state['since'][:10]}`", text)
        self.assertIn(f"dev pr push --id 7 --pin {state['base']}..{state['tree']}", text)
        self.assertEqual(state['dropped'], [])
        self.assertNotIn('## No longer changed', text)
        (self.work / 'u.txt').unlink()  # the merge drops the published PR's own change
        dropped = dev_pr._push_state(self.work, 'feat', 'main')
        self.assertEqual((dropped['dropped'], dropped['stat']), (['u.txt'], ''))
        head = dev_pr._push_review_markdown(7, '[PR 7 Fix](https://x)', {
            'sourceRefName': 'refs/heads/feat', 'targetRefName': 'refs/heads/main', 'isDraft': False}, 'repo',
            dropped).split('## Diff')[0]
        self.assertIn('## No longer changed', head)
        self.assertIn('- `u.txt`', head)
        self.git(self.work, 'checkout', '--quiet', '--', 'u.txt')
        whole = dev_pr._push_state(self.work, 'feat')  # without the target, as before: the whole history
        self.assertEqual((len(whole['commits']), whole['merged'], whole['since']), (3, 0, whole['base']))
        self.assertIn('m1.txt', whole['stat'])
        self.assertEqual(whole['tree'], state['tree'])

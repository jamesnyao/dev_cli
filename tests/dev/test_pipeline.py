"""Tests for `dev pipeline`: project selection, showing a definition, and previewing a run without creating one."""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import urllib.parse

import dev
from dev_cli.dev import pipeline as dev_pipeline
from dev_cli.core import ado_client
from dev_cli.core import dev_config
from dev_cli.core import terminal


YAML = '''trigger: none
parameters:
  - name: Target   # where to run
    type: string
    values:
      - Preprod
      - Prod

  # Lookup table, never set at queue time.
  - name: Config
    type: object
# a top-level comment
stages:
- stage: run
'''

DEFINITION = {
    'id': 42, 'name': 'Query', 'path': '\\Team',
    'repository': {'id': 'repo-id', 'name': 'es', 'type': 'TfsGit', 'defaultBranch': 'refs/heads/main'},
    'process': {'type': 2, 'yamlFilename': 'pipelines/query.yml'},
    'variables': {'Token': {'value': None, 'isSecret': True}, 'Mode': {'value': 'fast', 'allowOverride': True}},
}


class PipelineTestCase(unittest.TestCase):
    def setUp(self):
        self.dev = SimpleNamespace(
            load_config=Mock(return_value={'repos': [
                {'remoteUrl': 'https://dev.azure.com/org/Proj/_git/a'},
                {'remoteUrl': 'https://github.com/someone/b.git'}]}),
            ado_get_json=Mock(side_effect=self.get),
            ado_post_json=Mock(return_value={'finalYaml': 'expanded: yaml'}),
            ado_request=Mock(), emit_ok=Mock(), emit_error=Mock())
        # The ADO reads come through the injected `dev`; the settings and the output are read where they live.
        self.enterContext(patch.object(dev_config, 'load_config', self.dev.load_config))
        self.enterContext(patch.object(terminal, 'emit_ok', self.dev.emit_ok))
        self.enterContext(patch.object(terminal, 'emit_error', self.dev.emit_error))
        self.origin = self.enterContext(patch.object(
            dev_pipeline.subprocess, 'run', return_value=subprocess.CompletedProcess([], 128, '', 'not a repo')))

    @staticmethod
    def get(url, timeout=None):
        if '/build/definitions/42' in url:
            return DEFINITION
        if '/git/repositories/repo-id/items' in url:
            return {'content': YAML}
        return None

    def run_command(self, *arguments):
        output = StringIO()
        with redirect_stdout(output):
            status = dev_pipeline.main(list(arguments), self.dev)
        return status, output.getvalue()


class TestProject(PipelineTestCase):
    def test_explicit_then_origin_then_the_only_configured_project(self):
        self.assertEqual(dev_pipeline.project(SimpleNamespace(project='o/p')), ('o', 'p'))
        self.origin.return_value = subprocess.CompletedProcess([], 0, 'git@ssh.dev.azure.com:v3/x/Y/r\n', '')
        self.assertEqual(dev_pipeline.project(SimpleNamespace(project=None)), ('x', 'Y'))
        self.origin.return_value = subprocess.CompletedProcess([], 128, '', '')
        self.assertEqual(dev_pipeline.project(SimpleNamespace(project=None)), ('org', 'Proj'))

    def test_ambiguous_or_invalid_project_is_an_error(self):
        self.dev.load_config.return_value = {'repos': [{'remoteUrl': 'https://dev.azure.com/o/A/_git/a'},
                                                       {'remoteUrl': 'https://dev.azure.com/o/B/_git/b'}]}
        with self.assertRaisesRegex(ValueError, 'o/A, o/B'):
            dev_pipeline.project(SimpleNamespace(project=None))
        for value in ('noslash', 'o/', 'o/p/x'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                dev_pipeline.project(SimpleNamespace(project=value))

    def test_an_encoded_origin_or_configured_remote_names_the_project_and_is_quoted_once(self):
        remote = 'https://dev.azure.com/contoso/Team%20Project/_git/r'
        self.origin.return_value = subprocess.CompletedProcess([], 0, remote + '\n', '')
        self.assertEqual(dev_pipeline.project(SimpleNamespace(project=None)), ('contoso', 'Team Project'))
        self.assertEqual(self.run_command('show', '42')[0], 0)
        self.assertIn('/contoso/Team%20Project/_apis/build/definitions/42',
                      self.dev.ado_get_json.call_args_list[0].args[0])
        self.origin.return_value = subprocess.CompletedProcess([], 128, '', '')
        self.dev.load_config.return_value = {'repos': [{'remoteUrl': remote}]}
        self.assertEqual(dev_pipeline.project(SimpleNamespace(project=None)), ('contoso', 'Team Project'))


class TestCommands(PipelineTestCase):
    def test_parameters_block_is_the_top_level_block_as_written(self):
        block = dev_pipeline.parameters_block(YAML)
        self.assertTrue(block.startswith('parameters:\n  - name: Target   # where to run'))
        self.assertTrue(block.endswith('    type: object\n# a top-level comment'))
        self.assertNotIn('stages', block)
        self.assertEqual(dev_pipeline.parameters_block('steps:\n- script: echo\n'), '')

    def test_a_parameters_line_with_trailing_space_or_comment_still_starts_the_block(self):
        for header in ('parameters: ', 'parameters:  # queue-time inputs'):
            with self.subTest(header=header):
                text = YAML.replace('\nparameters:\n', f'\n{header}\n')
                self.assertTrue(dev_pipeline.parameters_block(text).startswith(header + '\n  - name: Target'))

    def test_show_reads_tags_as_tags_and_rejects_other_refs(self):
        self.run_command('show', '42', '--branch', 'refs/tags/v1')
        items = [call.args[0] for call in self.dev.ado_get_json.call_args_list if '/items?' in call.args[0]]  # pylint: disable=protected-access
        self.assertIn('versionDescriptor.version=v1&versionDescriptor.versionType=tag', items[-1])
        status, _ = self.run_command('show', '42', '--branch', 'refs/pull/7/merge')
        self.assertEqual(status, 1)
        self.assertIn('must name a branch or a tag', self.dev.emit_error.call_args.args[0])

    def test_show_prints_the_parameters_block_and_masks_secrets(self):
        status, output = self.run_command('show', '42')
        self.assertEqual(status, 0)
        self.assertIn('Query (42) in org/Proj\\Team', output)
        self.assertIn('Parameters at refs/heads/main:\nparameters:\n  - name: Target', output)
        self.assertIn('Variable Token = ***', output)
        self.assertIn('Variable Mode = fast (settable at queue time)', output)
        summary = json.loads(self.run_command('show', '42', '--json')[1])
        self.assertEqual((summary['variables']['Token']['value'], summary['parameters'].splitlines()[0]),
                         ('***', 'parameters:'))

    def test_preview_sends_previewrun_with_the_normalized_branch_and_parameters(self):
        status, output = self.run_command('run', '42', '--preview', '--yaml', '-b', 'user/me/x',
                                          '--commit', 'abc123', '--param', 'Target=Preprod')
        self.assertEqual((status, output), (0, 'expanded: yaml\n'))
        self.dev.ado_post_json.assert_called_once_with(  # pylint: disable=protected-access
            'https://dev.azure.com/org/Proj/_apis/pipelines/42/runs?api-version=7.1',
            {'previewRun': True, 'templateParameters': {'Target': 'Preprod'},
             'resources': {'repositories': {'self': {'refName': 'refs/heads/user/me/x', 'version': 'abc123'}}}})
        self.assertIn('no run was created', self.dev.emit_ok.call_args.args[0])

    def test_preview_names_each_pool_its_other_recent_users_and_a_tag_only_template_off_its_tag(self):
        self.dev.ado_post_json.return_value = {'finalYaml': '''resources:
  repositories:
  - repository: 1esPipelines
    type: git
    name: 1ESPipelineTemplates/1ESPipelineTemplates
    ref: 0123456789abcdef
  - repository: templates
    name: Edge/templates
    ref: refs/heads/main
stages:
- stage: build
  jobs:
  - job: compile
    pool:
      name: mac-stateless
      os: macos
  - job: gate
    pool: server
'''}  # pylint: disable=protected-access
        requests = [{'queueTime': '2026-12-17T20:00:00.1234567Z', 'definition': {'id': 7, 'name': 'Official Mac'}},
                    {'queueTime': '2026-12-16T20:00:00Z', 'definition': {'id': 7, 'name': 'Official Mac'}},
                    {'queueTime': '2026-12-17T21:00:00Z', 'definition': {'id': 42, 'name': 'Query'}},
                    {'queueTime': '2026-12-01T20:00:00Z', 'definition': {'id': 9, 'name': 'Old'}}]
        self.dev.ado_get_json.side_effect = lambda url, timeout=None: (  # pylint: disable=protected-access
            {'value': [{'id': 4698, 'name': 'mac-stateless'}]} if 'poolName=mac-stateless' in url
            else {'value': requests} if '/pools/4698/jobrequests' in url else None)
        with patch.object(dev_pipeline, 'datetime', wraps=dev_pipeline.datetime) as clock:
            clock.now.return_value = dev_pipeline.datetime(2026, 12, 17, 22, 0, tzinfo=dev_pipeline.timezone.utc)
            status, output = self.run_command('run', '42', '--preview', '-b', 'main')
        self.assertEqual(status, 0)
        self.assertEqual(output.splitlines(), [
            'Pool mac-stateless (4698): also used in the last 7 days by Official Mac (7) x2',
            'Template 1esPipelines: 1ESPipelineTemplates/1ESPipelineTemplates at 0123456789abcdef; it runs only from '
            'refs/tags/release, so the run would fail when its job starts',
            'Template templates: Edge/templates at refs/heads/main'])

    def test_rejected_preview_and_bad_requests_never_queue(self):
        self.dev.ado_post_json.return_value = None  # pylint: disable=protected-access
        self.assertEqual(self.run_command('run', '42', '-b', 'main')[0], 1)
        self.assertIn('rejected the request on refs/heads/main', self.dev.emit_error.call_args.args[0])
        self.assertEqual(self.dev.ado_post_json.call_count, 1)  # pylint: disable=protected-access
        self.dev.ado_post_json.reset_mock()  # pylint: disable=protected-access
        self.assertEqual(self.run_command('run', '42', '-b', 'main', '--param', 'Target')[0], 1)
        self.assertIn('NAME=VALUE', self.dev.emit_error.call_args.args[0])
        self.dev.ado_post_json.assert_not_called()  # pylint: disable=protected-access


class QueueTestCase(PipelineTestCase):
    BUILD = {'id': 7, 'definition': {'id': 42}, 'sourceBranch': 'refs/heads/main', 'sourceVersion': 'abc123ff',
             'templateParameters': {'Target': 'Preprod', 'Fast': 'false'}}

    def setUp(self):
        super().setUp()
        self.dev.ado_request.return_value = {'id': 7, '_links': {'web': {'href': 'https://example.invalid/7'}}}  # pylint: disable=protected-access
        self.dev.ado_patch_json = Mock(return_value={'status': 'cancelling'})  # pylint: disable=protected-access
        self.build = dict(self.BUILD)
        self.dev.ado_get_json.side_effect = lambda url, timeout=None: (  # pylint: disable=protected-access
            self.build if '/build/builds/7' in url else self.get(url))

    def queue(self, *params):
        return self.run_command('run', '42', '-b', 'main', '--commit', 'abc123', '--param', 'Target=Preprod',
                                *params)[0]


class TestQueue(QueueTestCase):
    def test_a_boolean_parameter_matches_regardless_of_case(self):
        self.build['templateParameters'] = {'Target': 'Preprod', 'Fast': 'True'}
        self.assertEqual(self.queue('--param', 'Fast=true'), 0, self.dev.emit_error.call_args)
        self.dev.ado_patch_json.assert_not_called()  # pylint: disable=protected-access

    def test_a_lost_or_empty_queue_response_says_a_run_may_exist(self):
        for response in (TimeoutError('timed out'), OSError('ADO POST response is not JSON'), None, {}):
            with self.subTest(response=response):
                self.dev.ado_request.side_effect = [response] if response is not None else None  # pylint: disable=protected-access
                self.dev.ado_request.return_value = response  # pylint: disable=protected-access
                self.assertEqual(self.queue(), 1)
                self.assertIn('may have created a run', self.dev.emit_error.call_args.args[0])
        self.dev.ado_patch_json.assert_not_called()  # pylint: disable=protected-access

    def test_a_matching_build_is_queued_after_its_preview_and_kept(self):
        self.assertEqual(self.queue(), 0, self.dev.emit_error.call_args)
        preview, queued = self.dev.ado_post_json.call_args.args[1], self.dev.ado_request.call_args.args[2]  # pylint: disable=protected-access
        self.assertEqual(preview, {**queued, 'previewRun': True})
        self.assertNotIn('previewRun', queued)
        self.dev.ado_patch_json.assert_not_called()  # pylint: disable=protected-access
        self.assertIn('build 7 on refs/heads/main at abc123: https://example.invalid/7',
                      self.dev.emit_ok.call_args.args[0])

    def test_a_build_that_differs_from_the_request_is_cancelled_at_once(self):
        self.build.update(sourceBranch='refs/heads/other', templateParameters={'Target': 'Prod'})
        self.assertEqual(self.queue(), 1)
        self.dev.ado_patch_json.assert_called_once_with(  # pylint: disable=protected-access
            'https://dev.azure.com/org/Proj/_apis/build/builds/7?api-version=7.1', {'status': 'cancelling'})
        message = self.dev.emit_error.call_args.args[0]
        for part in ('branch refs/heads/other instead of refs/heads/main', 'Target=Prod instead of Preprod',
                     'cancelled it'):
            self.assertIn(part, message)

    def test_an_unreadable_build_is_cancelled_and_a_failed_cancel_is_loud(self):
        self.build = None
        self.dev.ado_patch_json.return_value = None  # pylint: disable=protected-access
        self.assertEqual(self.queue(), 1)
        message = self.dev.emit_error.call_args.args[0]
        self.assertIn('could not be re-read', message)
        self.assertIn('CANCEL FAILED', message)

    def test_a_lost_cancel_response_is_loud(self):
        self.build = None
        self.dev.ado_patch_json.side_effect = TimeoutError('timed out')  # pylint: disable=protected-access
        self.assertEqual(self.queue(), 1)
        message = self.dev.emit_error.call_args.args[0]
        self.assertIn('CANCEL FAILED', message)
        self.assertIn('Build 7', message)

    def test_a_failed_queue_cancels_nothing_and_cancel_cancels_a_build(self):
        self.dev.ado_request.side_effect = ado_client.AdoError('ADO POST failed (400): bad parameter', 400)  # pylint: disable=protected-access
        self.assertEqual(self.queue(), 1)
        self.assertIn('(400): bad parameter); no run was created', self.dev.emit_error.call_args.args[0])
        self.dev.ado_patch_json.assert_not_called()  # pylint: disable=protected-access
        self.assertEqual(self.run_command('cancel', '5')[0], 0)
        self.dev.ado_patch_json.assert_called_once_with(  # pylint: disable=protected-access
            'https://dev.azure.com/org/Proj/_apis/build/builds/5?api-version=7.1', {'status': 'cancelling'})


REGISTER = '''# Pipeline authorizations

| Decision | Pipeline | Key parameters | State | Evidence |
| --- | --- | --- | --- | --- |
| PA-098 | Query (42) | Target=Prod | Consumed | run 1 |
| PA-099 | Query (42) | Target=Preprod | Approved once | "yes" |
| PA-097 | Query (42) | any | Approved standing | "always" |
| PA-096 | Any existing pipeline | Standing delegation: the lead approves read-only runs. Use 1 (old): x. | Approved standing | "go" |

## Standing grants

| Decision | Project | Pipelines | Branches | Parameters | Condition |
| --- | --- | --- | --- | --- | --- |
| PA-032 | org/Proj | 43, 44 | any | any | verify the run is read-only |
| PA-048 | org/Proj | 45 | main, user/* | Delete=false; Days=30, 60 | |
| PA-028 | org/Proj | pr-policy | any | any | configured defaults only |
'''


class TestAuthorization(QueueTestCase):
    def setUp(self):
        super().setUp()
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.register = folder / 'register.md'
        self.register.write_text(REGISTER, encoding='utf-8')
        self.dev.load_config.return_value = {**self.dev.load_config.return_value, 'pipelineRegister': '~/register.md'}
        self.enterContext(patch.object(dev_pipeline, 'expand_config_path', return_value=str(self.register)))

    def test_allowed_names_the_covering_grant_and_its_condition(self):
        status, out = self.run_command('allowed', '43', '-b', 'refs/heads/user/x/probe', '--param', 'Query=anything')
        self.assertEqual(status, 0)
        self.assertIn('Covered by PA-032: verify the run is read-only', out)
        self.assertIn("PR-policy evaluations: PA-028: configured defaults only (queue them through the PR's policy",
                      out)

    def test_a_grant_constrains_only_the_branch_and_parameters_it_names(self):
        cases = [(['-b', 'user/a/fix', '--param', 'Delete=False', '--param', 'Days=30', '--param', 'Other=x'], 0),
                 (['-b', 'main', '--param', 'Delete=false', '--param', 'Days=60'], 0),
                 (['-b', 'main', '--param', 'Delete=false', '--param', 'Days=90'], 1),
                 (['-b', 'main', '--param', 'Delete=true', '--param', 'Days=30'], 1),
                 (['-b', 'main', '--param', 'Delete=false'], 1),
                 (['-b', 'release/1', '--param', 'Delete=false', '--param', 'Days=30'], 1)]
        for arguments, expected in cases:
            with self.subTest(arguments=arguments):
                status, out = self.run_command('allowed', '45', *arguments)
                self.assertEqual(status, expected, out)
                self.assertIn('Covered by PA-048' if expected == 0 else 'not authorized: no standing grant', out)

    def test_a_branch_restricted_grant_covers_a_commit_only_when_the_branch_contains_it(self):
        row = ('| PA-064 | org/Proj | 133759 | user/*, master | DeploymentTarget=Staging, Preprod; ClusterGroup=staging, '
               'preprod, ALL; DeploymentMethod=Sequential; DeployToMacs=false | reviewed source |\n')
        self.register.write_text(REGISTER.replace('| PA-032 |', row + '| PA-032 |'), encoding='utf-8')
        tip, other = '82e960ee1ac7c36aee98fba8433f769992b2989f', 'c31d5677a96ed08f048c1fda340d09bd21ecf831'
        diffs = {tip: {'baseCommit': tip, 'targetCommit': tip, 'commonCommit': tip},
                 other: {'baseCommit': other, 'targetCommit': tip, 'commonCommit': '043b8306255145e86b1506418a90a5e2'}}
        reads = []

        def get(url, timeout=None):
            reads.append(url)
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            if '/build/definitions/133759' in url:
                return {**DEFINITION, 'id': 133759}
            if '/git/repositories/repo-id/diffs/commits' in url and query['targetVersion'] == ['master']:
                return diffs.get(query['baseVersion'][0])
            return self.build if '/build/builds/7' in url else self.get(url)
        self.dev.ado_get_json.side_effect = get  # pylint: disable=protected-access
        parameters = {'DeploymentTarget': 'Preprod', 'ClusterGroup': 'preprod', 'DeploymentMethod': 'Sequential',
                      'DeployToMacs': 'false'}
        self.build.update(definition={'id': 133759}, sourceBranch='refs/heads/master', sourceVersion=tip,
                          templateParameters=parameters)
        arguments = ['133759', '-b', 'master', *(f'--param={key}={value}' for key, value in parameters.items())]
        self.assertEqual(self.run_command('run', *arguments, '--commit', tip)[0], 0, self.dev.emit_error.call_args)
        self.assertIn(f'at {tip}: https://example.invalid/7 (authorized by PA-064: reviewed source)',
                      self.dev.emit_ok.call_args.args[0])
        self.assertIn('Covered by PA-064: reviewed source\n', self.run_command('allowed', *arguments, '--commit', tip)[1])
        self.dev.ado_request.reset_mock()  # pylint: disable=protected-access
        for commit, reason in ((other, f'master does not contain {other}'),
                               ('82e960ee1a', 'could not confirm master contains 82e960ee1a: the read failed, or ADO '
                                              'has no commit with that full SHA')):
            with self.subTest(commit=commit):
                self.assertEqual(self.run_command('run', *arguments, '--commit', commit)[0], 1)
                self.assertIn(f'with these parameters ({reason}; a branch-restricted grant covers --commit only on its '
                              f'branch); record a decision', self.dev.emit_error.call_args.args[0])
                status, out = self.run_command('allowed', *arguments, '--commit', commit)
                self.assertEqual(status, 1)
                self.assertIn(f'({reason};', out)
        self.dev.ado_request.assert_not_called()  # pylint: disable=protected-access
        reads.clear()
        for command in (['allowed', *arguments], ['allowed', '43', '-b', 'main', '--commit', other]):
            with self.subTest(command=command):
                self.assertEqual(self.run_command(*command)[0], 0)
        self.assertEqual(reads, [], 'a tip run or an any-branch grant reads no commit diff')

    def test_run_refuses_an_uncovered_run_before_previewing_it(self):
        self.assertEqual(self.queue(), 1)
        self.assertIn('Not authorized: no standing grant in register.md covers pipeline 42',
                      self.dev.emit_error.call_args.args[0])
        self.dev.ado_post_json.assert_not_called()  # pylint: disable=protected-access
        self.dev.ado_request.assert_not_called()  # pylint: disable=protected-access

    def test_run_previews_an_uncovered_run_and_says_so(self):
        self.assertEqual(self.run_command('run', '42', '-b', 'main', '--preview')[0], 0)
        self.assertIn('No standing grant covers it.', self.dev.emit_ok.call_args.args[0])
        self.dev.ado_request.assert_not_called()  # pylint: disable=protected-access

    def test_run_queues_with_an_approved_decision_and_names_it(self):
        self.assertEqual(self.queue('--pa', 'PA-099'), 0, self.dev.emit_error.call_args)
        self.assertIn('(authorized by PA-099 (Approved once))', self.dev.emit_ok.call_args.args[0])
        for pipeline, decision, reason in (('42', 'PA-098', 'is Consumed'), ('42', 'PA-404', 'has 0 decision rows'),
                                           ('42', 'PA-097', 'is Approved standing'),
                                           ('46', 'PA-099', 'does not name pipeline 46')):
            with self.subTest(decision=decision, pipeline=pipeline):
                self.dev.ado_request.reset_mock()  # pylint: disable=protected-access
                self.assertEqual(self.run_command('run', pipeline, '-b', 'main', '--pa', decision)[0], 1)
                self.assertIn(f'--pa {decision} {reason}'.replace(f'{decision} has', f'{decision}: the register has'),
                              self.dev.emit_error.call_args.args[0])
                self.dev.ado_request.assert_not_called()  # pylint: disable=protected-access

    def test_a_standing_delegation_runs_only_with_use_and_records_each_use_with_its_run(self):
        for arguments, reason in ((('--pa', 'PA-096'), 'is a standing delegation; add --use'),
                                  (('--pa', 'PA-099', '--use', 'x'), 'is a one-off decision'),
                                  (('--use', 'x'), '--use records a use of the standing delegation')):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.queue(*arguments), 1)
                self.assertIn(reason, self.dev.emit_error.call_args.args[0])
        self.dev.ado_request.assert_not_called()  # pylint: disable=protected-access
        self.assertEqual(self.queue('--pa', 'PA-096', '--use', 'Read-only check, approved by the lead 14:40.'), 0,
                         self.dev.emit_error.call_args)
        self.dev.ado_request.side_effect = ado_client.AdoError('ADO POST failed (400): bad parameter', 400)  # pylint: disable=protected-access
        self.assertEqual(self.queue('--pa', 'PA-096', '--use', 'Retry with a fixed parameter'), 1)
        row = next(line for line in self.register.read_text(encoding='utf-8').splitlines()
                   if line.startswith('| PA-096 |'))
        self.assertRegex(row, r'Use 1 \(old\): x\. Use 2 \(\w+ \d+, \d\d:\d\d, recorded by dev pipeline run\): '
                              r'Read-only check, approved by the lead 14:40; pipeline 42 on refs/heads/main at abc123\. '
                              r'Use 2: queued as run 7\. Use 3 \(.+\): Retry with a fixed parameter; .+ Use 3: not '
                              r'queued \(ADO POST failed \(400\): bad parameter\)\. \| Approved standing \| "go" \|$')

    def test_an_explicit_pa_decides_even_when_a_standing_grant_also_covers_the_run(self):
        grant = '| PA-047 | org/Proj | 42 | any | any | always |\n'
        text = REGISTER.replace('Use 1 (old): x.', 'Use 1 (old): x. Use 2 (approved 12-22, Lead): rerun.')
        self.register.write_text(text.replace('| PA-032 |', grant + '| PA-032 |'), encoding='utf-8')
        self.assertEqual(self.queue(), 0, self.dev.emit_error.call_args)
        self.assertIn('(authorized by PA-047: always)', self.dev.emit_ok.call_args.args[0])
        self.assertEqual(self.queue('--pa', 'PA-096', '--use', '2'), 0, self.dev.emit_error.call_args)
        self.assertIn('(authorized by PA-096 (Approved standing))', self.dev.emit_ok.call_args.args[0])
        self.assertIn('Use 2: queued as run 7.', self.register.read_text(encoding='utf-8'))
        self.dev.ado_request.reset_mock()  # pylint: disable=protected-access
        for arguments, reason in ((('--pa', 'PA-096', '--use', '2'), 'already records use 2 as run'),
                                  (('--pa', 'PA-098'), '--pa PA-098 is Consumed')):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.queue(*arguments), 1)
                self.assertIn(reason, self.dev.emit_error.call_args.args[0])
        self.dev.ado_request.assert_not_called()  # pylint: disable=protected-access

    def test_a_numbered_use_binds_to_its_approval_once_and_text_naming_a_use_is_refused(self):
        cell = ('Standing delegation: the lead approves read-only runs. Use 10 (approved December 17, 09:42 PST, '
                'Lead): R0d. Used: run 168073168. Use 19 (approved 12-22 15:1x, Lead; owner Ada): baseline at '
                '`61844a4374`. Use 19 spent: run 168876988 failed at parse. Use 20 (approved 12-22 15:2x, Lead): one '
                'rerun at `7ac6bf0c73`. Use 21 (approved 12-22 15:3x, Lead): probe, after use 19\'s run. Use 22 '
                '(approved 12-22 15:4x, Lead): caller read. Use 22 run (Ada, 12-22 15:44): queued as run 168880976.')
        self.register.write_text(REGISTER.replace('Standing delegation: the lead approves read-only runs. Use 1 (old): '
                                                  'x.', cell), encoding='utf-8')

        def row():
            return next(line for line in self.register.read_text(encoding='utf-8').splitlines()
                        if line.startswith('| PA-096 |'))
        self.assertEqual(self.queue('--pa', 'PA-096', '--use', '20'), 0, self.dev.emit_error.call_args)
        self.assertRegex(row(), r'Use 22 run \(Ada, 12-22 15:44\): queued as run 168880976\. Use 20 run \(\w+ \d+, '
                                r'\d\d:\d\d, recorded by dev pipeline run\): pipeline 42 on refs/heads/main at abc123\. '
                                r'Use 20: queued as run 7\. \|')
        self.assertNotIn('Use 23', row())
        self.dev.ado_request.reset_mock()  # pylint: disable=protected-access
        for use, reason in (('20', 'already records use 20 as run'), ('22', 'already records use 22 as run'),
                            ('19', 'already records use 19 as run'), ('10', 'already records use 10 as run'),
                            ('23', 'has no "Use 23 (approved ..." entry'),
                            ('Use 21 run (Ada): probe, approved 15:3x', 'pass its number: --use 21')):
            with self.subTest(use=use):
                self.assertEqual(self.queue('--pa', 'PA-096', '--use', use), 1)
                self.assertIn(reason, self.dev.emit_error.call_args.args[0])
        self.dev.ado_request.assert_not_called()  # pylint: disable=protected-access
        recorded = row()

        def spent_meanwhile(url, body):
            self.register.write_text(self.register.read_text(encoding='utf-8').replace(
                'Use 20: queued as run 7.', 'Use 20: queued as run 7. Use 21 spent: run 8, by hand.'), encoding='utf-8')
            return {'finalYaml': 'steps: []'}
        self.dev.ado_post_json.side_effect = spent_meanwhile  # pylint: disable=protected-access
        self.assertEqual(self.queue('--pa', 'PA-096', '--use', '21'), 1)
        self.assertIn('already records use 21 as run', self.dev.emit_error.call_args.args[0])
        self.dev.ado_request.assert_not_called()  # pylint: disable=protected-access
        self.assertEqual(row(), recorded.replace('Use 20: queued as run 7.',
                                                 'Use 20: queued as run 7. Use 21 spent: run 8, by hand.'))

    def test_run_queues_a_covered_run_and_names_its_grant(self):
        self.build['definition'] = {'id': 43}
        self.assertEqual(self.run_command('run', '43', '-b', 'main', '--commit', 'abc123', '--param',
                                          'Target=Preprod')[0], 0, self.dev.emit_error.call_args)
        self.assertIn('(authorized by PA-032: verify the run is read-only)', self.dev.emit_ok.call_args.args[0])

    def test_a_malformed_or_missing_grants_table_fails_closed(self):
        for text in (REGISTER.replace('| PA-048 | org/Proj | 45 |', '| PA-048 | org/Proj | x45 |'),
                     REGISTER.replace('Delete=false; Days=30', 'Delete; Days=30'),
                     REGISTER.replace('| pr-policy |', '| 45, pr-policy |'),
                     REGISTER.replace('## Standing grants', '## Other')):
            with self.subTest(text=text[-120:]):
                self.register.write_text(text, encoding='utf-8')
                self.assertEqual(self.run_command('allowed', '43', '-b', 'main')[0], 1)
                self.assertEqual(self.queue(), 1)
                self.dev.ado_request.assert_not_called()  # pylint: disable=protected-access


class TestDispatch(unittest.TestCase):
    def test_dev_pipeline_passes_its_arguments_to_the_pipeline_command(self):
        with patch.object(dev.sys, 'argv', ['dev', 'pipeline', 'run', '42', '--preview', '-b', 'main']), \
                patch.object(dev_pipeline, 'main', return_value=0) as command:
            self.assertEqual(dev.main(), 0)
        self.assertEqual(command.call_args.args[0], ['run', '42', '--preview', '-b', 'main'])


if __name__ == '__main__':
    unittest.main()

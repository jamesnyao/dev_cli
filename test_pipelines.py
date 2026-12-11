"""Tests for `dev pipeline`: project selection, showing a definition, and previewing a run without creating one."""

from contextlib import redirect_stdout
from io import StringIO
import json
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import dev
import pipelines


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
            _parse_ado_remote=dev._parse_ado_remote,  # pylint: disable=protected-access
            load_config=Mock(return_value={'repos': [
                {'remoteUrl': 'https://dev.azure.com/org/Proj/_git/a'},
                {'remoteUrl': 'https://github.com/someone/b.git'}]}),
            _ado_get_json=Mock(side_effect=self.get),
            _ado_post_json=Mock(return_value={'finalYaml': 'expanded: yaml'}),
            emit_ok=Mock(), emit_error=Mock())
        self.origin = self.enterContext(patch.object(
            pipelines.subprocess, 'run', return_value=subprocess.CompletedProcess([], 128, '', 'not a repo')))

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
            status = pipelines.main(list(arguments), self.dev)
        return status, output.getvalue()


class TestProject(PipelineTestCase):
    def test_explicit_then_origin_then_the_only_configured_project(self):
        self.assertEqual(pipelines.project(SimpleNamespace(project='o/p'), self.dev), ('o', 'p'))
        self.origin.return_value = subprocess.CompletedProcess([], 0, 'git@ssh.dev.azure.com:v3/x/Y/r\n', '')
        self.assertEqual(pipelines.project(SimpleNamespace(project=None), self.dev), ('x', 'Y'))
        self.origin.return_value = subprocess.CompletedProcess([], 128, '', '')
        self.assertEqual(pipelines.project(SimpleNamespace(project=None), self.dev), ('org', 'Proj'))

    def test_ambiguous_or_invalid_project_is_an_error(self):
        self.dev.load_config.return_value = {'repos': [{'remoteUrl': 'https://dev.azure.com/o/A/_git/a'},
                                                       {'remoteUrl': 'https://dev.azure.com/o/B/_git/b'}]}
        with self.assertRaisesRegex(ValueError, 'o/A, o/B'):
            pipelines.project(SimpleNamespace(project=None), self.dev)
        for value in ('noslash', 'o/', 'o/p/x'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                pipelines.project(SimpleNamespace(project=value), self.dev)


class TestCommands(PipelineTestCase):
    def test_parameters_block_is_the_top_level_block_as_written(self):
        block = pipelines.parameters_block(YAML)
        self.assertTrue(block.startswith('parameters:\n  - name: Target   # where to run'))
        self.assertTrue(block.endswith('    type: object\n# a top-level comment'))
        self.assertNotIn('stages', block)
        self.assertEqual(pipelines.parameters_block('steps:\n- script: echo\n'), '')

    def test_a_parameters_line_with_trailing_space_or_comment_still_starts_the_block(self):
        for header in ('parameters: ', 'parameters:  # queue-time inputs'):
            with self.subTest(header=header):
                text = YAML.replace('\nparameters:\n', f'\n{header}\n')
                self.assertTrue(pipelines.parameters_block(text).startswith(header + '\n  - name: Target'))

    def test_show_reads_tags_as_tags_and_rejects_other_refs(self):
        self.run_command('show', '42', '--branch', 'refs/tags/v1')
        items = [call.args[0] for call in self.dev._ado_get_json.call_args_list if '/items?' in call.args[0]]  # pylint: disable=protected-access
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
        self.dev._ado_post_json.assert_called_once_with(  # pylint: disable=protected-access
            'https://dev.azure.com/org/Proj/_apis/pipelines/42/runs?api-version=7.1',
            {'previewRun': True, 'templateParameters': {'Target': 'Preprod'},
             'resources': {'repositories': {'self': {'refName': 'refs/heads/user/me/x', 'version': 'abc123'}}}})
        self.assertIn('no run was created', self.dev.emit_ok.call_args.args[0])

    def test_rejected_preview_and_bad_requests_fail_without_a_run(self):
        self.dev._ado_post_json.return_value = None  # pylint: disable=protected-access
        self.assertEqual(self.run_command('run', '42', '--preview', '-b', 'main')[0], 1)
        self.assertIn('rejected the request on refs/heads/main', self.dev.emit_error.call_args.args[0])
        self.dev._ado_post_json.reset_mock()  # pylint: disable=protected-access
        for arguments, message in ((['-b', 'main'], 'add --preview'),
                                   (['--preview', '-b', 'main', '--param', 'Target'], 'NAME=VALUE')):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.run_command('run', '42', *arguments)[0], 1)
                self.assertIn(message, self.dev.emit_error.call_args.args[0])
        self.dev._ado_post_json.assert_not_called()  # pylint: disable=protected-access



class TestDispatch(unittest.TestCase):
    def test_dev_pipeline_passes_its_arguments_to_the_pipeline_command(self):
        with patch.object(dev.sys, 'argv', ['dev', 'pipeline', 'run', '42', '--preview', '-b', 'main']), \
                patch.object(pipelines, 'main', return_value=0) as command:
            self.assertEqual(dev.main(), 0)
        self.assertEqual(command.call_args.args[0], ['run', '42', '--preview', '-b', 'main'])


if __name__ == '__main__':
    unittest.main()

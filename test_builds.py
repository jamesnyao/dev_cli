"""Tests for read-only Azure DevOps build and log inspection."""

import json
import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import builds
import dev


PROJECT = 'contoso/Team Project'
ROOT = 'https://dev.azure.com/contoso/Team%20Project'
ENDPOINT = f'{ROOT}/_apis/build/builds/701'
QUERY = '?api-version=7.1'
FAILED = {'type': 'Task', 'name': 'Execute tests', 'result': 'failed', 'log': {'id': 10}}
PASSED = {'type': 'Task', 'name': 'Execute tests later', 'result': 'succeeded', 'log': {'id': 11}}
BUILD = {
    'id': 701, 'status': 'completed', 'result': 'failed', 'buildNumber': '20261214.1',
    'sourceBranch': 'refs/heads/feature', 'sourceVersion': 'abc123',
}


class TestBuildCommands(unittest.TestCase):

    def setUp(self):
        self.request = Mock()
        self.cli = SimpleNamespace(_ado_request=self.request, emit_error=Mock())

    def run_command(self, *arguments):
        output = StringIO()
        with redirect_stdout(output):
            status = builds.main([*arguments, '--project', PROJECT], self.cli)
        return status, output.getvalue()

    def test_show_reports_status_result_and_failed_timeline_records(self):
        self.request.side_effect = [BUILD, {'records': [FAILED, PASSED]}]
        status, output = self.run_command('show', '701', '--json')
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(output), {
            'id': 701, 'name': '20261214.1', 'status': 'completed', 'result': 'failed',
            'source': 'refs/heads/feature', 'commit': 'abc123', 'url': f'{ROOT}/_build/results?buildId=701',
            'failures': [{'name': 'Execute tests', 'type': 'Task', 'log_id': 10}],
        })
        self.assertEqual(self.request.call_args_list, [
            call('GET', ENDPOINT + QUERY, text=False),
            call('GET', ENDPOINT + '/timeline' + QUERY, text=False),
        ])

    def test_not_started_build_reports_unavailable_timeline_without_requesting_it(self):
        self.request.return_value = dict(BUILD, status='notStarted', result=None)
        status, output = self.run_command('show', '701', '--json')
        self.assertEqual(status, 0)
        data = json.loads(output)
        self.assertEqual(data['status'], 'notStarted')
        self.assertIsNone(data['result'])
        self.assertIsNone(data['failures'])
        self.request.assert_called_once_with('GET', ENDPOINT + QUERY, text=False)

    def test_show_reports_incomplete_timeline_without_a_success_shaped_summary(self):
        self.request.side_effect = [BUILD, {}]
        self.assertEqual(self.run_command('show', '701', '--json'), (1, ''))
        self.assertIn('incomplete: Invalid build timeline', self.cli.emit_error.call_args.args[0])

    def test_log_reads_only_the_exact_named_step_as_plain_text(self):
        self.request.side_effect = [{'records': [FAILED, PASSED]}, 'first line\r\nsecond line']
        self.assertEqual(self.run_command('log', '701', '--step', 'execute TESTS'), (0, 'first line\nsecond line'))
        self.assertEqual(self.request.call_args_list, [
            call('GET', ENDPOINT + '/timeline' + QUERY, text=False),
            call('GET', ENDPOINT + '/logs/10' + QUERY, text=True),
        ])

    def test_known_log_id_reads_one_log_without_a_timeline_or_log_listing(self):
        self.request.return_value = 'selected log\n'
        self.assertEqual(self.run_command('log', '701', '--log-id', '10'), (0, 'selected log\n'))
        self.request.assert_called_once_with('GET', ENDPOINT + '/logs/10' + QUERY, text=True)

    def test_log_id_must_be_positive_and_mutually_exclusive_with_step(self):
        self.assertEqual(self.run_command('log', '701', '--log-id', '0'), (1, ''))
        self.assertIn('--log-id must be a positive integer', self.cli.emit_error.call_args.args[0])
        with patch('sys.stderr', new_callable=StringIO) as errors, self.assertRaises(SystemExit):
            self.run_command('log', '701', '--log-id', '10', '--step', 'Execute tests')
        self.assertIn('not allowed with argument --log-id', errors.getvalue())
        self.request.assert_not_called()

    def test_missing_ambiguous_or_logless_step_does_not_guess_a_log(self):
        for label, records, diagnostic in (
                ('missing', [PASSED], 'No timeline record'),
                ('ambiguous', [FAILED, dict(FAILED, log={'id': 12})], 'Multiple timeline records'),
                ('logless', [dict(FAILED, log=None)], 'No log available')):
            with self.subTest(label=label):
                self.request.reset_mock()
                self.request.return_value = {'records': records}
                self.assertEqual(self.run_command('log', '701', '--step', 'Execute tests'), (1, ''))
                self.assertIn(diagnostic, self.cli.emit_error.call_args.args[0])
                self.request.assert_called_once_with('GET', ENDPOINT + '/timeline' + QUERY, text=False)

    def test_all_logs_are_printed_in_log_id_order(self):
        self.request.side_effect = [{'value': [{'id': 10}, {'id': 2}]}, 'setup', 'tests\n']
        self.assertEqual(self.run_command('log', '701'), (0, '== Log 2 ==\nsetup\n== Log 10 ==\ntests\n'))
        self.assertEqual(self.request.call_args_list, [
            call('GET', ENDPOINT + '/logs' + QUERY, text=False),
            call('GET', ENDPOINT + '/logs/2' + QUERY, text=True),
            call('GET', ENDPOINT + '/logs/10' + QUERY, text=True),
        ])

    def test_failed_log_read_preserves_prior_output_and_reports_incomplete(self):
        self.request.side_effect = [{'value': [{'id': 2}, {'id': 10}]}, 'setup\n', TimeoutError('timeout')]
        self.assertEqual(self.run_command('log', '701'), (1, '== Log 2 ==\nsetup\n'))
        self.assertIn('incomplete: Log 10 unavailable', self.cli.emit_error.call_args.args[0])

    def test_build_cli_dispatch_passes_subcommand_options_to_reader(self):
        with patch('sys.argv', ['dev', 'build', 'log', '701', '--step', 'Tests']), \
                patch('dev.trust_claude_workspace'), patch('dev.get_base_path', return_value='.'), \
                patch('builds.main', return_value=7) as dispatch:
            self.assertEqual(dev.main(), 7)
        dispatch.assert_called_once_with(['log', '701', '--step', 'Tests'], dev)

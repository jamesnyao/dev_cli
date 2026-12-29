"""Tests for read-only Azure DevOps build and log inspection."""

import json
import unittest
import urllib.parse
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from dev_cli.dev import build as dev_build
from dev_cli.dev.build import progress
import dev
from dev_cli.core import ado_client
from dev_cli.core import terminal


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
        self.cli = SimpleNamespace(ado_request=self.request, emit_error=Mock())
        self.enterContext(patch.object(terminal, 'emit_error', self.cli.emit_error))

    def run_command(self, *arguments):
        output = StringIO()
        with redirect_stdout(output):
            status = dev_build.main([*arguments, '--project', PROJECT], self.cli)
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
                patch('dev.trust_claude_workspace'), patch('dev_cli.core.dev_config.get_base_path', return_value='.'), \
                patch.object(dev_build, 'main', return_value=7) as dispatch:
            self.assertEqual(dev.main(), 7)
        dispatch.assert_called_once_with(['log', '701', '--step', 'Tests'], ado_client)


def stamp(hour, minute, second=0):
    return datetime(2026, 12, 18, hour, minute, second, tzinfo=timezone.utc)


def iso(moment):
    return moment.strftime('%Y-%m-%dT%H:%M:%S.0000000Z')


def clock(moment):
    return f'{moment.astimezone():%I:%M %p}'.lstrip('0')


def record(ident, kind, name=None, parent=None, start=None, finish=None, **fields):
    return dict({'id': ident, 'type': kind, 'name': name, 'parentId': parent, 'startTime': start and iso(start),
                 'finishTime': finish and iso(finish)}, **fields)


def job(name, start, finish=None, step_start=None, step_finish=None, log=7):
    state = 'completed' if finish else 'inProgress'
    return [record('s', 'Stage', 'Build', None, start, finish), record('p', 'Phase', name, 's'),
            record('j', 'Job', name, 'p', start, finish, state=state),
            record('t0', 'Task', 'Checkout', 'j', start, start, state='completed', result='succeeded', order=1),
            record('t1', 'Task', 'Execute autoninja', 'j', step_start, step_finish, state=state, order=2,
                   log={'id': log}),
            record('t2', 'Task', 'Run tests', 'j', step_finish and step_finish, finish and step_finish
                   and step_finish.replace(minute=30), state='completed' if finish else 'pending', order=3)]


class FakeAdo:
    """Builds, timelines, log line ranges and filtered build lists, as ADO's REST API serves them."""

    def __init__(self, builds_by_id, timelines, logs, lists):
        self.builds, self.timelines, self.logs, self.lists, self.reads = builds_by_id, timelines, logs, lists, []

    def __call__(self, method, url, text=False):
        parts = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parts.query))
        path = parts.path.split('/_apis/build/')[1].split('/')
        self.reads.append('/'.join(path[1:]) or f"list {query.get('tagFilters')}")
        if path == ['builds']:
            return {'value': self.lists.get(query.get('tagFilters'), [])}
        build = int(path[1])
        if len(path) == 2:
            if build not in self.builds:
                raise OSError('HTTP 404')
            return self.builds[build]
        if path[2] == 'timeline':
            return {'records': self.timelines[build]}
        if len(path) == 3:
            return {'value': [{'id': log, 'lineCount': len(lines)} for log, lines in self.logs[build].items()]}
        lines = self.logs[build][int(path[3])]
        return '\r\n'.join(lines[int(query['startLine']) - 1:int(query['endLine'])])


NOW = stamp(23, 0)
DEFINITION = {'id': 9, 'name': 'pr-build'}
RUNNING = {'id': 701, 'status': 'inProgress', 'startTime': iso(stamp(22, 0)), 'definition': DEFINITION,
           'tags': ['Config-ios'], 'templateParameters': {'flavor': 'ios'}}
# One ninja line every 3 seconds from the step's start at 22:20, 50 targets apart: 39,000 by 22:59, uploaded
# a minute behind.
COMPILE_LOG = [f'{iso(stamp(22, 20) + timedelta(seconds=3 * line))} [{line * 50}/100000] 1m S CXX obj/{line}.o'
               for line in range(781)]
REFERENCE = {'id': 703, 'status': 'completed', 'result': 'succeeded', 'startTime': iso(stamp(20, 0)),
             'finishTime': iso(stamp(21, 50)), 'definition': DEFINITION, 'templateParameters': {'flavor': 'ios'}}


class TestBuildProgress(unittest.TestCase):

    def setUp(self):
        self.ado = FakeAdo(
            {701: RUNNING, 703: REFERENCE},
            {701: job('iOS', stamp(22, 0), step_start=stamp(22, 20)),
             703: job('iOS', stamp(20, 0), stamp(21, 20), stamp(20, 10), stamp(21, 0)),
             704: job('Android', stamp(21, 0), stamp(22, 20), stamp(21, 10), stamp(22, 0))},
            {701: {7: COMPILE_LOG}, 703: {}},
            {'Config-ios': [dict(REFERENCE, id=702, result='canceled')],
             None: [dict(REFERENCE, id=704, finishTime=iso(stamp(22, 40)), templateParameters={'flavor': 'android'}),
                    REFERENCE]})
        self.cli = SimpleNamespace(ado_request=self.ado, emit_error=Mock())
        self.enterContext(patch.object(terminal, 'emit_error', self.cli.emit_error))

    def lines(self, build, reference=None, until=None):
        return progress.lines(self.cli, ROOT, build, reference, until, now=NOW)

    def test_the_headline_is_how_long_until_the_awaited_step_ends_by_the_latest_same_flavor_run(self):
        # The reference finished the compile 50 minutes after starting it, its tests 30 minutes later and the run
        # 20 after that; this compile started at 22:20, so by the reference it ends 23:10, its tests 23:40.
        detail = f'ninja 39,000/100,000 (39%) as of {clock(stamp(22, 59))}; run 60 of about 110 min (ref 703)'
        expected = [f'iOS 701: run ends in about 60 min (ETA {clock(stamp(23, 0) + timedelta(hours=1))}); '
                    f'now Execute autoninja 40 of about 50 min; {detail}']
        self.assertEqual(self.lines(701), expected)
        self.assertEqual(self.lines(701, until='autoninja'), [
            f'iOS 701: Execute autoninja running, ends in about 10 min (ETA {clock(stamp(23, 10))}); {detail}'])
        self.assertEqual(self.lines(701, until='tests'), [
            f'iOS 701: Run tests not reached, ends in about 40 min (ETA {clock(stamp(23, 40))}); '
            f'now Execute autoninja 40 of about 50 min; {detail}'])
        self.assertEqual(self.lines(701, until='checkout'), [
            f'iOS 701: Checkout succeeded at {clock(stamp(22, 0))}; now Execute autoninja; run 60 min'])
        # The tagged runs came first, the canceled one was never read, and the same flavor came before the newer
        # run of another, which has no iOS job to time.
        self.assertEqual([read for read in self.ado.reads if read.startswith(('list', '70'))][:6],
                         ['701', '701/timeline', 'list Config-ios', 'list None', '703/timeline', '704/timeline'])
        self.assertNotIn('702/timeline', self.ado.reads)
        self.ado.reads.clear()
        self.assertEqual(self.lines(701, 703), expected)
        self.assertFalse([read for read in self.ado.reads if read.startswith('list')])
        self.assertTrue(self.lines(701, 701)[0].startswith(
            "iOS 701: run: can't time it; ref 701 didn't finish Execute autoninja; now Execute autoninja 40 min"))

    def test_durations_give_no_clock_time_and_a_step_past_its_usual_says_by_how_much_without_an_end(self):
        def lines(now, until=None):
            return progress.lines(self.cli, ROOT, 701, None, until, now=now, durations=True)
        self.assertEqual(lines(NOW), ['iOS 701: run ends in about 60 min; now Execute autoninja 40 of about 50 min; '
                                      'ninja 39,000/100,000 (39%) 1 min ago; run 60 of about 110 min (ref 703)'])
        self.assertEqual(lines(NOW, 'checkout'), ['iOS 701: Checkout succeeded 60 min ago; now Execute autoninja; '
                                                  'run 60 min'])
        # The reference compiled for 50 minutes; 55 minutes in, the end it predicts has already passed.
        self.assertEqual(lines(stamp(23, 15)), ['iOS 701: now Execute autoninja, 5 min past its usual 50; ninja '
                                                '39,000/100,000 (39%) 16 min ago; run 75 of about 110 min (ref 703)'])
        self.assertEqual(lines(stamp(23, 15), 'autoninja'), [
            'iOS 701: now Execute autoninja, 5 min past its usual 50; ninja 39,000/100,000 (39%) 16 min ago; '
            'run 75 of about 110 min (ref 703)'])

    def test_timings_are_the_median_of_the_recent_same_flavor_runs_so_the_answer_holds_steady(self):
        # Three runs compiled for 50, 30 and 40 minutes, took 110, 90 and 100 minutes in all, and each ended 50
        # minutes after its compile: the median compile is 40, and the run ends 90 minutes after its compile starts.
        for build, hour, compile_minutes, run_minutes in ((708, 10, 30, 90), (709, 12, 40, 100)):
            start = stamp(hour, 0)
            self.ado.builds[build] = dict(REFERENCE, id=build, startTime=iso(start),
                                          finishTime=iso(start + timedelta(minutes=run_minutes)))
            self.ado.timelines[build] = job('iOS', start, start + timedelta(minutes=80), start + timedelta(minutes=10),
                                            start + timedelta(minutes=10 + compile_minutes))
            self.ado.lists[None].append(self.ado.builds[build])
        detail = f'ninja 39,000/100,000 (39%) as of {clock(stamp(22, 59))}'
        expected = [f'iOS 701: run ends in about 50 min (ETA {clock(stamp(23, 50))}); now Execute autoninja 40 of '
                    f'about 40 min; {detail}; run 60 of about 100 min (median of 3 runs)']
        self.assertEqual(self.lines(701), expected)
        self.assertEqual(self.lines(701), expected)

    def test_a_step_run_twice_in_a_job_is_timed_against_the_same_occurrence(self):
        # The reference's Windows job compiled for 51 minutes, then 2; ADO lists the short one first.
        compile_steps = [('Execute autoninja', 83, stamp(9, 42), stamp(9, 44)),
                         ('Execute autoninja', 61, stamp(8, 50), stamp(9, 41))]
        self.ado.builds[706] = dict(REFERENCE, id=706, startTime=iso(stamp(8, 40)), finishTime=iso(stamp(9, 50)))
        self.ado.timelines[706] = [record('p', 'Phase', 'Windows x64'), record('j', 'Job', 'Windows x64', 'p')] + [
            record(f't{order}', 'Task', name, 'j', start, finish, order=order, result='succeeded')
            for name, order, start, finish in compile_steps]
        self.ado.builds[707] = dict(RUNNING, id=707, startTime=iso(stamp(22, 40)))
        self.ado.timelines[707] = [
            record('p', 'Phase', 'Windows x64'),
            record('j', 'Job', 'Windows x64', 'p', stamp(22, 40), state='inProgress'),
            record('t83', 'Task', 'Execute autoninja', 'j', order=83, state='pending'),
            record('t61', 'Task', 'Execute autoninja', 'j', stamp(22, 52), order=61, state='inProgress', log={'id': 7})]
        self.ado.logs[707] = {}
        self.assertEqual(self.lines(707, 706, until='autoninja'), [
            f'Windows x64 707: Execute autoninja running, ends in about 43 min (ETA {clock(stamp(23, 43))}); '
            'no ninja [n/m] line in its uploaded log yet; run 20 of about 70 min (ref 706)'])

    def test_a_step_is_named_by_whole_words_and_a_skipped_step_never_answers(self):
        steps = [record(name, 'Task', name, start=stamp(21, minute), result=result) for minute, (name, result) in
                 enumerate([('Signal whether tests were scheduled', 'succeeded'), ('Execute run_mb_gen', 'succeeded'),
                            ('Upload Autoninja summary', 'skipped'), ('Execute autoninja', None)])]
        self.assertEqual([(progress._named(steps, query) or {}).get('name')  # pylint: disable=protected-access
                          for query in ('gn', 'run_mb_gen', 'mb gen', 'AUTONINJA')],
                         [None, 'Execute run_mb_gen', 'Execute run_mb_gen', 'Execute autoninja'])

    def test_a_compile_without_a_ninja_line_or_a_reference_says_so_instead_of_guessing(self):
        self.ado.builds[705] = dict(RUNNING, id=705, startTime=iso(stamp(22, 50)), tags=[], templateParameters=None)
        self.ado.timelines[705] = job('Linux', stamp(22, 50), step_start=stamp(22, 50), log=3)
        self.ado.logs[705] = {3: [f'{iso(stamp(22, 51))} gn gen out/Release']}
        self.ado.lists[None] = []
        self.assertEqual(self.lines(705), [
            "Linux 705: run: can't time it; no recent same-flavor run finished Execute autoninja; pass 705:<ref>; "
            'now Execute autoninja 10 min; no ninja [n/m] line in its uploaded log yet; run 10 min'])

    def test_queued_and_finished_builds_get_one_line_and_a_failed_read_does_not_stop_the_rest(self):
        self.ado.builds[801] = dict(RUNNING, id=801, status='notStarted', queueTime=iso(stamp(22, 50)))
        self.assertEqual(self.lines(801), ['pr-build 801: queued 10 min'])
        output = StringIO()
        with redirect_stdout(output):
            status = dev_build.main(['progress', '703', '803', '--project', PROJECT], self.cli)
        self.assertEqual((status, output.getvalue()), (1, 'pr-build 703: succeeded, 110 min\n'))
        self.assertIn('Build 803 progress incomplete: HTTP 404', self.cli.emit_error.call_args.args[0])
        with patch('sys.stderr', new_callable=StringIO) as errors, self.assertRaises(SystemExit):
            dev_build.main(['progress', '701:x', '--project', PROJECT], self.cli)
        self.assertIn('is not BUILD_ID or BUILD_ID:REF_ID', errors.getvalue())

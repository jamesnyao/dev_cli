"""Tests for session_heartbeat: the heartbeat's scheduled task and its run."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, create_autospec, patch
from dev_cli.ai import teammate
from dev_cli.ai import _commands as commands
from dev_cli.ai import _session_runtime as session_runtime
from dev_cli.ai import off_hours
from dev_cli.ai import rollout
from dev_cli.ai import session_heartbeat
from dev_cli.ai import status_update
from tests.ai.test_off_hours import FRIDAY, MONDAY, local


class TestScheduledTask(unittest.TestCase):
    def setUp(self):
        self.calls, self.legacy, self.create, self.stuck = [], True, 0, False
        self.enterContext(patch.object(session_runtime, 'WINDOWS', True))
        self.enterContext(patch.object(session_runtime.subprocess, 'run', side_effect=self.schtasks))

    def schtasks(self, command, **_):
        self.calls.append(command)
        if '/XML' in command:
            self.xml = Path(command[command.index('/XML') + 1]).read_text(encoding='utf-16')
        legacy = any(name in command for name in session_runtime.LEGACY_TASKS)
        code = self.create if '/Create' in command else int(legacy and (not self.legacy or self.stuck and '/Delete' in command))
        return subprocess.CompletedProcess(command, code, 'SUCCESS', '')

    def task_action(self, *arguments):
        with redirect_stdout(io.StringIO()):
            return session_heartbeat.task_action(*arguments)

    def test_install_registers_a_windowless_task_every_ten_minutes_and_at_logon(self):
        with patch.dict(session_runtime.os.environ, {'DEV': 'D:\\work\\', 'DEVCONFIG': 'box'}):
            self.assertEqual(self.task_action('install', 'D:\\work', 'delta'), 0)
        self.assertEqual(self.calls[0][:3], ['schtasks', '/Create', '/TN'])
        for part in ('<LogonTrigger>', '<Interval>PT5M</Interval>', '<MultipleInstancesPolicy>IgnoreNew',
                     '<WakeToRun>true</WakeToRun>',
                     'team_watchdog.py&quot; --env &quot;DEV=D:\\work&quot; --env &quot;DEVCONFIG=box&quot; '
                     'ai session-heartbeat run --escalate delta', '<WorkingDirectory>D:\\work</WorkingDirectory>'):
            self.assertIn(part, self.xml)

    def test_install_removes_the_old_task_name_only_after_the_new_task_is_registered(self):
        def install():
            self.calls.clear()
            with patch.dict(session_runtime.os.environ, {'DEV': 'D:\\work', 'DEVCONFIG': 'box'}):
                self.task_action('install', 'D:\\work')
            return [(call[1], call[3]) for call in self.calls]
        new, (old, older) = session_runtime.TASK, session_runtime.LEGACY_TASKS
        self.assertEqual(install(), [('/Create', new), ('/Query', old), ('/Delete', old), ('/Query', older),
                                     ('/Delete', older)])
        self.legacy = False
        self.assertEqual(install(), [('/Create', new), ('/Query', old), ('/Query', older)])
        self.legacy, self.create = True, 1
        self.assertEqual(install(), [('/Create', new)])
        # A legacy task that won't delete would run beside the new one, so install fails and names it.
        self.create, self.stuck = 0, True
        with patch.dict(session_runtime.os.environ, {'DEV': 'D:\\work', 'DEVCONFIG': 'box'}), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(session_heartbeat.task_action('install', 'D:\\work'), 1)
        self.assertIn(f'still registered: "{old}"', out.getvalue())

    def test_install_refuses_without_the_dev_shell_context(self):
        with patch.dict(session_runtime.os.environ, {'DEV': 'D:\\work'}, clear=True), \
                self.assertRaisesRegex(ValueError, 'DEVCONFIG is not set'):
            self.task_action('install', 'D:\\work')
        self.assertEqual(self.calls, [])

    def test_status_and_uninstall_query_and_delete_the_task(self):
        self.task_action('status', 'D:\\work')
        self.task_action('uninstall', 'D:\\work')
        self.assertEqual([(call[1], call[3]) for call in self.calls],
                         [('/Query', session_runtime.TASK), ('/Delete', session_runtime.TASK),
                          *[(verb, name) for name in session_runtime.LEGACY_TASKS for verb in ('/Query', '/Delete')]])

    def test_status_is_healthy_only_when_enabled_and_a_check_finished_recently(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(session_runtime, 'state_dir', return_value=folder))
        now = datetime(2026, 12, 15, 19, 30, tzinfo=timezone.utc)
        listing = 'Scheduled Task State: {}\r\nLast Result: 1\r\n'
        installed = subprocess.CompletedProcess([], 0, listing.format('Enabled'), '')
        cases = [(subprocess.CompletedProcess([], 1, '', 'ERROR: The system cannot find the file specified.'), None,
                  1, 'not installed'),
                 (installed, None, 1, 'last completed check never'),  # every run crashed: no stamp
                 (installed, now - timedelta(minutes=40), 1, '40m ago'),
                 (installed, now - timedelta(minutes=7), 0, 'installed, Enabled; last completed check 7m ago'),
                 (subprocess.CompletedProcess([], 0, listing.format('Disabled'), ''), now, 1, 'installed, Disabled')]
        for result, finished, status, text in cases:
            (folder / 'last-check.txt').unlink(missing_ok=True)
            if finished:
                session_runtime.mark_checked(finished)
            with self.subTest(text=text), redirect_stdout(io.StringIO()) as out:
                self.assertEqual(session_heartbeat._status(result, now), status)  # pylint: disable=protected-access
                self.assertIn(text, out.getvalue())

    def test_status_shows_each_gap_over_15_minutes_between_runs_in_the_last_day(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(session_runtime, 'state_dir', return_value=folder))
        now = datetime(2026, 12, 29, 16, 0, tzinfo=timezone.utc)
        installed = subprocess.CompletedProcess([], 0, 'Scheduled Task State: Enabled\r\n', '')

        def gaps(at):
            with redirect_stdout(io.StringIO()) as out:
                session_heartbeat._status(installed, at)  # pylint: disable=protected-access
            return out.getvalue().splitlines()[1]
        moment = session_heartbeat._moment  # pylint: disable=protected-access
        self.assertEqual(gaps(now), 'gaps: no finished run recorded yet')
        start = now - timedelta(hours=26)
        session_runtime.mark_checked(now - timedelta(days=4))
        for step in range(312):  # every 5 minutes up to 5 minutes ago, but none for 40 minutes from 8 hours ago
            at = start + timedelta(minutes=5 * step)
            if not now - timedelta(hours=8) < at < now - timedelta(hours=7, minutes=20):
                session_runtime.mark_checked(at)
        self.assertEqual(session_runtime.finished_runs()[0], start)  # older than 3 days: dropped
        self.assertEqual(gaps(now), 'gaps over 15 minutes in the last 24 hours: '
                                    f'{moment(now - timedelta(hours=8))} to '
                                    f'{moment(now - timedelta(hours=7, minutes=20))} (40 min)')
        self.assertEqual(gaps(now + timedelta(hours=17)), 'gaps over 15 minutes in the last 24 hours: '
                                                         f'{moment(now - timedelta(minutes=5))} to now (still open) '
                                                         '(1025 min)')
        (folder / session_runtime.RUNS).unlink()
        for step in range(24):
            session_runtime.mark_checked(now - timedelta(hours=2) + timedelta(minutes=5 * step))
        self.assertEqual(gaps(now), f'no gap over 15 minutes since {moment(now - timedelta(hours=2))}')

    def test_a_scheduled_check_stamps_its_completion_even_with_drift(self):
        with patch.object(teammate, 'check', return_value=1), \
                patch.object(session_runtime, 'running', return_value=True), \
                patch.object(session_runtime, 'mark_checked') as mark, patch.dict(session_runtime.os.environ, {commands.SESSION_ENV: ''}):
            self.assertEqual(session_heartbeat.main({}, ['run'], '/work', [], [], str), 1)
            mark.assert_called_once()
        with patch.object(teammate, 'check', side_effect=RuntimeError('crash')), \
                patch.object(session_runtime, 'mark_checked') as mark, patch.dict(session_runtime.os.environ, {commands.SESSION_ENV: ''}), self.assertRaises(RuntimeError):
            session_heartbeat.main({}, ['run'], '/work', [], [], str)
        mark.assert_not_called()

    def test_a_run_between_full_runs_sends_only_the_status_update_a_due_proxy_retry_and_the_call_fold(self):
        heartbeat = create_autospec(session_heartbeat.Heartbeat, instance=True)
        heartbeat.full_due.return_value, heartbeat.guarded.return_value = False, True
        with patch.dict(session_runtime.os.environ, {commands.SESSION_ENV: ''}):
            self.assertEqual(session_heartbeat.main({}, ['run'], '/work', [], [], str, heartbeat=heartbeat), 0)
        self.assertEqual([call.args for call in heartbeat.guarded.call_args_list],
                         [(heartbeat.retry_proxy,), (heartbeat.send_status_update_if_due,), (heartbeat.fold_calls,)])
        heartbeat.guarded.side_effect = [False, True, True]  # a failed retry still lets the others run, and says so
        with patch.dict(session_runtime.os.environ, {commands.SESSION_ENV: ''}):
            self.assertEqual(session_heartbeat.main({}, ['run'], '/work', [], [], str, heartbeat=heartbeat), 1)
        self.assertEqual(heartbeat.guarded.call_count, 6)

    def test_only_windows_has_a_scheduled_task(self):
        with patch.object(session_runtime, 'WINDOWS', False), self.assertRaisesRegex(ValueError, 'cron'):
            self.task_action('install', '/work')

if __name__ == '__main__':
    unittest.main()


TAKEN = session_heartbeat._taken  # pylint: disable=protected-access  # the heartbeat tests patch it


ROWS = {'lead': {'id': 'L1'}, 'runner': {'id': 'V1'}, 'cloud': {'id': 'P1'}}


class TestHeartbeat(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(session_runtime, 'state_dir', return_value=self.folder))
        members = {'lead': {'name': 'Lead'}, 'runner': {'name': 'Runner', 'scheduled': True},
                   'cloud': {'name': 'proxy', 'session': 'P1', 'location': 'cloud'}}
        self.enterContext(patch.object(teammate, 'members', return_value=members))
        self.enterContext(patch.object(teammate, 'roster', return_value=list(members)))
        self.enterContext(patch.object(session_heartbeat.work, 'configured', return_value={'work.txt': 'work'}))
        self.enterContext(patch.object(session_heartbeat.app, 'github_command', return_value='github'))
        self.enterContext(patch.object(teammate, 'live_survey', return_value={'members': {
            member: {'row': row} for member, row in ROWS.items()}}))
        self.enterContext(patch.object(session_runtime, 'ledger_state', return_value='running'))
        self.enterContext(patch.object(session_runtime, 'power_lines', return_value=[]))
        self.user = self.enterContext(patch.object(session_heartbeat, 'user_activity', return_value=None))
        self.typed = self.enterContext(patch.object(session_heartbeat, 'typed_at_pc', return_value=None))
        self.tick = self.enterContext(patch.object(session_heartbeat.work_monitor, 'run', return_value=([], None)))
        self.states = self.enterContext(patch.object(session_heartbeat.work_monitor, 'states', return_value=[
            'idle with no job: delta', 'stalled: alfa idle 0m with a, b']))
        self.flight = self.enterContext(patch.object(off_hours, 'in_flight', return_value=([], [])))
        self.poll = self.enterContext(patch.object(off_hours, 'poll', return_value=None))
        self.taken = self.enterContext(patch.object(session_heartbeat, '_taken', return_value=False))
        self.calls = self.enterContext(patch.object(session_heartbeat.proxy_monitor, 'mismatches', return_value=[]))
        self.sent = []
        config = {'ai': {'teamTick': {'state': 's.md', 'presence': 'lead', 'via': ['cloud'], 'keepalive': True}}}
        self.heartbeat = session_heartbeat.Heartbeat(config, SimpleNamespace(expand_config_path=str), [],
                                              send=lambda github, session, text, opening=None: self.sent.append((session, text))
                                              or subprocess.CompletedProcess([], 0))

    def run_at(self, *parts):
        self.sent.clear()
        return self.heartbeat.run(local(*parts))

    def test_off_hours_wakes_the_lead_only_for_wake_lines_and_holds_the_rest_for_the_morning(self):
        self.tick.return_value = (['idle with no job: delta', 'hourly: downtime worst: a'], None)
        self.run_at(*FRIDAY, 16, 55)
        self.assertEqual(self.sent, [('L1', 'at 4:55 PM:\nidle with no job: delta\nhourly: downtime worst: a')])
        self.flight.return_value = ([{'entry': 'a'}], ['d (Delta) waits on rollout with no run or definition ID'])
        self.run_at(*FRIDAY, 17, 0)
        self.assertEqual(self.sent, [('L1', 'off hours:\n- d (Delta) waits on rollout with no run or definition ID')])
        self.assertIsNone(self.tick.call_args.kwargs['hourly'])
        self.poll.return_value = 'a (Alfa): run 101 failed (Prod): https://x'
        self.run_at(*FRIDAY, 17, 5)
        self.assertEqual(self.sent, [('L1', 'off hours:\n- a (Alfa): run 101 failed (Prod): https://x'),
                                     ('P1', 'for User, off hours:\n- a (Alfa): run 101 failed (Prod): https://x')])
        self.run_at(*FRIDAY, 17, 10)
        self.assertEqual(self.sent, [])
        self.run_at(*FRIDAY, 17, 16)
        self.assertEqual(self.sent, [('P1', "for User, off hours:\n- the lead hasn't taken this in 10 minutes: off "
                                            'hours:\n- a (Alfa): run 101 failed (Prod): https://x')])
        self.run_at(*FRIDAY, 18, 0)
        self.assertEqual(self.sent, [])
        self.tick.return_value = ([], None)
        self.run_at(*MONDAY, 8, 0)
        self.assertEqual(self.sent, [('L1', 'held off hours:\n- idle with no job: delta (5 times)\n- heartbeat gap: no '
                                            'run from 5:16 PM to 6:00 PM\n- heartbeat gap: no run from 6:00 PM to 8:00 AM')])
        self.assertEqual(self.heartbeat.saved()['on'], True)

    def test_a_held_line_repeated_but_for_its_durations_keeps_only_the_newest_counted(self):
        # The 12-21 morning message carried 53 "stalled:" lines that differed only in the idle minutes.
        for minute in range(0, 15, 5):
            self.tick.return_value = ([f'stalled: alfa idle {61 + minute}m with a, b', 'order: item 3: PR 12 has merge '
                                       'conflicts', f'order: item {minute}: PR 12 has merge conflicts'], None)
            self.run_at(*FRIDAY, 17, minute)
        self.tick.return_value = ([], None)
        self.run_at(*MONDAY, 8, 0)
        self.assertEqual(self.sent[0][1].splitlines(), [
            'held off hours:', '- stalled: alfa idle 71m with a, b (3 times)',
            '- order: item 3: PR 12 has merge conflicts (3 times)', '- order: item 0: PR 12 has merge conflicts',
            '- order: item 5: PR 12 has merge conflicts', '- order: item 10: PR 12 has merge conflicts',
            '- heartbeat gap: no run from 5:10 PM to 8:00 AM'])

    def test_a_held_state_line_no_longer_true_at_release_is_dropped(self):
        # The 12-22 morning message released idle and stalled lines, 15 times, for teammates already working.
        self.tick.return_value = (['idle with no job: delta', 'stalled: alfa idle 61m with a',
                                   'order: item 3: PR 12 has merge conflicts'], None)
        self.run_at(*FRIDAY, 17, 0)
        self.run_at(*FRIDAY, 17, 5)
        self.tick.return_value = ([], None)
        self.states.return_value = ['stalled: alfa idle 15h10m with a']  # delta is busy now; alfa is still idle
        self.run_at(*MONDAY, 8, 0)
        self.assertEqual(self.sent[0][1].splitlines(), [
            'held off hours:', '- stalled: alfa idle 61m with a (2 times)',
            '- order: item 3: PR 12 has merge conflicts (2 times)', '- heartbeat gap: no run from 5:05 PM to 8:00 AM'])
        self.assertIs(self.states.call_args.args[5], teammate.live_survey.return_value)

    def test_held_lines_all_go_out_when_the_recheck_cant_run(self):
        self.tick.return_value = (['idle with no job: delta'], None)
        self.run_at(*FRIDAY, 17, 0)
        self.tick.return_value = ([], None)
        self.states.side_effect = OSError('state file unreadable')
        self.run_at(*MONDAY, 8, 0)
        self.assertIn('- idle with no job: delta', self.sent[0][1].splitlines())

    def test_a_lead_who_took_the_wake_is_not_escalated_and_user_back_wakes_her(self):
        self.run_at(*FRIDAY, 17, 0)
        self.poll.return_value = 'a (Alfa): can\'t see run 101: 401'
        self.flight.return_value = ([{'entry': 'a'}], [])
        self.run_at(*FRIDAY, 17, 5)
        self.assertEqual([session for session, _ in self.sent], ['L1'])
        self.taken.return_value = True
        self.run_at(*FRIDAY, 17, 20)
        self.assertEqual(self.sent, [])
        self.user.return_value = local(*FRIDAY, 17, 30)
        self.run_at(*FRIDAY, 17, 32)
        self.assertEqual(self.sent, [('L1', 'User active at 5:30 PM: on hours again.')])

    def hourly(self):
        sent = []

        def send(now, text, path=None, send=None):
            Path(path).write_text(json.dumps({'sent': now.isoformat()}), encoding='utf-8')
            sent.append((now, text))
            self.transports.append(send)
            return True, 'sent'
        self.transports = []
        updater = Mock(check=Mock(return_value=''), send=Mock(side_effect=send),
                       rollout_state=Mock(return_value=([], {})), focus_news=Mock(return_value=([], None)))
        self.heartbeat.hourly = lambda: updater
        self.enterContext(patch.object(teammate, 'newest_sessions', return_value={
            member: row for member, row in ROWS.items()}))
        return updater, sent

    def test_while_user_is_active_new_update_lines_go_out_at_most_every_five_minutes(self):
        updater, sent = self.hourly()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(status_update.update(lambda: updater, '  PR 5 merged ', local(*FRIDAY, 18, 1)), 0)
        self.user.return_value = local(*FRIDAY, 18, 0)
        self.heartbeat.send_status_update_if_due(local(*FRIDAY, 18, 2))
        self.assertEqual(sent, [(local(*FRIDAY, 18, 2), "Here's where the team stands at 6:02 PM.\n\n"
                                                        '- 6:01 PM: PR 5 merged\n')])
        with redirect_stdout(io.StringIO()):
            status_update.update(lambda: updater, 'Batch deploy started', local(*FRIDAY, 18, 3))
        self.heartbeat.send_status_update_if_due(local(*FRIDAY, 18, 6))
        self.assertEqual(len(sent), 1)
        self.heartbeat.send_status_update_if_due(local(*FRIDAY, 18, 7))
        self.assertEqual(sent[-1][1], "Here's where the team stands at 6:07 PM.\n\n- 6:03 PM: Batch deploy started\n")
        self.user.return_value = local(*FRIDAY, 18, 10)
        self.heartbeat.send_status_update_if_due(local(*FRIDAY, 18, 11))
        self.assertEqual(len(sent), 2)
        self.heartbeat.send_status_update_if_due(local(*FRIDAY, 18, 12))
        self.assertEqual(sent[-1], (local(*FRIDAY, 18, 12),
                                    "Here's where the team stands at 6:12 PM. No changes since 6:07 PM.\n"))
        self.assertNotIn('No changes', sent[0][1] + sent[1][1])

    def test_an_update_shows_at_the_pc_only_while_users_newest_message_was_typed_there(self):
        _, sent = self.hourly()
        self.user.return_value = self.typed.return_value = local(*FRIDAY, 18, 0)
        self.heartbeat.send_status_update_if_due(local(*FRIDAY, 18, 2))
        self.typed.return_value = local(*FRIDAY, 17, 58)
        self.heartbeat.send_status_update_if_due(local(*FRIDAY, 18, 7))
        self.assertEqual(len(sent), 2)
        self.assertEqual(self.transports, [status_update.at_pc_first,  # pylint: disable=protected-access
                                           session_heartbeat.app.send_message])

    def test_only_an_update_through_the_relay_counts_its_rollout_lines_as_received(self):
        updater, sent = self.hourly()
        updater.rollout_state.return_value = (["E's Prod rollout, [run 9](u): verdict, 5 min ago: healthy"],
                                              {'9': ['verdict', 'healthy']})
        received = self.enterContext(patch.object(rollout, 'received'))
        self.user.return_value = self.typed.return_value = local(*FRIDAY, 18, 0)  # at the PC: a toast
        with redirect_stdout(io.StringIO()) as out:
            self.heartbeat.send_status_update_if_due(local(*FRIDAY, 18, 2))
        self.assertEqual(out.getvalue(), '')  # a toast that showed is no failure
        received.assert_not_called()  # so the next update, and the hourly, still carry the verdict
        self.typed.return_value = local(*FRIDAY, 17, 58)  # typed elsewhere: through the relay's chat
        self.heartbeat.send_status_update_if_due(local(*FRIDAY, 18, 7))
        received.assert_called_once_with({'9': ['verdict', 'healthy']})
        self.assertEqual([text.count('verdict') for _, text in sent], [1, 1])

    def test_while_focused_an_update_carries_the_focus_lines_the_chat_has_not_had(self):
        updater, sent = self.hourly()
        updater.focus_news.return_value = (['Oldest Pump branch 26-12-29-C: not landed.'], ['k1', 'k2'])
        received = self.enterContext(patch.object(status_update, 'focus_received'))
        self.user.return_value = local(*FRIDAY, 18, 0)
        self.heartbeat.send_status_update_if_due(local(*FRIDAY, 18, 2))
        self.assertEqual(sent[-1][1], "Here's where the team stands at 6:02 PM.\n\n"
                                      'Oldest Pump branch 26-12-29-C: not landed.\n')
        received.assert_called_once_with(['k1', 'k2'])
        updater.focus_news.return_value = ([], ['k1', 'k2'])  # nothing new: the quiet line
        self.heartbeat.send_status_update_if_due(local(*FRIDAY, 18, 7))
        self.assertEqual(sent[-1][1], "Here's where the team stands at 6:07 PM. No changes since 6:02 PM.\n")

    def test_an_update_the_pc_cant_show_goes_to_the_relay(self):
        relay = self.enterContext(patch.object(session_heartbeat.app, 'send_message',
                                               return_value=subprocess.CompletedProcess([], 0)))
        outcomes = (subprocess.CompletedProcess([], 0), subprocess.CompletedProcess([], 3),
                    subprocess.TimeoutExpired('powershell.exe', 60), OSError('disk full'))
        for outcome in outcomes:
            with self.subTest(outcome=outcome), patch.object(status_update, 'show_at_pc', side_effect=[outcome]):
                relay.reset_mock()
                self.assertEqual(status_update.at_pc_first('github', 'P1', 'update').returncode, 0)  # pylint: disable=protected-access
                self.assertEqual(relay.call_count, 0 if outcome is outcomes[0] else 1)

    def test_a_quiet_first_cycle_says_no_changes_since_ten_minutes_ago(self):
        _, sent = self.hourly()
        self.user.return_value = local(*FRIDAY, 18, 0)
        self.heartbeat.send_status_update_if_due(local(*FRIDAY, 18, 2))
        self.assertEqual(sent, [(local(*FRIDAY, 18, 2),
                                 "Here's where the team stands at 6:02 PM. No changes since 5:52 PM.\n")])

    def test_a_prod_rollout_in_progress_opens_every_update_and_a_quiet_one_too(self):
        updater, sent = self.hourly()
        updater.rollout_state.return_value = (["E's Prod rollout, [run 9](u): stage Deploy Prod"], {'9': ['a']})
        self.user.return_value = local(*FRIDAY, 18, 0)
        self.heartbeat.send_status_update_if_due(local(*FRIDAY, 18, 2))
        self.assertEqual(sent[-1][1], "Here's where the team stands at 6:02 PM.\n\n"
                                      "E's Prod rollout, [run 9](u): stage Deploy Prod\n\nNo other changes since 5:52 PM.\n")
        with redirect_stdout(io.StringIO()):
            status_update.update(lambda: updater, 'PR 5 merged', local(*FRIDAY, 18, 3))
        self.heartbeat.send_status_update_if_due(local(*FRIDAY, 18, 7))
        self.assertEqual(sent[-1][1], "Here's where the team stands at 6:07 PM.\n\n"
                                      "E's Prod rollout, [run 9](u): stage Deploy Prod\n\n- 6:03 PM: PR 5 merged\n")

    def test_while_the_user_is_away_an_update_goes_through_the_relay_only_when_a_rollout_says_something_new(self):
        updater, sent = self.hourly()
        line = "E's Prod rollout, [run 9](u): stage Deploy Prod"
        updater.rollout_state.return_value = ([line], {'9': ['a']})
        self.user.return_value = self.typed.return_value = local(*FRIDAY, 16, 0)  # typed at the PC, then left
        self.heartbeat.send_status_update_if_due(local(*FRIDAY, 18, 0))
        self.assertEqual(updater.rollout_state.call_count, 0)  # no rollout recorded: nothing read, nothing sent
        session_runtime.save_state(rollout.FILE, {'9': {'member': 'echo'}})
        self.heartbeat.send_status_update_if_due(local(*FRIDAY, 18, 1))
        self.assertEqual(sent, [(local(*FRIDAY, 18, 1), f"Here's where the team stands at 6:01 PM.\n\n{line}\n\n"
                                                        'No other changes since 5:51 PM.\n')])
        self.assertEqual(self.transports, [session_heartbeat.app.send_message])
        for minute in (3, 6, 9):  # within 5 minutes of the send or the last read, or the same key
            self.heartbeat.send_status_update_if_due(local(*FRIDAY, 18, minute))
        self.assertEqual((len(sent), updater.rollout_state.call_count), (1, 2))
        updater.rollout_state.return_value = ([line + '; watch: check 1 of 4'], {'9': ['b']})
        self.heartbeat.send_status_update_if_due(local(*FRIDAY, 18, 16))
        self.assertEqual(len(sent), 2)
        self.assertIn('watch: check 1 of 4', sent[-1][1])
        for minute in (21, 26, 31, 36):  # the same change is sent once
            self.heartbeat.send_status_update_if_due(local(*FRIDAY, 18, minute))
        self.assertEqual(len(sent), 2)
        self.assertNotIn('No changes', ''.join(text for _, text in sent))  # a watch open never reads as quiet

    def test_only_the_leads_session_records_an_update(self):
        updater = Mock(check=Mock(return_value=''))
        with patch.dict(session_heartbeat.os.environ, {session_heartbeat.work_monitor.RUNNER_ENV: 'C1'}):
            with self.assertRaises(ValueError):
                status_update.update(lambda: updater, 'PR 5 merged', local(*FRIDAY, 18, 1), lead=lambda: 'L1')
        with patch.dict(session_heartbeat.os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                status_update.update(lambda: updater, 'PR 5 merged', local(*FRIDAY, 18, 1), lead=lambda: None)
        with patch.dict(session_heartbeat.os.environ, {session_heartbeat.work_monitor.RUNNER_ENV: 'L1'}), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(status_update.update(lambda: updater, 'PR 5 merged', local(*FRIDAY, 18, 1),
                                               lead=lambda: 'L1'), 0)
        self.assertEqual([text for _, text in status_update.updates()], ['PR 5 merged'])

    def test_status_update_list_shows_todays_lines_sent_or_queued_and_the_draft(self):
        status_update.updates_path().write_text(''.join(
            json.dumps({'at': local(*day, 18, minute).isoformat(), 'text': text}) + '\n'
            for day, minute, text in ((MONDAY, 1, 'not today'), (FRIDAY, 1, 'PR 5 merged'), (FRIDAY, 6, 'Deploy started'))),
            encoding='utf-8')
        (self.folder / 'update-sent.json').write_text(json.dumps({'sent': local(*FRIDAY, 18, 5).isoformat()}),
                                                      encoding='utf-8')
        hourly = Mock(draft=Mock(return_value='6:10 PM draft\n'))
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(status_update.status_update(['list'], lambda: hourly, now=local(*FRIDAY, 18, 10)), 0)
        self.assertEqual(out.getvalue(), '6:01 PM  sent  PR 5 merged\n6:06 PM  queued  Deploy started\n\n'
                                         '45-minute draft:\n6:10 PM draft\n')

    def test_updates_alone_never_keep_user_active(self):
        updater, sent = self.hourly()
        with redirect_stdout(io.StringIO()):
            status_update.update(lambda: updater, 'PR 5 merged', local(*FRIDAY, 18, 1))
        self.user.return_value = None
        self.heartbeat.send_status_update_if_due(local(*FRIDAY, 18, 2))
        self.user.return_value = local(*FRIDAY, 17, 50)
        self.heartbeat.send_status_update_if_due(local(*FRIDAY, 18, 2))
        self.assertEqual(sent, [])

    def test_an_update_line_the_lint_flags_is_not_recorded(self):
        updater = Mock(check=Mock(return_value='line 1: jargon'))
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(status_update.update(lambda: updater, 'PR 5 LGTM', local(*FRIDAY, 18, 1)), 1)
        self.assertIn('not recorded', out.getvalue())
        self.assertEqual(status_update.updates(), [])
        for text in ('  ', '-x', '--send now'):
            with self.assertRaises(ValueError):
                status_update.update(lambda: updater, text)
        for text in ('-h', '--help'):
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(status_update.update(lambda: updater, text), 0)
            self.assertIn('usage: ai status-update add', out.getvalue())
        self.assertEqual(status_update.updates(), [])

    def test_the_full_check_runs_once_four_and_a_half_minutes_have_passed(self):
        session_runtime.mark_checked(local(*FRIDAY, 18, 10))
        self.assertFalse(self.heartbeat.full_due(local(*FRIDAY, 18, 14)))
        self.assertTrue(self.heartbeat.full_due(local(*FRIDAY, 18, 14, 30)))

    def test_off_hours_scope_keeps_only_p0_p1_and_in_flight_work_and_leaves_the_rest_asleep(self):
        jobs = {'lead': ['p1'], 'runner': ['p3'], 'cloud': ['ship']}
        self.assertEqual(self.heartbeat.scoped(jobs), (jobs, ()))
        self.heartbeat._save({'on': False})  # pylint: disable=protected-access
        wips = [('p1', {'Priority': 'P1'}, ''), ('p3', {'Priority': 'P3'}, ''), ('ship', {'Priority': 'P3'}, '')]
        self.flight.return_value = ([{'entry': 'ship'}], [])
        with patch.object(session_heartbeat.stats_downtime, 'active_wips', return_value=wips):
            self.assertEqual(self.heartbeat.scoped(jobs),
                             ({'lead': ['p1'], 'runner': [], 'cloud': ['ship']}, {'runner'}))
        self.heartbeat.scope = 'queue'
        self.assertEqual(self.heartbeat.scoped(jobs), (jobs, ()))

    def test_a_wake_that_fails_reaches_proxy_and_is_tried_again(self):
        self.run_at(*FRIDAY, 17, 0)
        self.flight.return_value = ([{'entry': 'a'}], [])
        self.poll.return_value = "a (Alfa): can't see run 101: 401 at 17:05"
        self.heartbeat.send = lambda github, session, text, opening=None: (self.sent.append((session, text))
                                                             or subprocess.CompletedProcess([], 1 if session == 'L1'
                                                                                            else 0))
        self.run_at(*FRIDAY, 17, 5)
        self.assertEqual([session for session, _ in self.sent], ['L1', 'P1'])
        self.assertIn("couldn't reach the lead: a (Alfa): can't see run 101", self.sent[1][1])
        self.heartbeat.send = lambda github, session, text, opening=None: (self.sent.append((session, text))
                                                             or subprocess.CompletedProcess([], 0))
        self.poll.return_value = "a (Alfa): can't see run 101: 401 at 17:10"
        self.run_at(*FRIDAY, 17, 10)
        self.assertEqual([session for session, _ in self.sent], ['L1'])
        self.poll.return_value = "a (Alfa): can't see run 101: 503 at 17:15"
        self.run_at(*FRIDAY, 17, 15)
        self.assertEqual(self.sent, [])

    def test_a_repair_failing_with_new_error_text_each_run_wakes_the_lead_and_tells_user_once(self):
        self.run_at(*FRIDAY, 17, 0)
        reached = {'L1': False}
        self.heartbeat.send = lambda github, session, text, opening=None: (self.sent.append((session, text))
                                                             or subprocess.CompletedProcess([], 0 if reached.get(
                                                                 session, True) else 1))
        sessions = []
        for minute, member, error in ((5, 'lead', 'host_failed'), (10, 'lead', 'timed out'),
                                      (15, 'cloud', 'host_failed'), (20, 'cloud', 'timed out')):
            reached['L1'] = member != 'lead'
            failed = [['t', member, 'resume', 's1', f'failed: {error}']]
            with patch.object(session_heartbeat, '_failed_repairs', return_value=failed):
                self.run_at(*FRIDAY, 17, minute)
            sessions.append([session for session, _ in self.sent])
        # The lead can't be resumed: each run tries her again, and the user hears it once; then the relay can't be
        # resumed: the lead is woken once.
        self.assertEqual(sessions, [['L1', 'P1'], ['L1'], ['L1'], []])

    def test_the_routing_mirrors_the_conducting_pair_and_the_relay_gets_its_line_once_opted_in(self):
        # 12-30 14:23, rule 1: the conducting pair's messages also show to the user; 14:24: "ideally as much of the
        # chat orchestration is code governed".
        # 15:27: the first line read "🟥 L with ☁️ P", the cloud member's name, proxy, taking the pair's marker.
        self.heartbeat.roster = {'lead': {'name': 'Lead', 'color': '🟥'}, 'pat': {'color': '🟧'},
                                 'nell': {'color': '⬛', 'location': 'surface', 'session': 'N1'},
                                 'cloud': {'name': 'proxy', 'color': '☁️', 'location': 'cloud', 'session': 'P1'}}
        self.heartbeat.focus_member, now = 'pat', local(*MONDAY, 9, 0)
        self.enterContext(patch.object(session_heartbeat.proxy_monitor, 'fold_calls'))
        routing_on = self.enterContext(patch.object(session_heartbeat.proxy_monitor, 'routing_on', return_value=False))
        self.enterContext(patch.object(session_heartbeat.proxy_monitor, 'roster_path',
                                       return_value=self.folder / 'calls.roster.json'))
        self.assertEqual(self.heartbeat.routing(now), {'remote': ['N'], 'mirror': []})
        session_runtime.save_state(status_update.FOCUS, {'on': True})  # her shift: the lead turned focus on
        self.assertEqual(self.heartbeat.routing(now)['mirror'], ['L', 'P'])
        line = 'routing: removed: none; remote chats: ⬛ N N1; conducting: 🟥 L with 🟧 P'
        self.assertEqual(self.heartbeat.routing_line(now), line)
        self.heartbeat.fold_calls(now)
        self.assertEqual(self.sent, [])  # until the relay's profile knows the line
        routing_on.return_value = True
        self.heartbeat.fold_calls(now)
        self.heartbeat.fold_calls(now)
        self.assertEqual(self.sent, [('P1', line)])

    def test_the_call_check_leaves_remote_members_posts_unchecked(self):
        # 12-29 13:32: the heartbeat's own call check still flagged Max's posts, since only `ai proxy-monitor run`
        # passed the roster's members whose sends log elsewhere.
        self.heartbeat.roster = {'mara': {'location': 'macbook'}, 'lead': {}}
        with redirect_stdout(io.StringIO()):
            self.run_at(*MONDAY, 9, 20)
        self.assertEqual(self.calls.call_args.kwargs['unlogged'], {'M'})

    def test_a_failed_call_check_resumes_a_dropped_proxy_chat_in_the_same_run_once(self):
        error = "github session log P1 failed: remote host `h1` recovery failed: client shut down"
        self.calls.side_effect = ValueError(error)
        resume = self.enterContext(patch.object(session_runtime.app, 'resume',
                                                return_value=subprocess.CompletedProcess([], 0, 'Resumed P1.', '')))
        status = self.enterContext(patch.object(session_heartbeat.app, 'session_status'))
        dropped = {'activity': {'status': 'offline', 'connection': 'host_failed'}}
        for minute, read, added in (
                (20, dropped, ["call check: cloud's chat was offline (host_failed); resume ok"]),
                # up, though interrupted: left to the run's repair, never woken or escalated from here
                (25, {'activity': {'status': 'idle', 'connection': 'available'}, 'was_interrupted': True}, []),
                (30, dropped, []),  # resumed 10 minutes ago: the repair's GAP holds, as in the run's repair
                (35, ValueError('github session status P1 failed: timed out'),
                 ["call check: can't read cloud's chat: github session status P1 failed: timed out"])):
            with self.subTest(minute=minute):
                status.side_effect = [read]
                with redirect_stdout(io.StringIO()):
                    self.run_at(*MONDAY, 9, minute)
                told = [f'call check failed: {error}'] if minute == 20 else []  # a failing stretch is told once
                self.assertEqual(self.sent, [('L1', '\n'.join([f'at 9:{minute} AM:', *told, *added]))]
                                 if told or added else [])
        resume.assert_called_once_with('github', 'P1')
        self.assertEqual([fields[1:] for _, fields in session_runtime.repairs()], [['cloud', 'resume', 'P1', 'ok']])

    def test_a_call_check_failing_for_a_stretch_is_told_once_reminded_each_hour_and_its_end_once(self):
        # 12-29 11:54Z: proxy's host was slow to answer, so the read of her chat timed out (7 times that week).
        self.calls.side_effect = subprocess.TimeoutExpired(['github', 'session', 'log'], 60)
        self.enterContext(patch.object(session_heartbeat.app, 'session_status',
                                       return_value={'activity': {'status': 'idle', 'connection': 'available'}}))
        reason = "reading cloud's chat timed out after 60 seconds"
        told = []

        def run(hour, minute):
            with redirect_stdout(io.StringIO()):
                self.run_at(*MONDAY, hour, minute)
            told.extend(text for _, text in self.sent)
        for hour, minute in ((9, 0), (9, 5), (9, 55), (10, 0), (10, 5), (10, 30), (10, 55), (11, 0), (11, 5)):
            run(hour, minute)
        self.calls.side_effect = None
        run(11, 10)
        self.calls.side_effect = subprocess.TimeoutExpired(['github', 'session', 'log'], 60)
        run(11, 15)
        self.assertEqual(told, [f'at 9:00 AM:\ncall check failed: {reason}',
                                f'at 10:00 AM:\ncall check still failing after 60 min: {reason}',
                                f'at 11:00 AM:\ncall check still failing after 120 min: {reason}',
                                'at 11:10 AM:\ncall check working again after 130 min',
                                f'at 11:15 AM:\ncall check failed: {reason}'])

    def test_a_call_check_line_counts_as_told_only_once_it_reaches_the_lead_or_is_held_for_her(self):
        # S-HB-1: a line made while the send to the lead fails is made again next run; one made off hours is held
        # for the morning, so it isn't made twice.
        self.calls.side_effect = subprocess.TimeoutExpired(['github', 'session', 'log'], 60)
        self.enterContext(patch.object(session_heartbeat.app, 'session_status',
                                       return_value={'activity': {'status': 'idle', 'connection': 'available'}}))
        failed = "call check failed: reading cloud's chat timed out after 60 seconds"
        works = self.heartbeat.send
        self.heartbeat.send = lambda github, session, text, opening=None: (self.sent.append((session, text))
                                                                          or subprocess.CompletedProcess([], 1))
        with redirect_stdout(io.StringIO()):
            self.run_at(*MONDAY, 9, 0)
        self.heartbeat.send = works
        with redirect_stdout(io.StringIO()):
            self.run_at(*MONDAY, 9, 5)
        self.assertEqual(self.sent, [('L1', f'at 9:05 AM:\n{failed}')])
        (self.folder / session_heartbeat.CALLS_FAILING).unlink()
        with redirect_stdout(io.StringIO()):
            self.run_at(*FRIDAY, 17, 0)
            self.run_at(*FRIDAY, 17, 5)
            self.run_at(*MONDAY, 8, 0)
        self.assertEqual(sum(text.count(failed) for _, text in self.sent), 1)  # held once, released in the morning
        self.assertTrue(any(text.startswith('held off hours:') and failed in text for _, text in self.sent))

    def test_off_hours_a_failing_call_checks_newest_reminder_replaces_the_one_held(self):
        self.calls.side_effect = subprocess.TimeoutExpired(['github', 'session', 'log'], 60)
        self.enterContext(patch.object(session_heartbeat.app, 'session_status',
                                       return_value={'activity': {'status': 'idle', 'connection': 'available'}}))
        with redirect_stdout(io.StringIO()):
            for hour in (17, 18, 19, 20):
                self.run_at(*FRIDAY, hour, 0)
            self.run_at(*MONDAY, 8, 0)
        [held] = [text for _, text in self.sent if text.startswith('held off hours:')]
        self.assertEqual([line for line in held.splitlines() if 'call check still failing' in line],
                         ["- call check still failing after 180 min: reading cloud's chat timed out after 60 seconds"])

    def test_a_failed_same_run_resume_gets_one_retry_in_a_minute_pass_two_minutes_later_unless_she_is_back(self):
        # 12-23 11:20 and 12-24 12:51: the host's recovery failed the same-run resume, and one 113 and about 140 seconds
        # later took. The retry waits in a minute pass, not in the full run, which the task stops at 5 minutes (S-PR-2),
        # and reads her status again first (S-PR-1).
        error = 'github session log P1 failed: remote host `h1` recovery failed: client shut down'
        self.calls.side_effect = ValueError(error)
        self.enterContext(patch.object(teammate, 'newest_sessions', return_value=ROWS))
        status = self.enterContext(patch.object(session_heartbeat.app, 'session_status'))
        failed, ok = (subprocess.CompletedProcess([], 1, '', 'Could not resume the session: client shut down'),
                      subprocess.CompletedProcess([], 0))
        resume = self.enterContext(patch.object(session_runtime.app, 'resume'))
        dropped, back = ({'activity': {'status': 'offline', 'connection': 'host_failed'}},
                         {'activity': {'status': 'unknown', 'connection': 'available'}})
        was, down = "call check: cloud's chat was ", 'failed: Could not resume the session: client shut down'
        for hour, retried, result, line in (
                (9, dropped, ok, 'offline (host_failed); resume ok on the retry'),
                (10, back, None, 'unknown (available) on the retry; no resume needed'),
                (11, dropped, failed, f'offline (host_failed); resume {down} on the retry')):
            with self.subTest(hour=hour):
                (self.folder / session_heartbeat.CALLS_FAILING).unlink(missing_ok=True)  # each hour a fresh drop
                status.side_effect, resume.side_effect = [dropped], [failed]
                with redirect_stdout(io.StringIO()):
                    self.run_at(*MONDAY, hour, 0)
                self.assertEqual(self.sent, [('L1', '\n'.join([f'at {hour}:00 AM:', f'call check failed: {error}',
                                                               f'{was}offline (host_failed); resume {down}',
                                                               f'call check: one retry at {hour}:02 AM']))])
                self.sent.clear()
                status.side_effect, resume.side_effect = [retried], [result]
                for minute in (1, 2, 3):  # not yet due, its one retry, then nothing left
                    with redirect_stdout(io.StringIO()):
                        self.heartbeat.retry_proxy(local(*MONDAY, hour, minute))
                self.assertEqual(self.sent, [('L1', f'at {hour}:02 AM:\n{was}{line}')])
        self.assertEqual(resume.call_count, 5)  # three failed same-run resumes and two retries; she was back at 10
        self.assertEqual([fields[4] for _, fields in session_runtime.repairs()], [down, 'ok', down, down, down])

    def test_held_lines_stay_until_the_morning_send_reaches_the_runner(self):
        self.tick.return_value = (['idle with no job: delta'], None)
        self.run_at(*FRIDAY, 17, 0)
        self.tick.return_value = ([], None)
        self.heartbeat.send = lambda github, session, text, opening=None: (self.sent.append((session, text))
                                                             or subprocess.CompletedProcess([], 1))
        self.run_at(*MONDAY, 8, 0)
        self.heartbeat.send = lambda github, session, text, opening=None: (self.sent.append((session, text))
                                                             or subprocess.CompletedProcess([], 0))
        self.run_at(*MONDAY, 8, 5)
        self.assertEqual(len(self.sent), 1)
        self.assertIn('idle with no job: delta', self.sent[0][1])
        self.run_at(*MONDAY, 8, 10)
        self.assertEqual(self.sent, [])

    def test_a_failing_run_tells_the_lead_once_and_proxy_off_hours(self):
        self.enterContext(patch.object(teammate, 'newest_sessions', return_value=ROWS))
        self.heartbeat._save({'on': False})  # pylint: disable=protected-access
        failing = [True]

        def broken():
            if failing[0]:
                raise ValueError("time data '2026-12-18 24:00'")
        with redirect_stdout(io.StringIO()):
            self.assertFalse(self.heartbeat.guarded(broken, local(*FRIDAY, 20, 0)))
            self.assertFalse(self.heartbeat.guarded(broken, local(*FRIDAY, 20, 5)))
            # a passing status step every minute never clears the failing run's record (S-KA-7)
            self.assertTrue(self.heartbeat.guarded(lambda: None, local(*FRIDAY, 20, 6)))
            self.assertFalse(self.heartbeat.guarded(broken, local(*FRIDAY, 20, 10)))
        self.assertEqual([session for session, _ in self.sent], ['L1', 'P1'])
        failing[0] = False
        self.assertTrue(self.heartbeat.guarded(broken, local(*FRIDAY, 20, 15)))
        self.assertFalse((self.folder / 'failed-broken.txt').exists())

    def test_the_status_update_step_keeps_its_failure_record_across_its_rename(self):
        # A record left by the step under its old name, `status`, still marks the stretch as reported.
        self.enterContext(patch.object(teammate, 'newest_sessions', return_value=ROWS))
        (self.folder / 'failed-status.txt').write_text(local(*FRIDAY, 20, 0).isoformat(), encoding='utf-8')
        with patch.object(self.heartbeat, 'send_status_update_if_due', side_effect=ValueError('down')) as step:
            step.__name__ = 'send_status_update_if_due'
            with redirect_stdout(io.StringIO()):
                self.assertFalse(self.heartbeat.guarded(self.heartbeat.send_status_update_if_due,
                                                        local(*FRIDAY, 20, 1)))
        self.assertEqual(self.sent, [])
        self.assertEqual(sorted(path.name for path in self.folder.glob('failed-*.txt')), ['failed-status.txt'])

    def test_a_wake_counts_as_taken_only_once_a_turn_ends_after_it(self):
        path = self.folder / 'events.jsonl'
        at = local(*FRIDAY, 17, 0)
        events = [{'type': 'assistant.turn_end', 'timestamp': (at - timedelta(minutes=1)).isoformat()},
                  {'type': 'user.message', 'timestamp': (at + timedelta(seconds=5)).isoformat(),
                   'data': {'content': 'Watchdog: off hours:'}}]
        path.write_text(''.join(json.dumps(event) + '\n' for event in events), encoding='utf-8')
        self.assertFalse(TAKEN(path, at))
        with path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'type': 'assistant.turn_end', 'timestamp': (at + timedelta(minutes=1))
                                     .isoformat()}) + '\n')
        self.assertTrue(TAKEN(path, at))

    def test_a_dry_run_prints_what_the_start_of_off_hours_would_send_and_changes_nothing(self):
        self.tick.return_value = (['stalled: delta idle 61m with a'], None)
        self.flight.return_value = ([{'entry': 'a'}], ['d (Delta) waits on rollout with no run or definition ID'])
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(self.heartbeat.run(local(*FRIDAY, 12, 0), dry=True), 0)
        self.assertEqual(self.sent, [])
        self.assertFalse((self.folder / 'hours.json').exists())
        self.assertFalse(self.tick.call_args.kwargs['new'])
        self.assertEqual(out.getvalue(), 'would send lead: work-monitor: off hours:\n- d (Delta) waits on rollout with no run or '
                                         'definition ID\nwould hold for the morning: 1 line(s)\n  stalled: delta idle '
                                         '61m with a\n')

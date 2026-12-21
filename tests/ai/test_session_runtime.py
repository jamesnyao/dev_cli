"""Tests for the team watchdog: repairs, their log, and the scheduled task, with no app or Task Scheduler touched."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from unittest.mock import patch

from dev_cli.ai import teammate as team
from dev_cli.ai import _commands as team_commands
from dev_cli.ai import _session_runtime as team_watchdog

NOW = datetime(2026, 12, 14, 22, 0, tzinfo=timezone.utc)
OK = subprocess.CompletedProcess([], 0, '', '')


def row(session, activity, interrupted=False, reason='host_restart'):
    return {'id': session, 'interruption_reason': reason if interrupted else None,
            'status': {'activity': {'status': activity}, 'was_interrupted': interrupted}}


class TestRepair(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(team_watchdog, 'state_dir', return_value=self.folder))
        self.resume = self.enterContext(patch.object(team_watchdog.app_bridge, 'resume', return_value=OK))
        self.send = self.enterContext(patch.object(team_watchdog.app_bridge, 'send_message', return_value=OK))

    def repair(self, primaries, minutes=0, held=()):
        with redirect_stdout(io.StringIO()):
            return team_watchdog.repair('github', primaries, 'delta', NOW + timedelta(minutes=minutes), held)

    def test_an_offline_session_is_resumed_at_most_once_per_half_hour_and_unknown_is_left_alone(self):
        primaries = {'gamma': row('z1', 'offline'), 'theta': row('r1', 'unknown'), 'alfa': row('a1', 'busy')}
        for minutes in (0, 10, 31):
            self.assertEqual(self.repair(primaries, minutes), 1)
        self.assertEqual([call.args[1] for call in self.resume.call_args_list], ['z1', 'z1'])
        self.send.assert_not_called()

    def test_an_interrupted_idle_member_is_woken_twice_then_escalated_once(self):
        primaries = {'gamma': row('z1', 'idle', True), 'delta': row('l1', 'busy')}
        for minutes in (0, 10, 31, 62, 93, 124):
            self.repair(primaries, minutes)
        sent = [call.args[1:] for call in self.send.call_args_list]
        self.assertEqual([session for session, _ in sent], ['z1', 'z1', 'l1'])
        self.assertEqual(sent[0][1], f'{team_watchdog.HEARTBEAT} {team_watchdog.WAKE}')
        self.assertIn('gamma is still interrupted and idle after 2 wakes (session z1)', sent[2][1])
        # Recovery clears her state, and so does a new session for her: either starts the wakes over.
        self.repair({**primaries, 'gamma': row('z1', 'busy')}, 130)
        self.repair(primaries, 131)
        self.repair({**primaries, 'gamma': row('z2', 'idle', True)}, 132)
        self.assertEqual([call.args[1] for call in self.send.call_args_list[3:]], ['z1', 'z2'])

    def test_a_wake_names_her_active_work(self):
        with redirect_stdout(io.StringIO()):
            team_watchdog.repair('github', {'gamma': row('z1', 'idle', True), 'theta': row('r1', 'idle', True)},
                                 'delta', NOW, (), {'gamma': ['mac-cap', 'friction-1217'], 'theta': []})
        self.assertEqual([call.args[2] for call in self.send.call_args_list],
                         [f'{team_watchdog.HEARTBEAT} {team_watchdog.WAKE} Your active work: mac-cap, friction-1217.',
                          f'{team_watchdog.HEARTBEAT} {team_watchdog.WAKE}'])

    def test_the_tick_runner_is_nudged_once_per_15_minutes_while_her_tick_is_stale(self):
        tick = self.folder / 'tick.json'
        tick.write_text('{}', encoding='utf-8')
        ran = (NOW - timedelta(minutes=16)).timestamp()
        os.utime(tick, (ran, ran))
        primaries = {'vic': row('v1', 'idle'), 'alfa': row('a1', 'busy')}
        with redirect_stdout(io.StringIO()):
            stale = [team_watchdog.repair('github', primaries, 'delta', NOW + timedelta(minutes=minutes), runner='vic')
                     for minutes in (0, 5, 15)]
            os.utime(tick, ((NOW + timedelta(minutes=16)).timestamp(),) * 2)
            stale.append(team_watchdog.repair('github', primaries, 'delta', NOW + timedelta(minutes=20), runner='vic'))
        self.assertEqual(stale, [1, 1, 1, 0])
        self.assertEqual([call.args[1] for call in self.send.call_args_list], ['v1', 'v1'])
        self.assertIn(f'last ran at {datetime.fromtimestamp(ran).strftime("%H:%M")}', self.send.call_args_list[0].args[2])

    def test_a_failed_resume_is_tried_again_on_the_next_run_and_a_resumed_cloud_chat_gets_no_message(self):
        self.resume.return_value = subprocess.CompletedProcess([], 1, '', '\nError:\thost_failed:  no host\n  at x\n')
        self.repair({'proxy': row('p1', 'offline')}, 0, {'proxy'})
        self.resume.return_value = OK
        for minutes in (10, 20):
            self.repair({'proxy': row('p1', 'offline')}, minutes, {'proxy'})
        self.assertEqual(self.resume.call_count, 2)
        self.send.assert_not_called()
        # The log says why it failed, on one line its reader still splits into five fields.
        self.assertEqual([fields[4] for _, fields in team_watchdog.repairs()],
                         ['failed: Error: host_failed: no host', 'ok'])

    def test_a_cloud_chat_whose_host_connection_is_not_available_is_resumed_silently(self):
        def chat(connection):
            return {'id': 'p1', 'interruption_reason': None,
                    'status': {'activity': {'status': 'unknown', 'connection': connection}, 'was_interrupted': False}}
        self.assertEqual(self.repair({'proxy': chat('available')}, 0, {'proxy'}), 0)
        self.assertEqual(self.repair({'gamma': chat('unavailable')}, 0), 0)
        self.assertEqual(self.repair({'proxy': chat('unavailable')}, 5, {'proxy'}), 1)
        self.assertEqual([call.args[1] for call in self.resume.call_args_list], ['p1'])
        self.send.assert_not_called()

    def test_a_resumed_member_with_work_is_told_to_resume_it(self):
        with redirect_stdout(io.StringIO()):
            team_watchdog.repair('github', {'gamma': row('z1', 'offline'), 'theta': row('r1', 'offline')}, 'delta',
                                 NOW, (), {'gamma': ['mac-cap'], 'theta': []})
        self.assertEqual([call.args[1] for call in self.resume.call_args_list], ['z1', 'r1'])
        self.assertEqual([call.args[1:] for call in self.send.call_args_list],
                         [('z1', f'{team_watchdog.HEARTBEAT} {team_watchdog.RESUMED} Your active work: mac-cap.')])

    def test_a_held_member_is_never_messaged_and_goes_straight_to_the_escalation(self):
        primaries = {'gamma': row('z1', 'idle', True), 'delta': row('l1', 'busy')}
        for minutes in (0, 31, 62):
            self.repair(primaries, minutes, held={'gamma'})
        sent = [call.args[1:] for call in self.send.call_args_list]
        self.assertEqual([session for session, _ in sent], ['l1'])
        self.assertIn('gamma is still interrupted and idle after 0 wakes (session z1)', sent[0][1])

    def test_a_user_stop_an_unknown_reason_and_a_busy_or_uninterrupted_member_are_left_alone(self):
        self.assertEqual(self.repair({'gamma': row('z1', 'busy', True), 'theta': row('r1', 'idle'),
                                      'zeta': row('e1', 'idle', True, 'user_stop'),
                                      'eta': row('p1', 'idle', True, None)}), 0)
        self.send.assert_not_called()
        self.resume.assert_not_called()

    def test_without_an_escalation_target_the_failure_is_logged_once(self):
        primaries = {'gamma': row('z1', 'idle', True)}
        for minutes in (0, 31, 62, 93):
            self.repair(primaries, minutes)
        log = (self.folder / 'repairs.log').read_text(encoding='utf-8')
        self.assertEqual(log.count('\tescalate\t'), 1)
        self.assertIn('\tgamma\tescalate\tz1\tdelta failed', log)
        self.assertEqual(self.send.call_count, 2)

    def test_check_lists_the_last_day_of_repairs_and_skips_malformed_lines(self):
        self.repair({'gamma': row('z1', 'offline')})
        with (self.folder / 'repairs.log').open('a', encoding='utf-8') as stream:
            stream.write('not a line\n2026-12-12T00:00:00+00:00\ttheta\twake\tt1\tok\n')
        self.assertEqual(team_watchdog.recent(NOW + timedelta(minutes=5)),
                         ['repaired  2026-12-14T22:00:00+00:00  gamma  resume  z1  ok'])

    def test_the_app_starts_detached_minimized_and_without_focus(self):
        with patch.object(team_watchdog.subprocess, 'Popen') as popen, redirect_stdout(io.StringIO()):
            team_watchdog.launch_app('github', NOW)
        self.assertEqual(popen.call_args.args[0], ['github'])
        options = popen.call_args.kwargs
        if team_watchdog.WINDOWS:
            self.assertEqual(options['startupinfo'].wShowWindow, team_watchdog.SW_SHOWMINNOACTIVE)
            self.assertTrue(options['creationflags'] & subprocess.DETACHED_PROCESS)
        else:
            self.assertTrue(options['start_new_session'])
        self.assertIn('\tapp\tlaunch\t-\tstarted', (self.folder / 'repairs.log').read_text(encoding='utf-8'))

    def test_a_failing_credential_is_logged_once_per_half_hour_and_cleared_when_it_works(self):
        results = {'az': 1, 'gh': 0}

        def run(command, **_):
            return subprocess.CompletedProcess(command, results[Path(command[0]).stem.lower()], '', '')

        with patch.object(team_watchdog.shutil, 'which', side_effect=lambda tool: tool), \
                patch.object(team_watchdog.subprocess, 'run', side_effect=run), redirect_stdout(io.StringIO()):
            self.assertEqual(team_watchdog.credentials(NOW), 1)
            self.assertEqual(team_watchdog.credentials(NOW + timedelta(minutes=10)), 1)
            results['az'] = 0
            self.assertEqual(team_watchdog.credentials(NOW + timedelta(minutes=20)), 0)
            results['az'] = 1
            team_watchdog.credentials(NOW + timedelta(minutes=21))
        log = (self.folder / 'repairs.log').read_text(encoding='utf-8')
        self.assertEqual(log.count('\tcredentials\tado\t-\tfailed'), 2)
        self.assertNotIn('\tgithub\t', log)

    def test_check_starts_the_app_only_with_repair_and_after_two_failures_in_a_row(self):
        with patch.object(team.app_bridge, 'github_command', return_value='github'), \
                patch.object(team.app_bridge, 'list_sessions', side_effect=ValueError('app not running')), \
                patch.object(team_watchdog, 'launch_app') as launch, redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(ValueError, 'app not running'):
                team.check({}, False, '/work')
            self.assertEqual(team.check({}, False, '/work', repair=True), 1)
            launch.assert_not_called()
            team_watchdog.app_up()
            team.check({}, False, '/work', repair=True)
            launch.assert_not_called()
            team.check({}, False, '/work', repair=True)
        launch.assert_called_once()

    def test_repairs_run_only_while_the_ledger_says_running(self):
        ledger = self.folder / 'ledger.txt'
        lists = {str(ledger): 'ledger', 'work.txt': 'work'}
        for text, expected in (('# Ledger\n\nState: running\n', True), ('# Ledger\n\nState: EOD 12-14\n', False),
                               ('# Ledger\n', False)):
            with self.subTest(text=text):
                ledger.write_text(text, encoding='utf-8')
                self.assertEqual(team_watchdog.running(lists, str), expected)
        self.assertFalse(team_watchdog.running({str(self.folder / 'missing.txt'): 'ledger'}, str))
        self.assertFalse(team_watchdog.running(None, str))
        with patch.object(team_watchdog, 'running', return_value=False), \
                patch.object(team, 'check', return_value=0) as check, patch.dict(team_watchdog.os.environ, {team_commands.SESSION_ENV: ''}), \
                redirect_stdout(io.StringIO()) as out:
            team.main('session-heartbeat', {}, ['run'], '/work', [], lists, str)
        self.assertFalse(check.call_args.args[5])
        self.assertIn('repairs paused', out.getvalue())


class TestPresence(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.folder / 'sessions'
        self.enterContext(patch.object(team_watchdog, 'state_dir', return_value=self.folder / 'state'))
        self.set_mode = self.enterContext(patch.object(team_watchdog.app_bridge, 'set_mode', side_effect=self.switch))
        self.mode, self.now, self.messages, self.switches = 'interactive', NOW, {}, []
        self.write('l1', [])
        self.write('c1', [])

    def switch(self, _github, _session, mode):
        """The app records a mode change in the session's events, as `github session set --mode` does."""
        self.switches.append((self.now, mode))
        self.write('l1', self.messages.get('l1', []))
        return OK

    def write(self, session, messages):
        self.messages[session] = messages
        folder = self.root / session
        folder.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({'type': 'user.message', 'timestamp': (NOW + timedelta(minutes=minute)).isoformat()
                             .replace('+00:00', 'Z'), 'data': {**({'source': source} if source else {}),
                                                              'content': text}})
                 for minute, source, text in messages]
        lines += [json.dumps({'type': 'session.mode_changed', 'timestamp': at.isoformat().replace('+00:00', 'Z'),
                              'data': {'newMode': mode}}) for at, mode in (self.switches if session == 'l1' else [])]
        (folder / 'events.jsonl').write_text('\n'.join(lines + ['not json']) + '\n', encoding='utf-8')

    def presence(self, minutes, action=None):
        self.now = NOW + timedelta(minutes=minutes)
        with redirect_stdout(io.StringIO()) as out:
            status = team_watchdog.presence('github', 'delta', {'id': 'l1', 'mode': self.mode}, {'c1': 'Cloud'}, self.root,
                                            NOW + timedelta(minutes=minutes), timedelta(minutes=30), action)
        if self.set_mode.call_args:
            self.mode = self.set_mode.call_args.args[2]
        return status, out.getvalue()

    def test_only_his_own_messages_count_and_report_never_switches(self):
        self.write('l1', [(0, None, 'hi'), (20, 'agent-abc', 'teammate'), (25, 'system', 'wake'),
                          (26, None, 'Watchdog: resume')])
        self.write('c1', [(5, None, 'relay this')])
        self.assertIn('User last wrote 29m ago: present; delta is interactive', self.presence(34)[1])
        self.assertIn('User last wrote 31m ago: away; delta is interactive', self.presence(36)[1])
        self.set_mode.assert_not_called()

    def test_a_relaying_members_messages_count_unless_headed_with_her_name(self):
        self.write('l1', [(0, None, 'hi'), (10, 'agent-c1', 'what are you thinking about'),
                          (20, 'agent-c1', 'Cloud: User sent a screenshot'), (25, 'agent-x9', 'teammate')])
        self.assertIn('User last wrote 25m ago: present', self.presence(35)[1])

    def test_a_read_chat_whose_member_relays_nothing_counts_only_what_user_types_there(self):
        # 12-21 08:08: a teammate's own report to the lead read as User's words, because `via` lists her chat.
        members = {'cloud': {'name': 'Cloud', 'location': 'cloud'}, 'beta': {'name': 'Beta'}}
        channels = team_watchdog.user_channels({'cloud': {'id': 'c1'}, 'beta': {'id': 'p1'}, 'lead': {'id': 'l1'}},
                                               members, ['cloud', 'beta'])
        self.assertEqual(channels, {'c1': 'Cloud', 'p1': None})
        self.write('l1', [(0, None, 'hi'), (30, 'agent-p1', '🟥 L, the sprint rollover is done')])
        self.write('p1', [(10, None, 'deploy it')])
        self.assertEqual(team_watchdog.user_last({'id': 'l1'}, channels, self.root), NOW + timedelta(minutes=10))

    def test_his_lines_a_relay_forwards_count_when_he_wrote_them(self):
        def at(minute):
            return f'{(NOW + timedelta(minutes=minute)).astimezone():%H:%M}'
        # A relay's note that carries his line counts at that line's time.
        self.write('l1', [(0, None, 'hi'), (21, 'agent-c1', f'Cloud: call on, with A. His line: User to 🟦 A, {at(20)}: go')])
        self.assertIn('User last wrote 10m ago', self.presence(30)[1])
        # A late batch counts each line at its own time, never when it arrived, so it can't extend his activity.
        self.write('l1', [(0, None, 'hi'), (40, 'agent-c1', f"FYI, User's lines you missed:\n"
                                                            f'User to 🟥 L, {at(22)}: one\nUser to 🟥 L, {at(24)}: two')])
        self.assertIn('User last wrote 16m ago', self.presence(40)[1])
        # An unstamped call line counts when it arrived.
        self.write('l1', [(0, None, 'hi'), (38, 'agent-c1', 'Cloud: on the call.\nUser to L: let me see')])
        self.assertIn('User last wrote 2m ago', self.presence(40)[1])
        # A relay's note without his lines, or code quoting one, never counts.
        self.write('l1', [(0, None, 'hi'), (30, 'agent-c1', 'Cloud: his call ended after 10 quiet minutes'),
                          (31, None, f'work-monitor: User to 🟥 L, {at(31)}: quoted')])
        self.assertIn('User last wrote 35m ago', self.presence(35)[1])

    def test_a_relay_mode_line_in_her_note_counts_at_its_time(self):
        arrived = datetime(2026, 12, 18, 21, 30).astimezone()
        note = 'proxy: call ended at 21:18 after 10 quiet minutes; back to relay mode. ...\n\nUser, 21:18: "@L status update"'
        path = self.folder / 'relay.jsonl'
        for text, written in ((note, arrived - timedelta(minutes=12)),
                              ('proxy: User, 21:25, to me: are you there?', arrived - timedelta(minutes=5)),
                              ('proxy: call ended at 21:18 after 10 quiet minutes (last from User 21:08).', None),
                              # His own words she relays count when they arrive, even quoting an older line.
                              ('as I said: User, 21:02: "the old thing"', arrived),
                              ('FYI the build is green', arrived),
                              ("FYI, mostly context, act only if it's yours:\nUser to 🟪 R, 21:04: check the run",
                               arrived - timedelta(minutes=26))):
            path.write_text(json.dumps({'type': 'user.message', 'timestamp': arrived.astimezone(timezone.utc).isoformat()
                                        .replace('+00:00', 'Z'), 'data': {'source': 'agent-c1', 'content': text}}) + '\n',
                            encoding='utf-8')
            with self.subTest(text=text):
                self.assertEqual(team_watchdog.last_user_message(path, {'c1': 'proxy:'}), written)

    def test_switch_goes_autopilot_when_idle_and_back_only_on_a_newer_message(self):
        self.write('l1', [(0, None, 'hi')])
        self.presence(10, 'switch')
        self.set_mode.assert_not_called()
        self.presence(31, 'switch')
        self.assertEqual(self.set_mode.call_args.args[1:], ('l1', 'autopilot'))
        self.presence(40, 'switch')
        self.assertEqual(self.set_mode.call_count, 1)
        self.write('c1', [(45, None, 'im back')])
        back = unittest.mock.Mock()
        self.now = NOW + timedelta(minutes=46)
        with redirect_stdout(io.StringIO()):
            team_watchdog.presence('github', 'delta', {'id': 'l1', 'mode': self.mode}, {'c1': 'Cloud'}, self.root,
                                   NOW + timedelta(minutes=46), timedelta(minutes=30), 'switch', back)
        self.assertEqual(self.set_mode.call_args.args[1:], ('l1', 'interactive'))
        back.assert_called_once()

    def test_an_explicit_away_holds_until_he_writes_again(self):
        self.write('l1', [(0, None, 'im away')])
        self.presence(1, 'away')
        self.assertEqual(self.mode, 'autopilot')
        self.presence(5, 'switch')
        self.assertEqual(self.set_mode.call_count, 1)
        self.write('l1', [(0, None, 'im away'), (8, None, 'back')])
        self.presence(9, 'switch')
        self.assertEqual(self.mode, 'interactive')
        log = (self.folder / 'state' / 'repairs.log').read_text(encoding='utf-8')
        self.assertEqual(log.count('\tdelta\tmode '), 2)

    def test_a_message_after_the_switch_that_is_already_idle_old_is_not_a_return(self):
        self.write('l1', [(0, None, 'hi')])
        self.presence(31, 'switch')
        self.write('l1', [(0, None, 'hi'), (32, None, 'one more thing')])
        self.presence(70, 'switch')
        self.assertEqual((self.mode, self.set_mode.call_count), ('autopilot', 1))


class TestGreet(unittest.TestCase):
    TEAM = {'lead': {}, 'ann': {}, 'bea': {}, 'cy': {}, 'dee': {'location': 'cloud'}}
    GREETING = {'message': 'He is back; greet him in your own chat.', 'except': ['lead']}

    def setUp(self):
        rows = [{'id': 'a-old', 'created_at': '1'}, {'id': 'a-new', 'created_at': '2'}, {'id': 'b1', 'created_at': '1'},
                {'id': 'l1', 'created_at': '1'}]
        stored = {'a-old': {'agent': 'ann'}, 'a-new': {'agent': 'ann'}, 'b1': {'agent': 'bea'}, 'l1': {'agent': 'lead'}}
        self.enterContext(patch.object(team.app_bridge, 'list_sessions', return_value=rows))
        self.enterContext(patch.object(team.app_bridge, 'settings', return_value=stored))
        self.send = self.enterContext(patch.object(team.app_bridge, 'send_message', return_value=OK))
        busy = {'b1': {'activity': {'status': 'busy'}}}
        self.enterContext(patch.object(team.app_bridge, 'session_status',
                                       side_effect=lambda github, session: busy.get(session, {'activity': {'status': 'idle'}})))

    def greet(self, greeting):
        with redirect_stdout(io.StringIO()) as out:
            status = team.greet(self.TEAM, greeting, 'github')
        return status, out.getvalue().splitlines()

    def test_each_idle_member_but_the_excepted_gets_the_message_at_her_newest_session(self):
        status, lines = self.greet(self.GREETING)
        self.assertEqual(status, 1)
        self.assertEqual([call.args[1:] for call in self.send.call_args_list], [('a-new', f"{team_watchdog.TEAMMATE} {self.GREETING['message']}")])
        self.assertEqual(lines, ['asked  ann  a-new', 'skipped  bea  b1  busy', 'missed  cy  no session'])

    def test_a_malformed_greeting_is_refused_before_sending(self):
        for greeting in (None, {'message': ' '}, {'message': 'hi', 'except': 'lead'}, {'message': 'hi', 'except': ['zed']}):
            with self.subTest(greeting=greeting), self.assertRaisesRegex(ValueError, 'ai.teamGreeting must be'):
                self.greet(greeting)
        self.send.assert_not_called()


class TestScheduledTask(unittest.TestCase):
    def setUp(self):
        self.calls, self.legacy, self.create, self.stuck = [], True, 0, False
        self.enterContext(patch.object(team_watchdog, 'WINDOWS', True))
        self.enterContext(patch.object(team_watchdog.subprocess, 'run', side_effect=self.schtasks))

    def schtasks(self, command, **_):
        self.calls.append(command)
        if '/XML' in command:
            self.xml = Path(command[command.index('/XML') + 1]).read_text(encoding='utf-16')
        legacy = any(name in command for name in team_watchdog.LEGACY_TASKS)
        code = self.create if '/Create' in command else int(legacy and (not self.legacy or self.stuck and '/Delete' in command))
        return subprocess.CompletedProcess(command, code, 'SUCCESS', '')

    def watchdog(self, *arguments):
        with redirect_stdout(io.StringIO()):
            return team_watchdog.watchdog(*arguments)

    def test_install_registers_a_windowless_task_every_ten_minutes_and_at_logon(self):
        with patch.dict(team_watchdog.os.environ, {'DEV': 'D:\\work\\', 'DEVCONFIG': 'box'}):
            self.assertEqual(self.watchdog('install', 'D:\\work', 'delta'), 0)
        self.assertEqual(self.calls[0][:3], ['schtasks', '/Create', '/TN'])
        for part in ('<LogonTrigger>', '<Interval>PT5M</Interval>', '<MultipleInstancesPolicy>IgnoreNew',
                     '<WakeToRun>true</WakeToRun>',
                     'team_watchdog.py&quot; --env &quot;DEV=D:\\work&quot; --env &quot;DEVCONFIG=box&quot; '
                     'ai session-heartbeat run --escalate delta', '<WorkingDirectory>D:\\work</WorkingDirectory>'):
            self.assertIn(part, self.xml)

    def test_install_removes_the_old_task_name_only_after_the_new_task_is_registered(self):
        def install():
            self.calls.clear()
            with patch.dict(team_watchdog.os.environ, {'DEV': 'D:\\work', 'DEVCONFIG': 'box'}):
                self.watchdog('install', 'D:\\work')
            return [(call[1], call[3]) for call in self.calls]
        new, (old, older) = team_watchdog.TASK, team_watchdog.LEGACY_TASKS
        self.assertEqual(install(), [('/Create', new), ('/Query', old), ('/Delete', old), ('/Query', older),
                                     ('/Delete', older)])
        self.legacy = False
        self.assertEqual(install(), [('/Create', new), ('/Query', old), ('/Query', older)])
        self.legacy, self.create = True, 1
        self.assertEqual(install(), [('/Create', new)])
        # A legacy task that won't delete would run beside the new one, so install fails and names it.
        self.create, self.stuck = 0, True
        with patch.dict(team_watchdog.os.environ, {'DEV': 'D:\\work', 'DEVCONFIG': 'box'}), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(team_watchdog.watchdog('install', 'D:\\work'), 1)
        self.assertIn(f'still registered: "{old}"', out.getvalue())

    def test_power_lines_flag_a_pending_restart_a_task_that_cannot_wake_and_an_unreadable_key(self):
        keys = {team_watchdog.RESTART_KEYS[0]: None, team_watchdog.RESTART_KEYS[1]: FileNotFoundError()}

        def open_key(_hive, key):
            if keys[key] is not None:
                raise keys[key]
            return 'handle'
        registry = unittest.mock.MagicMock(HKEY_LOCAL_MACHINE='hklm', OpenKey=open_key)
        xml = '<Task><Settings><StartWhenAvailable>true</StartWhenAvailable></Settings></Task>'

        def lines(task_xml, code=0, error=''):
            task = subprocess.CompletedProcess([], code, task_xml, error)
            with patch.dict(sys.modules, {'winreg': registry}), \
                    patch.object(team_watchdog, '_schtasks', return_value=task):
                return team_watchdog.power_lines()
        self.assertEqual([line.split(';')[0].split(' (')[0] for line in lines(xml)],
                         ['power: a Windows Update restart is pending', f'power: {team_watchdog.TASK} cannot wake '
                                                                        'the PC from standby'])
        keys[team_watchdog.RESTART_KEYS[0]] = PermissionError('denied')
        awake = xml.replace('<Settings>', '<Settings><WakeToRun>true</WakeToRun>')
        self.assertEqual(lines(awake), ['power: unknown whether an update restart is pending (denied)'])
        keys[team_watchdog.RESTART_KEYS[0]] = FileNotFoundError()
        self.assertEqual(lines('', code=1, error='ERROR: The system cannot find the file specified.'), [])
        self.assertEqual(lines('', code=1, error='ERROR: Access is denied.'),
                         [f'power: unknown whether {team_watchdog.TASK} can wake the PC (ERROR: Access is denied.)'])

    def test_install_refuses_without_the_dev_shell_context(self):
        with patch.dict(team_watchdog.os.environ, {'DEV': 'D:\\work'}, clear=True), \
                self.assertRaisesRegex(ValueError, 'DEVCONFIG is not set'):
            self.watchdog('install', 'D:\\work')
        self.assertEqual(self.calls, [])

    def test_the_scheduled_entry_replays_the_context_then_runs_dev(self):
        with patch.dict(team_watchdog.os.environ, {}, clear=True), patch.object(sys, 'argv', []), \
                patch.object(team_watchdog, '_console_less', return_value=False), \
                patch.object(team_watchdog.runpy, 'run_path') as run:
            team_watchdog.scheduled(['--env', 'DEV=D:\\work', '--env', 'DEVCONFIG=box', 'ai', 'session-heartbeat',
                                     'run'])
            self.assertEqual((os.environ['DEV'], os.environ['DEVCONFIG']), ('D:\\work', 'box'))
            self.assertEqual(sys.argv[1:], ['ai', 'session-heartbeat', 'run'])
        self.assertTrue(run.call_args.args[0].endswith('dev.py'))
        self.assertEqual(run.call_args.kwargs, {'run_name': '__main__'})

    @unittest.skipUnless(os.name == 'nt', 'CREATE_NO_WINDOW is Windows-only')
    def test_a_console_less_run_reruns_itself_with_one_hidden_console(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.object(team_watchdog, 'state_dir', return_value=folder), \
                patch.object(team_watchdog, '_console_less', return_value=True), \
                patch.object(team_watchdog.subprocess, 'run', return_value=subprocess.CompletedProcess([], 3)) as rerun, \
                patch.object(team_watchdog.runpy, 'run_path') as run, self.assertRaises(SystemExit) as stopped:
            team_watchdog.scheduled(['ai', 'session-heartbeat', 'run'])
        self.assertEqual(stopped.exception.code, 3)
        run.assert_not_called()
        command = rerun.call_args.args[0]
        self.assertEqual((Path(command[0]).name.casefold(), command[2:]),
                         ('python.exe', ['ai', 'session-heartbeat', 'run']))
        self.assertEqual(rerun.call_args.kwargs['creationflags'], subprocess.CREATE_NO_WINDOW)
        self.assertEqual(rerun.call_args.kwargs['env'][team_watchdog.HIDDEN], '1')

    def test_the_hidden_rerun_never_reruns_itself(self):
        with patch.dict(team_watchdog.os.environ, {team_watchdog.HIDDEN: '1'}):
            self.assertFalse(team_watchdog._console_less())  # pylint: disable=protected-access

    def test_status_and_uninstall_query_and_delete_the_task(self):
        self.watchdog('status', 'D:\\work')
        self.watchdog('uninstall', 'D:\\work')
        self.assertEqual([(call[1], call[3]) for call in self.calls],
                         [('/Query', team_watchdog.TASK), ('/Delete', team_watchdog.TASK),
                          *[(verb, name) for name in team_watchdog.LEGACY_TASKS for verb in ('/Query', '/Delete')]])

    def test_status_is_healthy_only_when_enabled_and_a_check_finished_recently(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(team_watchdog, 'state_dir', return_value=folder))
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
                team_watchdog.mark_checked(finished)
            with self.subTest(text=text), redirect_stdout(io.StringIO()) as out:
                self.assertEqual(team_watchdog._status(result, now), status)  # pylint: disable=protected-access
                self.assertIn(text, out.getvalue())

    def test_a_scheduled_check_stamps_its_completion_even_with_drift(self):
        with patch.object(team, 'check', return_value=1), \
                patch.object(team_watchdog, 'running', return_value=True), \
                patch.object(team_watchdog, 'mark_checked') as mark, patch.dict(team_watchdog.os.environ, {team_commands.SESSION_ENV: ''}):
            self.assertEqual(team.main('session-heartbeat', {}, ['run'], '/work', [], [], str), 1)
            mark.assert_called_once()
        with patch.object(team, 'check', side_effect=RuntimeError('crash')), \
                patch.object(team_watchdog, 'mark_checked') as mark, patch.dict(team_watchdog.os.environ, {team_commands.SESSION_ENV: ''}), self.assertRaises(RuntimeError):
            team.main('session-heartbeat', {}, ['run'], '/work', [], [], str)
        mark.assert_not_called()

    def test_only_windows_has_a_scheduled_task(self):
        with patch.object(team_watchdog, 'WINDOWS', False), self.assertRaisesRegex(ValueError, 'cron'):
            self.watchdog('install', '/work')


if __name__ == '__main__':
    unittest.main()

"""User's hourly update: what it drafts, and that it is always sent, recorded, or reported."""

from datetime import datetime, timedelta, timezone
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from dev_cli.ai import _session_runtime as session_runtime
from dev_cli.ai import cli
from dev_cli.ai import proxy_monitor
from dev_cli.ai import rollout
from dev_cli.ai import status_update
from dev_cli.ai import teammate
from dev_cli.ai import work_monitor
from dev_cli.core import ado_client
from dev_cli.core import terminal

NOW = datetime(2026, 12, 17, 18, 0, tzinfo=timezone.utc)
URL = 'https://dev.azure.com/o/p/_git/r/pullrequest/17809434'


def link(pr_id):
    return f'[PR {pr_id} Title]({URL})' if pr_id == '17809434' else None


def result(code):
    return subprocess.CompletedProcess([], code, '', 'client shut down' if code else '')


class RolloutTests(unittest.TestCase):
    """A Prod rollout's line opens every update: the run's stage and step timing, the owner's watch, then the verdict."""

    RUN = 'https://dev.azure.com/o/p/_build/results?buildId=123456789'

    def setUp(self):
        self.enterContext(patch.object(session_runtime, 'state_dir',
                                       return_value=Path(self.enterContext(tempfile.TemporaryDirectory()))))
        self.roster = {'echo': {'name': 'Echo', 'color': '🟩'}, 'cloud': {'location': 'cloud'}}
        self.records = [{'type': 'Stage', 'name': '🔒 Sources', 'state': 'completed', 'order': 2},
                        {'type': 'Stage', 'name': 'Deploy Prod', 'state': 'inProgress', 'order': 1}]
        self.dev = Mock(ado_request=Mock(side_effect=lambda method, url: {'records': self.records}))
        self.progress = self.enterContext(patch.object(rollout.progress, 'lines', return_value=[
            'Apply image 123456789: now Apply new image 37 of about 35 min; run 53 of about 82 min (median of 5 runs)']))
        with redirect_stdout(io.StringIO()):
            rollout.start('echo', f'{self.RUN}&view=logs', self.roster, NOW)

    def detail(self, now=NOW, notes=None):
        return [detail for _, _, detail, _ in rollout.lines(self.roster, notes, now, self.dev)]

    def key(self, notes=None):
        return [key for _, _, _, key in rollout.lines(self.roster, notes, NOW, self.dev)]

    def test_the_line_has_the_owner_link_stage_step_timing_and_watch_until_the_verdict_shows_for_an_hour(self):
        [(build, head, detail, _)] = rollout.lines(
            self.roster, {'echo': ('check 1 of 4: no errors', "(E's note, 5 min old)")}, NOW, self.dev)
        self.assertEqual((build, head), ('123456789', f"🟩 E's Prod rollout, [run 123456789]({self.RUN})"))
        self.assertEqual(detail, 'stage Deploy Prod; Apply image: now Apply new image 37 of about 35 min; run 53 of about '
                                 "82 min (median of 5 runs); watch: check 1 of 4: no errors (E's note, 5 min old)")
        self.progress.assert_called_once_with(self.dev, 'https://dev.azure.com/o/p', 123456789, now=NOW,
                                              durations=True)
        self.records.append({'type': 'Checkpoint', 'state': 'inProgress'})
        self.assertTrue(self.detail()[0].startswith('stage Deploy Prod, waiting on its checks or approval; Apply image'))
        self.dev.ado_request.side_effect = ado_client.AdoError('401 Unauthorized')
        self.assertEqual(self.detail(), ["can't read the run: 401 Unauthorized"])
        self.dev.ado_request.side_effect = lambda method, url: {'records': self.records}
        self.progress.side_effect = AttributeError('no attribute')
        self.assertEqual(self.detail(), ["can't read the run: no attribute"])
        state = session_runtime.load_state(rollout.FILE)
        session_runtime.save_state(rollout.FILE, {**state, '7': {'member': 'echo', 'closed': '2026-12-17T17:00:00'}})
        self.assertEqual(sorted(self.detail()), ["can't read the run: no attribute",
                                                 "can't show it: TypeError: can't subtract offset-naive and "
                                                 'offset-aware datetimes'])
        session_runtime.save_state(rollout.FILE, state)
        with redirect_stdout(io.StringIO()):
            rollout.done(123456789, 'healthy: all 4 checks passed', NOW)
        self.assertEqual(self.detail(NOW + timedelta(minutes=59)), ['verdict, 59 min ago: healthy: all 4 checks passed'])
        self.assertEqual(self.detail(NOW + timedelta(hours=1)), [])
        with self.assertRaisesRegex(ValueError, 'no active rollout'):
            rollout.done(123456789, 'again', NOW)
        for member, url in (('cloud', self.RUN), ('nobody', self.RUN), ('echo', 'https://example.com/run/1')):
            with self.assertRaises(ValueError):
                rollout.start(member, url, self.roster, NOW)

    def test_the_key_changes_with_a_new_step_stage_note_or_verdict_but_not_as_the_minutes_count(self):
        note = {'echo': ('check 1 of 4: no errors', "(E's note, 5 min old)")}
        first = self.key(note)
        self.progress.return_value = ['Apply image 123456789: now Apply new image, 3 min past its usual 35; run 60 of '
                                      'about 82 min (median of 6 runs)']
        self.assertNotEqual(self.key(note), first)  # the step went past its usual
        past = self.key(note)
        self.progress.return_value = ['Apply image 123456789: now Apply new image, 9 min past its usual 36; run 66 of '
                                      'about 83 min (median of 5 runs)']
        self.assertEqual(self.key({'echo': ('check 1 of 4: no errors', "(E's note, 11 min old)")}), past)
        self.assertNotEqual(self.key({'echo': ('check 2 of 4: no errors', "(E's note, 0 min old)")}), past)
        self.progress.return_value = ['Apply image 123456789: now Verify pods 2 of about 5 min; run 67 of about 83 min']
        self.assertNotEqual(self.key(note), past)
        before = self.key(note)
        self.records[1]['name'] = 'Deploy Prod 2'
        self.assertNotEqual(self.key(note), before)
        self.assertFalse(rollout.changed({}))
        self.assertTrue(rollout.changed({'123456789': past[0]}))
        rollout.received({'123456789': past[0]})
        self.assertFalse(rollout.changed({'123456789': past[0]}))
        current = self.key(note)[0]
        rollout.received({'123456789': current})
        self.dev.ado_request.side_effect = OSError('timed out')  # a passing failure is never news
        self.assertEqual(self.key(note), [['live', None, 'check 1 of 4: no errors']])
        self.assertFalse(rollout.changed({'123456789': self.key(note)[0]}))
        later = {'echo': ('check 2 of 4: no errors', "(E's note, 0 min old)")}
        [unread] = self.key(later)  # while the run can't be read, a new watch note is still news
        self.assertTrue(rollout.changed({'123456789': unread}))
        rollout.received({'123456789': unread})
        self.assertEqual(session_runtime.load_state(rollout.SENT)['123456789'], [current[0], current[1], unread[2]])
        self.dev.ado_request.side_effect = lambda method, url: {'records': self.records}
        self.assertFalse(rollout.changed({'123456789': self.key(later)[0]}))  # the read recovers: not news
        self.assertFalse(rollout.changed({'123456789': None}))
        rollout.received({'123456789': None})
        self.assertFalse(rollout.changed({'123456789': self.key(later)[0]}))

    def test_a_rollout_first_seen_during_an_outage_still_reports_its_run_once_it_can_be_read(self):
        session_runtime.save_state(rollout.SENT, {})
        self.dev.ado_request.side_effect = OSError('timed out')
        note = {'echo': ('watching', "(E's note, 1 min old)")}
        [unread] = self.key(note)
        self.assertTrue(rollout.changed({'123456789': unread}))
        rollout.received({'123456789': unread})
        self.assertEqual(session_runtime.load_state(rollout.SENT)['123456789'], ['live', None, 'watching'])
        self.dev.ado_request.side_effect = lambda method, url: {'records': self.records}
        [read] = self.key(note)
        self.assertTrue(rollout.changed({'123456789': read}))  # the first read of the run is news
        rollout.received({'123456789': read})
        self.records[1]['name'] = 'Verify Prod'
        self.assertTrue(rollout.changed({'123456789': self.key(note)[0]}))  # and so are its later changes
        with redirect_stdout(io.StringIO()):
            rollout.done(123456789, 'healthy', NOW)
        self.assertEqual(self.key(), [['verdict', 'healthy']])
        self.assertTrue(rollout.changed({'123456789': ['verdict', 'healthy']}))
        self.assertTrue(rollout.due(NOW, timedelta(minutes=5)))
        self.assertFalse(rollout.due(NOW + timedelta(minutes=4), timedelta(minutes=5)))
        self.assertTrue(rollout.due(NOW + timedelta(minutes=5), timedelta(minutes=5)))
        session_runtime.save_state(rollout.FILE, {})
        self.assertFalse(rollout.due(NOW + timedelta(minutes=20), timedelta(minutes=5)))

    def test_a_partial_run_never_reads_as_a_pass(self):
        for result, shown in (('partiallySucceeded', 'partially succeeded, not a clean run'),
                              ('succeededWithIssues', 'succeeded with issues, not a clean run')):
            self.progress.return_value = [f'RE Deploy 123456789: {result}, 78 min']
            self.assertEqual(self.detail(), [f'stage Deploy Prod; RE Deploy: {shown}, 78 min'])
        self.progress.return_value = ['RE Deploy 123456789: succeeded, 78 min']
        self.assertEqual(self.detail(), ['stage Deploy Prod; RE Deploy: succeeded, 78 min'])

    def test_each_update_opens_with_the_rollouts_and_a_flagged_line_keeps_only_its_owner_and_link(self):
        hourly = status_update.Hourly.__new__(status_update.Hourly)
        hourly.roster, hourly.check = self.roster, lambda text: 'flagged' if 'R0d' in text else ''
        session_runtime.save_state(teammate.NOW_FILE, {
            'echo': {'text': 'check 2 of 4: healthy', 'at': (NOW - timedelta(minutes=5)).isoformat()},
            'zulu': {'text': 'old', 'at': (NOW - timedelta(hours=4)).isoformat()}})
        with patch.object(rollout, 'lines', return_value=[('1', 'A', 'fine', ['a']), ('2', 'B', 'run R0d', ['b'])]) as read:
            self.assertEqual(hourly.rollout_state(NOW), (['A: fine', 'B: open the run for its live state'],
                                                         {'1': ['a'], '2': ['b']}))
        self.assertEqual(read.call_args.args[1], {'echo': ('check 2 of 4: healthy', "(E's note, 5 min old)")})
        hourly.parts = lambda now: ([], [], [], NOW)
        hourly.team_lines, hourly.rollout_lines = lambda now: ['🟥 L: x'], lambda now: ['R']
        hourly.rollout_state = lambda now: (['R'], {})
        self.assertEqual(hourly.draft(NOW).splitlines()[:5], [f'{status_update.OPENING} {status_update.clock(NOW)}.',
                                                              '', 'R', '', '🟥 L: x'])
        hourly.check = lambda text: 'flagged'
        self.assertEqual(hourly.summary(NOW).splitlines()[:3], [f'{status_update.OPENING} {status_update.clock(NOW)}.',
                                                                '', 'R'])

    def test_a_verdict_shows_until_the_user_has_received_it_and_a_live_line_always_shows(self):
        hourly = status_update.Hourly.__new__(status_update.Hourly)
        hourly.roster, hourly.check = self.roster, lambda text: ''
        with redirect_stdout(io.StringIO()):
            rollout.done(123456789, 'healthy', NOW)
        lines, keys = hourly.rollout_state(NOW)
        self.assertEqual((lines, keys), ([f"🟩 E's Prod rollout, [run 123456789]({self.RUN}): verdict, 0 min ago: healthy"],
                                         {'123456789': ['verdict', 'healthy']}))
        rollout.received(keys)
        self.assertEqual(hourly.rollout_state(NOW + timedelta(minutes=5)), ([], keys))
        self.assertFalse(rollout.changed(keys))
        self.assertFalse(rollout.repeat('1', ['live', 'stage Deploy', None], {'1': ['live', 'stage Deploy', None]}))


class HourlyTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        self.record = folder / 'hourly.json'
        self.enterContext(patch.object(status_update, 'record_path', return_value=self.record))
        self.enterContext(patch.object(status_update.app, 'github_command', return_value='github'))
        self.hourly = status_update.Hourly.__new__(status_update.Hourly)
        self.hourly.session = 'p1'
        self.hourly.draft = lambda now: f'{status_update.OPENING} 18:00.\nFull draft.\n'
        self.hourly.summary = lambda now: f'{status_update.OPENING} 18:00: short.\n'
        self.flagged = set()
        self.hourly.check = lambda text, **_: 'flagged' if text in self.flagged else ''

    def send(self, codes, text=None):
        sent = []

        def send(github, session, body):
            sent.append(body)
            return result(codes[len(sent) - 1])
        return self.hourly.send(NOW, text, send=send, sleep=lambda seconds: None), sent

    def test_landed_work_is_each_done_entry_and_merge_once_with_a_pointer_to_newer_log_entries(self):
        since = datetime(2026, 12, 17, 17, 58).astimezone()
        ledger = ('# Done\n- (P1) Passkeys - id: passkey - owner: Alfa\n'
                  '  - Done 12-17 17:55 (Alfa): before the last update.\n'
                  '- (P2) Hourly - id: hourly - owner: Alfa\n'
                  '  - Done 12-17 18:2x (Alfa): live with PR 17809434. Long detail.\n')
        done = status_update.ledger_done(ledger, since)
        self.assertEqual(done, [('hourly', 'live with PR 17809434.', 'Alfa')])
        lines = status_update.receipts(done, ['17809434', '17945502'], 0, link)
        self.assertEqual(lines, [f'- Done (hourly): live with PR [17809434]({URL}).', '- Merged: 17945502'])
        self.assertNotIn('shipped', ' '.join(lines).lower())
        # A sparse hour: nothing in the log since, yet the merge and the Done entry still show, once each.
        log = '- 17:45 Ada: logged at 14:45 by a clock running ahead.\n- 15:03 Ada: clock fixed.\n- 17:50 Ada: x\n'
        self.assertEqual(status_update.new_log_entries(log, since), 0)
        self.assertEqual(status_update.new_log_entries(log + '- 18:05 User: y\n', since), 1)
        self.assertEqual(status_update.receipts(done, ['17809434'], 1, link),
                         [f'- Done (hourly): live with PR [17809434]({URL}).',
                          "- More in today's team log: 1 new entry."])
        # Each item for User starts with its owner's marker, and the summary's counts still see it.
        marks = {'Alfa': '\U0001F7E5'}
        self.assertEqual(status_update.receipts(done, [], 0, link, marks)[0],
                         f'- \U0001F7E5 Done (hourly): live with PR [17809434]({URL}).')
        self.assertEqual(status_update._unmarked('- \U0001F7E5 Done (hourly): x'),  # pylint: disable=protected-access
                         '- Done (hourly): x')

    def test_the_work_list_gives_each_p0_to_p2_item_its_latest_status(self):
        work = ('# Work In Progress\n\n(0) Fix Mac - id: mac - owner: Alfa\n  - Found it.\n  - active\n\n'
                '(1) Lock Batch - id: batch - owner: Bravo\n  - waiting on User since 2026-12-17 15:03\n\n'
                '(2) Shared hosting - id: host - owner: Bravo\n  - Draft passed review. Builds next.\n\n'
                '(2) Timeouts - id: time - owner: Bravo\n  - active\n\n'
                '(3) Later - id: later - owner: Alfa\n  - active\n\n# Backlog\n(1) Not yet - id: no - owner: Alfa\n')
        self.assertEqual(status_update.work_items(work, link, {'Bravo': '\U0001F7E6'})[1],
                         '- \U0001F7E6 P1 Lock Batch (Bravo): waiting on User since Dec 17, 3:03 PM')
        self.assertEqual(status_update.work_items(work, link),
                         ['- P0 Fix Mac (Alfa): active; Found it.',
                          '- P1 Lock Batch (Bravo): waiting on User since Dec 17, 3:03 PM',
                          '- P2: 2 items in progress'])

    def test_the_ledger_adds_its_p0_and_p1_entries_after_the_work_list(self):
        folder = self.record.parent
        (folder / 'work.txt').write_text('# Work In Progress\n\n(1) Lock Batch - id: batch - owner: Bravo\n'
                                         '  - Draft passed review. Builds next.\n', encoding='utf-8')
        (folder / 'ledger.txt').write_text(
            "# Team ledger\n\n# In Progress\n\n- (P1) One name per service (User 12-18 19:39, 'Lets go (now)'; 20:01,"
            " 'call it') - id: names - owner: Alfa (Bravo reviews)\n  - Locked 20:04 by User.\n"
            ' - 21:20 User to A: approved with PR 17809434. Next: checks.\n'
            "- (P2) Later (User 12-18 18:45, 'yes') - id: later - owner: Bravo\n  - Monday.\n\n"
            '# Done\n\n- (P1) Old - id: old - owner: Alfa\n  - Finished.\n', encoding='utf-8')
        hourly = status_update.Hourly.__new__(status_update.Hourly)
        hourly.dev = type('Dev', (), {'pr_link': staticmethod(link)})()
        hourly.logs, hourly.state, hourly.marks = folder, folder / 'state.md', {}
        hourly.roster, hourly.lead, hourly.check = {'alfa': {'color': '\U0001F7E5'}}, None, lambda text: ''
        hourly.state.write_text('## Review order\n', encoding='utf-8')
        hourly.work, hourly.ledger = folder / 'work.txt', folder / 'ledger.txt'
        self.enterContext(patch.object(status_update, 'merged_prs', return_value=[]))
        self.enterContext(patch.object(status_update.session_runtime, 'state_dir', return_value=folder))
        self.enterContext(patch.multiple(status_update.blocked, todo=lambda *args: ([], None),
                                         pr_reader=lambda dev: None, publish_hold=lambda *args: None,
                                         presence_reader=lambda *args: None))
        # 12-28: every status leads with what each teammate is working on, and the to-do still ends it.
        opening = f'{status_update.OPENING} {status_update.clock(NOW)}.\n\n'
        draft = status_update.Hourly.draft(hourly, NOW)
        self.assertTrue(draft.startswith(f'{opening}\U0001F7E5 A: One name per service\n\nMerged and done since'))
        self.assertIn(
            'P0 and P1 work:\n- P1 Lock Batch (Bravo): Draft passed review.\nTeam:\n'
            f'- P1 One name per service (Alfa): 9:20 PM User to A: approved with PR [17809434]({URL}).\n\n', draft)
        self.assertTrue(draft.endswith('\n\nYour to-do:\n'))
        summary = status_update.Hourly.summary(hourly, NOW)
        self.assertTrue(summary.startswith(f'{opening}\U0001F7E5 A: One name per service\n\n0 merged or done since'))
        self.assertIn('2 P0 and P1 items in progress', summary)
        hourly.check = lambda text: 'flagged'  # the summary drops the block rather than fail the lint
        self.assertTrue(status_update.Hourly.summary(hourly, NOW).startswith(
            f'{status_update.OPENING} {status_update.clock(NOW)}: 0 merged or done since'))
        self.assertEqual(status_update.ledger_items('# In Progress\n- (P0) Fix - id: f - owner: Alfa\n'
                                                  '  - Waiting on User since 2026-12-18 24:00\n', link),
                         ['- P0 Fix (Alfa): Waiting on User since 2026-12-18 24:00'])
        (folder / 'work.txt').write_text('# Work In Progress\n', encoding='utf-8')
        self.assertIn('P0 and P1 work:\n- none\nTeam:\n- P1 One name',
                      status_update.Hourly.draft(hourly, NOW))

    def test_each_teammate_gets_one_line_on_what_she_is_working_on_the_lead_first(self):
        # James 12-28 15:17: "status means what are you working on?"
        work = ('# Work In Progress\n\n(2) Shared hosting - id: host - owner: Bravo\n  - active\n\n'
                '(0) Fix Mac for PR 17809434 - id: mac - owner: Bravo\n  - Found it.\n  - active\n\n'
                '(1) Lock Batch - id: batch - owner: Bravo\n  - waiting on User since 2026-12-17 15:03\n\n'
                '(3) Probe - id: probe - owner: Charlie\n  - waiting on Delta since 2026-12-17 10:00\n\n'
                '(1) Timeouts - id: time - owner: Charlie\n'
                '  - waiting on User (reviewer asks) since 2026-12-17 09:08\n\n'
                '# Backlog\n\n(1) Not yet - id: no - owner: Echo\n')
        ledger = ("# In Progress\n\n- (P1) Off hours (User 12-18, 'go') - id: off - owner: Alfa (design), "
                  'Bravo builds\n  - Waiting on: User since 2026-12-17 08:26\n'
                  '- (P2) Upskill (User, 12-14) - id: up - owner: Alfa\n  - Next round.\n\n'
                  '# Done\n\n- (P2) Retry - id: retry - owner: Delta\n  - Done 12-17 09:4x (Alfa): live.\n'
                  '- (P2) Older - id: older - owner: Echo\n  - Done 12-16 10:00 (Alfa): live.\n'
                  # S-SW-1: a mistyped time is no Done line, rather than an error that stops the update.
                  '- (P2) Typo - id: typo - owner: Foxtrot\n  - Done 12-17 9:7x (Alfa): live.\n')
        roster = {'bravo': {'color': '\U0001F7E6'}, 'alfa': {'color': '\U0001F7E5'},
                  'charlie': {'color': '\U0001F7E9'}, 'delta': {'color': '\u2b1c'},
                  'echo': {'color': '\u2b1b', 'standby': 'the next safety review'}, 'foxtrot': {},
                  'cloud': {'name': 'proxy', 'color': '\u2601\ufe0f', 'location': 'cloud', 'session': 'p'}}
        finished = status_update.clock(datetime(2000, 1, 1, 9, 40))
        expected = ['\U0001F7E5 A: Upskill',
                    f'\U0001F7E6 B: Fix Mac for PR [17809434]({URL}), and 1 more active',
                    '\U0001F7E9 C: waiting on you for Timeouts, and 1 more',
                    f'\u2b1c D: finished Retry at {finished}',
                    '\u2b1b E: standing by for the next safety review',
                    'F: on standby, with nothing assigned']
        self.assertEqual(status_update.working(work, ledger, roster, NOW, link, 'alfa'), expected)
        # L 12-28: her `ai teammate now` line says what she's doing while it's under 3 hours old.
        current = {'alfa': {'text': 're-checking the publish list', 'at': (NOW - timedelta(hours=2)).isoformat()},
                   'bravo': {'text': 'yesterday', 'at': (NOW - timedelta(hours=3)).isoformat()},
                   'echo': {'text': 'unreadable', 'at': 'noon'}}
        self.assertEqual(status_update.working(work, ledger, roster, NOW, link, 'alfa', current),
                         ['\U0001F7E5 A: re-checking the publish list', *expected[1:]])
        # S-SW-2: a hand-edited entry of the wrong shape falls through rather than stop the update.
        for entry in ({'text': 'naive', 'at': '2026-12-17T17:00:00'}, 'a bare string', {'at': NOW.isoformat()},
                      {'text': 5, 'at': NOW.isoformat()}):
            with self.subTest(entry=entry):
                self.assertEqual(status_update.working(work, ledger, roster, NOW, link, 'alfa', {'alfa': entry}),
                                 expected)

    def test_now_sets_and_clears_a_teammates_line(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        self.enterContext(patch.object(status_update.session_runtime, 'state_dir', return_value=folder))
        with patch('builtins.print'):
            status_update.teammate.set_now('alfa', '  prepping the  Prod deploy ', now=NOW)
            self.assertEqual(status_update.session_runtime.load_state('now.json'),
                             {'alfa': {'text': 'prepping the Prod deploy', 'at': NOW.isoformat()}})
            for text, clear in (('', False), (None, False), ('x', True)):
                with self.subTest(text=text, clear=clear), self.assertRaisesRegex(ValueError, 'one line'):
                    status_update.teammate.set_now('alfa', text, clear)
            status_update.teammate.set_now('alfa', None, True)
        self.assertEqual(status_update.session_runtime.load_state('now.json'), {})

    def test_times_written_for_user_are_12_hour(self):
        self.assertEqual([status_update.clock(datetime(2026, 12, 18, hour, minute).astimezone())
                          for hour, minute in ((17, 53), (0, 5), (12, 0), (9, 7))],
                         ['5:53 PM', '12:05 AM', '12:00 PM', '9:07 AM'])
        self.hourly.parts = lambda now: ([], [], [], now - timedelta(hours=1))
        self.hourly.team_lines = lambda now: []
        self.hourly.rollout_lines = lambda now: []
        self.hourly.rollout_state = lambda now: ([], {})
        since = status_update.clock(NOW - timedelta(hours=1))
        self.assertTrue(status_update.Hourly.draft(self.hourly, NOW).startswith(
            f'{status_update.OPENING} {status_update.clock(NOW)}.\n\nMerged and done since {since}:'))
        self.assertTrue(status_update.Hourly.summary(self.hourly, NOW).startswith(
            f'{status_update.OPENING} {status_update.clock(NOW)}: 0 merged or done since {since},'))

    def test_a_send_is_recorded_and_retried_once(self):
        self.assertEqual(self.send([0])[0], (True, 'sent to proxy at ' + f'{NOW.astimezone():%H:%M}'))
        self.assertEqual(status_update.last_sent(self.record), NOW)
        self.assertFalse(status_update.due(NOW + timedelta(minutes=44), self.record))
        self.assertTrue(status_update.due(NOW + timedelta(minutes=45), self.record))
        # The call check's log of sends sits beside the record, never in the real state folder (12-30 15:30: a test's
        # sends there made a real status read as altered).
        logged = json.loads(self.record.with_name(status_update.SENT_LOG).read_text(encoding='utf-8'))['sent']
        self.assertEqual([entry['at'] for entry in logged], [NOW.isoformat(timespec='seconds')])
        self.record.unlink()
        (ok, detail), sent = self.send([1, 0])
        self.assertTrue(ok and 'on the retry' in detail and len(sent) == 2)
        self.record.unlink()
        (ok, detail), sent = self.send([1, 1])
        self.assertEqual((ok, len(sent), self.record.exists()), (False, 2, False))
        self.assertIn('client shut down', detail)

    def test_a_flagged_draft_goes_out_as_the_summary_and_flagged_text_of_ones_own_is_refused(self):
        self.flagged.add(self.hourly.draft(NOW))
        (ok, detail), sent = self.send([0])
        self.assertEqual((ok, sent), (True, [self.hourly.summary(NOW)]))
        self.assertIn('the summary', detail)
        mine = f'{status_update.OPENING} 18:00. Mine.\n'
        self.flagged.add(mine)
        for text in (mine, 'An hourly without its opening.\n'):
            with self.subTest(text=text):
                (ok, detail), sent = self.send([0], text)
                self.assertEqual((ok, sent), (False, []))

    def test_the_to_do_repeats_no_item_the_user_received_unchanged(self):
        hourly = status_update.Hourly.__new__(status_update.Hourly)
        hourly.session, hourly.check, hourly.team_lines = 'p1', lambda text, **_: '', lambda now: []
        hourly.rollout_state = lambda now: (['verdict line'], {'9': ['verdict', 'healthy']})
        order = ['1. Decide', '   - Item 0: Approve run 1 (workers; P0): reply yes. Run 2 follows.', '   - Blocks: run 1',
                 '   - Item 2: Approve the test disable: reply yes.', '   - Blocks: the branch',
                 '2. Act at the PC', f'   - [PR 17809434 Title]({URL})', '   - 🟩 Item 1: Apply the role: one command.',
                 '   - Blocks: the deploy', '25 more items in the order.']

        def todo(draft):
            return draft.split('Your to-do:\n', 1)[1]

        def send(text=None):
            with patch.object(rollout, 'received') as received:
                self.assertTrue(hourly.send(NOW, text, send=lambda *args: result(0), sleep=lambda seconds: None)[0])
            return received
        hourly.parts = lambda now: ([], list(order), [], NOW)
        self.assertEqual(todo(hourly.draft(NOW)), '\n'.join([*order[:1], '   - Item 0: Approve run 1 (workers; P0): reply yes.',
                                                              *order[2:]]) + '\n')
        send().assert_called_once_with({'9': ['verdict', 'healthy']})
        self.assertEqual(todo(hourly.draft(NOW)), '- 3 unchanged in your order; next: Approve run 1 (workers; P0)\n'
                                                  '25 more items in the order.\n')
        send(f'{status_update.OPENING} 6:05 PM. A note.\n').assert_not_called()  # text of one's own carries no to-do
        self.assertEqual(len(status_update.received_todo(self.record)), 3)
        # Item 0 is done, so the rest move up a rank; one is edited and one is new.
        hourly.parts = lambda now: ([], ['1. Act at the PC', f'   - [PR 17809434 Title]({URL})',
                                         '   - 🟩 Item 0: Apply the role: one command.', '   - Blocks: the deploy',
                                         '2. Decide', '   - Item 1: Approve the test disable: reply yes, today.',
                                         '   - Blocks: the branch', '   - Item 2: Review the plan: reply ok.',
                                         '   - Blocks: the plan', '24 more items in the order.'], [], NOW)
        self.assertEqual(todo(hourly.draft(NOW)), '1. Decide\n   - Item 1: Approve the test disable: reply yes, today.\n'
                                                  '   - Blocks: the branch\n   - Item 2: Review the plan: reply ok.\n'
                                                  '   - Blocks: the plan\n'
                                                  '- 1 unchanged in your order; next: Apply the role\n'
                                                  '24 more items in the order.\n')
        self.assertEqual(status_update._todo_title(  # pylint: disable=protected-access
            ['   - Item 4: Review run 2. Then at 18:22 the proof of presence: done.']), 'Review run 2.')

    def test_the_tick_sends_only_when_due_and_not_at_eod(self):
        self.hourly.at_eod = lambda: False
        with patch.object(self.hourly, 'send', return_value=(True, 'sent to proxy at 18:00')) as send:
            self.assertEqual(work_monitor.hourly_lines(lambda: self.hourly, NOW),
                             ['hourly update: sent by the work monitor: sent to proxy at 18:00'])
            self.record.write_text(json.dumps({'sent': NOW.isoformat()}), encoding='utf-8')
            self.assertEqual(work_monitor.hourly_lines(lambda: self.hourly, NOW + timedelta(minutes=30)), [])
            self.hourly.at_eod = lambda: True
            self.assertEqual(work_monitor.hourly_lines(lambda: self.hourly, NOW + timedelta(hours=3)), [])
        self.assertEqual(send.call_count, 1)


class FocusTests(unittest.TestCase):
    """While the configured member is on the call, or the lead turns focus on, the statuses lead with its lines."""

    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        self.enterContext(patch.object(session_runtime, 'state_dir', return_value=folder))
        self.enterContext(patch.object(status_update, 'record_path', return_value=folder / 'hourly.json'))
        self.on_call = self.enterContext(patch.object(proxy_monitor, 'on_call', return_value=set()))
        self.enterContext(patch.object(proxy_monitor, 'read_roster', return_value={}))
        self.hourly = status_update.Hourly({'workLists': {str(folder / 'work.txt'): 'work'},
                                            'ai': {'statusFocus': {'command': ['$DEV/read.ps1', 'branches'],
                                                                   'member': 'papa'},
                                                   'team': {'papa': {'name': 'Papa'}}}}, SimpleNamespace(pr_link=link))
        self.hourly.check = lambda text, **_: 'flagged' if 'FLAG' in text else ''

    def test_focus_turns_on_with_the_member_on_the_call_or_the_leads_choice(self):
        self.assertIsNone(self.hourly.focused(NOW))
        self.on_call.return_value = {'L', 'P'}
        self.assertEqual(self.hourly.focused(NOW), 'P is on the call')
        self.on_call.return_value = set()
        with patch.dict(status_update.os.environ, {status_update.commands.SESSION_ENV: 'C1'}), \
                self.assertRaisesRegex(ValueError, 'only the lead'):
            status_update.focus(self.hourly, 'on', NOW, lead=lambda: 'L1')
        with patch.dict(status_update.os.environ, {status_update.commands.SESSION_ENV: 'L1'}), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(status_update.focus(self.hourly, 'on', NOW, lead=lambda: 'L1'), 0)
            status_update.focus(self.hourly, 'off', NOW, lead=lambda: 'L1')
        self.assertEqual(out.getvalue(), 'focus is on: the lead turned focus on\nfocus is off\n')
        self.hourly.focus = {}
        self.on_call.return_value = {'P'}
        self.assertIsNone(self.hourly.focused(NOW))

    def test_the_lines_are_linked_and_linted_and_a_failed_read_keeps_the_last_good_ones_for_an_hour(self):
        run = Mock(return_value=subprocess.CompletedProcess([], 0, '26-12-29-B landed 1 h 5 min ago.\n\n'
                                                                    'Oldest branch, PR 17809434: not landed.\nFLAG\n', ''))
        with patch.dict(status_update.os.environ, {'DEV': '/work'}):
            lines, keys = self.hourly.focus_lines(NOW, run)
        self.assertEqual(run.call_args.args[0], ['/work/read.ps1', 'branches'])
        good = ['26-12-29-B landed 1 h 5 min ago.', f'Oldest branch, PR [17809434]({URL}): not landed.']
        self.assertEqual(lines, [*good, '1 more focus lines fail the brief lint; the focus command prints them.'])
        self.assertEqual(keys[0], '26-12-29-B landed #.')  # the age counting up is never news
        run.return_value = subprocess.CompletedProcess([], 1, '', "The Pump branches can't be read: 401\n")
        self.assertEqual(self.hourly.focus_lines(NOW + timedelta(minutes=5), run)[0][:3], [
            *good, "The focus read failed just now (The Pump branches can't be read: 401); the lines above are from "
                   '5 min ago.'])
        self.assertEqual(self.hourly.focus_lines(NOW + timedelta(minutes=61), run)[0],
                         ["The focus lines can't be read: The Pump branches can't be read: 401"])
        run.side_effect = subprocess.TimeoutExpired('read.ps1', 300)
        self.assertTrue(self.hourly.focus_lines(NOW + timedelta(hours=2), run)[0][0].startswith(
            "The focus lines can't be read: Command"))

    def test_a_command_past_its_time_is_stopped_with_the_children_holding_its_output(self):
        child = ('import subprocess, sys, time; '
                 'subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]); time.sleep(60)')
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            status_update.run_bounded([sys.executable, '-c', child], 2)
        self.assertLess(time.monotonic() - started, 20)  # not the grandchild's 60 seconds
        self.assertEqual(status_update.run_bounded([sys.executable, '-c', 'print("ok")'], 30).stdout, 'ok\n')

    def test_a_focused_hourly_is_the_rollouts_then_the_focus_lines_and_records_them_as_received(self):
        self.on_call.return_value = {'P'}
        self.hourly.session, self.hourly.rollout_state = 'relay', lambda now: (['R'], {})
        self.hourly.focus_lines = lambda now: (['A', 'B'], ['a', 'b'])
        self.assertEqual(self.hourly.draft(NOW), f'{status_update.OPENING} {status_update.clock(NOW)}.\n\nR\n\nA\nB\n')
        with patch.object(status_update.app, 'github_command', return_value='github'):
            self.assertTrue(self.hourly.send(NOW, send=lambda *args: result(0))[0])
        self.assertEqual(status_update.received_todo(), set())  # no to-do went out
        self.hourly.focus_lines = lambda now: (['A', 'B2'], ['a', 'b2'])
        self.assertEqual(self.hourly.focus_news(NOW), (['B2'], ['a', 'b2']))
        self.on_call.return_value = set()
        self.assertEqual(self.hourly.focus_news(NOW), ([], None))


class TestTeamBrief(unittest.TestCase):
    def test_lint_flags_only_untracked_pr_asks(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        script, brief, state = (folder / name for name in ('guard.mjs', 'brief.md', 'state.md'))
        script.touch()
        state.write_text('## Review order\n0. Approve 10000001\nDone by Alfa: 10000002\n'
                         'Withdrawn: 10000003\n\n## Notes\nMentioned: 10000004\n', encoding='utf-8')
        brief.write_text(
            '- Approve PR 10000001.\n- Publish PR 10000002 and PR 10000003.\n'
            '- Abandon obsolete draft 10000004, since PR 10000006 already shipped.\n'
            '2. Publish the ready drafts:\n'
            '[PR 10000005 Alfa](https://example.com/pull/10000005)\n'
            '[PR 10000001 Beta](https://example.com/pull/10000001)\n'
            '- PR 10000007 merged and PR 10000008 completed.\n'
            '- I will publish PR 10000009 after the checks pass.\n'
            '- Could you decide whether to abandon PR 10000004?\n'
            '- Ask the reviewers to look at PR 10000010.\n',
            encoding='utf-8')
        config = {'ai': {'briefLint': str(script), 'teamTick': {'state': str(state)}}}
        output = io.StringIO()
        with patch.object(status_update.user, 'name', return_value='Alfa'), \
                patch.object(status_update.shutil, 'which', return_value='node'), \
                patch.object(status_update.subprocess, 'run', return_value=result(0)), redirect_stdout(output):
            code = cli._team_command(  # pylint: disable=protected-access
                config, ['status-update', 'lint', str(brief)], folder, None)
            self.assertEqual(code, 1)
        self.assertEqual(output.getvalue().splitlines(), [
            "PR 10000004 is asked of Alfa but isn't in the Review order; add it with `ai blocked add` first",
            "PR 10000005 is asked of Alfa but isn't in the Review order; add it with `ai blocked add` first",
            "PR 10000010 is asked of Alfa but isn't in the Review order; add it with `ai blocked add` first",
        ])

    def test_status_update_paths_block_untracked_asks_but_keep_context(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        state, script = folder / 'state.md', folder / 'guard.mjs'
        state.write_text('## Review order\n0. Publish PR 10000002\n', encoding='utf-8')
        script.touch()
        hourly = status_update.Hourly({'workLists': {str(folder / 'work.txt'): 'work'},
                                       'ai': {'teamTick': {'state': str(state)}, 'briefLint': str(script),
                                              'team': {'cloud': {'session': 'relay'}}}}, None)
        sender = Mock(return_value=result(0))
        opening = f'{status_update.OPENING} 6:00 PM.\n\n'
        brief = opening + 'Please approve PR 10000004 after PR 10000001 merges.'
        check = hourly.check
        hourly.check = lambda text, **options: check(text, run=Mock(return_value=result(0)), **options)
        live = ('100000001', 'Queue build 100000001', 'waiting for approval', 'key')
        with patch.object(status_update.shutil, 'which', return_value='node'), \
                patch.object(status_update, 'updates_path', return_value=folder / 'updates.jsonl'), \
                patch.object(status_update.session_runtime, 'load_state', return_value={}), \
                patch.object(rollout, 'lines', return_value=[live]), \
                patch.object(status_update.app, 'github_command', return_value='github'):
            ok, detail = hourly.send(NOW, brief, send=sender)
            self.assertFalse(ok)
            self.assertIn('PR 10000004 is asked', detail)
            self.assertNotIn('PR 10000001 is asked', detail)
            sender.assert_not_called()
            with redirect_stdout(io.StringIO()):
                self.assertEqual(status_update.update(lambda: hourly, 'PR 10000001 merged.', NOW), 0)
            self.assertEqual(hourly.rollout_lines(NOW), ['Queue build 100000001: waiting for approval'])
            draft = opening + 'Merged: PR 10000001.\n\nYour to-do:\n1. Publish PR 10000002.'
            hourly.draft = lambda now: draft
            self.assertTrue(hourly.send(NOW, send=sender, path=folder / 'sent.json')[0])
            sender.assert_called_once_with('github', 'relay', draft)

    def test_stdin_order_check_requires_readable_state_and_preserves_a_node_failure(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        script, state = folder / 'guard.mjs', folder / 'missing-state.md'
        script.touch()
        brief = b'Publish PR 10000004.'
        with patch.object(status_update.shutil, 'which', return_value='node'), \
                patch.object(status_update.subprocess, 'run', side_effect=[result(1), result(0)]) as run, \
                patch.object(terminal, 'emit_error') as error, patch.object(terminal, 'emit_ok') as ok:
            for expected in (1, 2):
                with patch.object(status_update.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(brief))):
                    self.assertEqual(status_update.lint(str(script), None, str(state)), expected)
                self.assertEqual(run.call_args.kwargs['input'], brief)
        ok.assert_not_called()
        error.assert_called_once()
        self.assertIn('missing-state.md', error.call_args.args[0])

    def test_automatic_hourly_keeps_the_full_draft_without_a_second_order_check(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        state, missing, script = (folder / name for name in ('state.md', 'missing-state.md', 'guard.mjs'))
        state.write_text('## Review order\n', encoding='utf-8')
        script.touch()
        hourly = status_update.Hourly({'workLists': {str(folder / 'work.txt'): 'work'},
                                       'ai': {'teamTick': {'state': str(state)}, 'briefLint': str(script),
                                              'team': {'cloud': {'session': 'relay'}}}},
                                      SimpleNamespace(pr_link=link))
        sender = Mock(return_value=result(0))
        hourly.team_lines = lambda now: []
        hourly.rollout_lines = lambda now: []
        hourly.rollout_state = lambda now: ([], {})
        self.enterContext(patch.object(status_update.session_runtime, 'state_dir', return_value=folder))
        check = hourly.check
        hourly.check = lambda text, **options: check(text, run=Mock(return_value=result(0)), **options)
        with patch.object(status_update.shutil, 'which', return_value='node'), \
                patch.object(status_update, 'merged_prs', return_value=[]), \
                patch.object(status_update, 'last_sent', return_value=None), \
                patch.object(status_update.app, 'github_command', return_value='github'), \
                patch.object(terminal, 'emit_warn') as warning:
            path = folder / 'sent.json'
            draft = f'{status_update.OPENING} 6:00 PM.\n\nWork in progress:\n- Publish PR 10000004 after review.\n'
            for order_file in (state, missing):
                with self.subTest(order_file), patch.object(hourly, 'state', order_file), \
                        patch.object(hourly, 'draft', return_value=draft):
                    sent, detail = hourly.send(NOW, send=sender, path=path)
                    self.assertTrue(sent, detail)
                    self.assertEqual(sender.call_args.args[2], draft)
            warning.assert_not_called()
            hourly.state = missing
            sent, detail = hourly.send(NOW, send=sender, path=path)
            self.assertTrue(sent, detail)
        self.assertIn('Review order unavailable', sender.call_args.args[2])
        self.assertNotIn('0 items on your to-do', sender.call_args.args[2])

    def test_the_lint_runs_on_the_brief_and_never_passes_when_it_cannot_run(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        script = folder / 'guard.mjs'
        script.write_text('', encoding='utf-8')
        reported = SimpleNamespace(emit_ok=self.enterContext(patch.object(terminal, 'emit_ok')),
                                   emit_error=self.enterContext(patch.object(terminal, 'emit_error')))
        self.enterContext(patch.object(status_update, 'expand_config_path', str))
        with patch.object(status_update.shutil, 'which', return_value='node'), \
                patch.object(status_update.subprocess, 'run', side_effect=[SimpleNamespace(returncode=1),
                                                                  SimpleNamespace(returncode=0)]) as run:
            self.assertEqual(status_update.lint(str(script), 'brief.md'), 1)
            reported.emit_ok.assert_not_called()
            self.assertEqual(status_update.lint(str(script), None), 0)
        self.assertEqual([call.args[0] for call in run.call_args_list],
                         [['node', str(script), 'brief.md'], ['node', str(script)]])
        reported.emit_ok.assert_called_once()
        for lint, node, why in ((None, 'node', 'ai.briefLint is not set'), (str(folder / 'gone.mjs'), 'node',
                                                                             'does not exist'),
                                (str(script), None, 'node is not on PATH')):
            with self.subTest(why), patch.object(status_update.shutil, 'which', return_value=node), \
                    patch.object(status_update.subprocess, 'run') as run:
                self.assertEqual(status_update.lint(lint, None), 2)
                run.assert_not_called()
                self.assertRegex(reported.emit_error.call_args.args[0], f"^can't run the brief lint: .*{why}")


if __name__ == '__main__':
    unittest.main()

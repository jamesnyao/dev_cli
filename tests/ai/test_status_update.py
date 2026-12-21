"""User's hourly update: what it drafts, and that it is always sent, recorded, or reported."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from dev_cli.ai import status_update
from dev_cli.ai import work_monitor
from dev_cli.core import terminal

NOW = datetime(2026, 12, 17, 18, 0, tzinfo=timezone.utc)
URL = 'https://dev.azure.com/o/p/_git/r/pullrequest/17809434'


def link(pr_id):
    return f'[PR {pr_id} Title]({URL})' if pr_id == '17809434' else None


def result(code):
    return subprocess.CompletedProcess([], code, '', 'client shut down' if code else '')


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
        self.hourly.check = lambda text: 'flagged' if text in self.flagged else ''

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
        hourly.state.write_text('## Review order\n', encoding='utf-8')
        hourly.work, hourly.ledger = folder / 'work.txt', folder / 'ledger.txt'
        self.enterContext(patch.object(status_update, 'merged_prs', return_value=[]))
        self.enterContext(patch.multiple(status_update.blocked, todo=lambda *args: ([], None),
                                         pr_reader=lambda dev: None, publish_hold=lambda *args: None,
                                         presence_reader=lambda *args: None))
        self.assertTrue(status_update.Hourly.draft(hourly, NOW).endswith(
            'P0 and P1 work:\n- P1 Lock Batch (Bravo): Draft passed review.\nTeam:\n'
            f'- P1 One name per service (Alfa): 9:20 PM User to A: approved with PR [17809434]({URL}).\n'))
        self.assertIn('2 P0 and P1 items in progress', status_update.Hourly.summary(hourly, NOW))
        self.assertEqual(status_update.ledger_items('# In Progress\n- (P0) Fix - id: f - owner: Alfa\n'
                                                  '  - Waiting on User since 2026-12-18 24:00\n', link),
                         ['- P0 Fix (Alfa): Waiting on User since 2026-12-18 24:00'])
        (folder / 'work.txt').write_text('# Work In Progress\n', encoding='utf-8')
        self.assertIn('P0 and P1 work:\n- none\nTeam:\n- P1 One name',
                      status_update.Hourly.draft(hourly, NOW))

    def test_times_written_for_user_are_12_hour(self):
        self.assertEqual([status_update.clock(datetime(2026, 12, 18, hour, minute).astimezone())
                          for hour, minute in ((17, 53), (0, 5), (12, 0), (9, 7))],
                         ['5:53 PM', '12:05 AM', '12:00 PM', '9:07 AM'])
        self.hourly.parts = lambda now: ([], [], [], now - timedelta(hours=1))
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


class TestTeamBrief(unittest.TestCase):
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

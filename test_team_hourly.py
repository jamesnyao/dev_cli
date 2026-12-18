"""James's hourly update: what it drafts, and that it is always sent, recorded, or reported."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import team_hourly
import team_tick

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
        self.enterContext(patch.object(team_hourly, 'record_path', return_value=self.record))
        self.enterContext(patch.object(team_hourly.app_bridge, 'github_command', return_value='github'))
        self.hourly = team_hourly.Hourly.__new__(team_hourly.Hourly)
        self.hourly.session = 'p1'
        self.hourly.draft = lambda now: f'{team_hourly.OPENING} 18:00.\nFull draft.\n'
        self.hourly.summary = lambda now: f'{team_hourly.OPENING} 18:00: short.\n'
        self.flagged = set()
        self.hourly.check = lambda text: 'flagged' if text in self.flagged else ''

    def send(self, codes, text=None):
        sent = []

        def send(github, session, body):
            sent.append(body)
            return result(codes[len(sent) - 1])
        return self.hourly.send(NOW, text, send=send, sleep=lambda seconds: None), sent

    def test_the_draft_keeps_the_first_sentence_of_each_entry_since_the_last_update_and_the_p0_to_p2_status(self):
        log = ('- 17:45 Shipped (A): logged at 14:45 by a clock running ahead.\n- 15:03 Ada: clock fixed.\n'
               '- 16:59 Shipped (A): too early.\n- 17:00 Shipped (A; x, y): PR 17809434 is live. Long detail.\n'
               '- 17:30 Ada: x\n')
        since = datetime(2026, 12, 17, 17, 0)
        self.assertEqual(team_hourly.shipped(log, since, link), [f'- Shipped (A; x, y): PR [17809434]({URL}) is live.'])
        work = ('# Work In Progress\n\n(0) Fix Mac - id: mac - owner: Alfa\n  - Found it.\n  - active\n\n'
                '(1) Lock Batch - id: batch - owner: Bravo\n  - waiting on James since 2026-12-17 15:03\n\n'
                '(3) Later - id: later - owner: Alfa\n  - active\n\n# Backlog\n(1) Not yet - id: no - owner: Alfa\n')
        self.assertEqual(team_hourly.work_items(work, link),
                         ['- P0 Fix Mac (Alfa): active; Found it.',
                          '- P1 Lock Batch (Bravo): waiting on James since 2026-12-17 15:03'])

    def test_a_send_is_recorded_and_retried_once(self):
        self.assertEqual(self.send([0])[0], (True, 'sent to proxy at ' + f'{NOW.astimezone():%H:%M}'))
        self.assertEqual(team_hourly.last_sent(self.record), NOW)
        self.assertFalse(team_hourly.due(NOW + timedelta(minutes=64), self.record))
        self.assertTrue(team_hourly.due(NOW + timedelta(minutes=65), self.record))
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
        mine = f'{team_hourly.OPENING} 18:00. Mine.\n'
        self.flagged.add(mine)
        for text in (mine, 'An hourly without its opening.\n'):
            with self.subTest(text=text):
                (ok, detail), sent = self.send([0], text)
                self.assertEqual((ok, sent), (False, []))

    def test_the_tick_sends_only_when_due_and_not_at_eod(self):
        self.hourly.at_eod = lambda: False
        with patch.object(self.hourly, 'send', return_value=(True, 'sent to proxy at 18:00')) as send:
            self.assertEqual(team_tick.hourly_lines(lambda: self.hourly, NOW),
                             ['hourly update: sent by the tick: sent to proxy at 18:00'])
            self.record.write_text(json.dumps({'sent': NOW.isoformat()}), encoding='utf-8')
            self.assertEqual(team_tick.hourly_lines(lambda: self.hourly, NOW + timedelta(minutes=30)), [])
            self.hourly.at_eod = lambda: True
            self.assertEqual(team_tick.hourly_lines(lambda: self.hourly, NOW + timedelta(hours=3)), [])
        self.assertEqual(send.call_count, 1)


if __name__ == '__main__':
    unittest.main()

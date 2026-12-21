"""Tests for the EOD report draft."""

from datetime import date
import io
from contextlib import redirect_stdout
from pathlib import Path
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import patch

from dev_cli.ai import summary_report

LOG = """# 2026-12-16 log

- 10:17 Resumed from EOD. State: running.
- 10:24 Decision (User): yes to the Windows Update policy.
- 10:31 Shipped: ExampleService is clean.
  Task 66319096 completed.
- 10:46 User closed the Copilot app.
- 11:00 Health (10:23-11:00): team 55%; Ada 98%.
- 12:39 Ada: pipeline can't apply the grants today.
- 12:40 Bea's sweep: three findings.
- 13:00 Team change (User): swap two names.
- 16:10 Health (16:06 stats): utilization 48% (ada 98%).
"""
STATE = """# Team state

## Review order

1. Publish 17886617.

## In progress

- Nothing.

## User's asks: done

- [done 15:50] Ada: review order.
"""
LEDGER = """# Team ledger

# Done
- (P2) Lean rules - id: rule-diet - owner: Ada
  - Status: cut.
  - Done 12-16 14:00 (Ada): first cut shipped.
- (P1) Keep awake - id: machine-awake - owner: Ada
  - Done 12-15 13:50 (Ada): before the first day.
"""
WORK = """# Work In Progress
2026-12-16 not done yet - id: open
# Work Done since > Last Connect 11-30
2026-12-16 Tests run on the new runner. Impact: 205/205 - id: runner
2026-12-14 Older work. - id: old
"""


class TestTeamReport(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / '2026-12-14-log.md').write_text('# old\n\n- 09:00 Shipped: before the last report.\n',
                                                    encoding='utf-8')
        (self.root / '2026-12-15.md').write_text('# report\n', encoding='utf-8')
        (self.root / '2026-12-15-log.md').write_text('# 2026-12-15 log\n\n- 22:00 Ada: late note.\n', encoding='utf-8')
        (self.root / '2026-12-16-log.md').write_text(LOG, encoding='utf-8')

    def test_logs_after_the_newest_report_are_sorted_verbatim_and_none_is_dropped(self):
        paths = summary_report.logs_since(self.root)
        self.assertEqual([path.name for path in paths], ['2026-12-16-log.md'])
        self.assertEqual([path.name for path in summary_report.logs_since(self.root, date(2026, 12, 15))],
                         ['2026-12-15-log.md', '2026-12-16-log.md'])
        text = summary_report.draft(paths, STATE, ['Ada', 'Bea', 'Cy'])
        self.assertTrue(text.startswith('# Team EOD report: 2026-12-16\n'))
        for section, lines in (
                ('## Shipped', ['- 10:31 Shipped: ExampleService is clean.\n  Task 66319096 completed.']),
                ('### Ada', ['- 12:39 Ada: pipeline can\'t apply the grants today.']),
                ('### Bea', ["- 12:40 Bea's sweep: three findings."]),
                ('### Cy', ['No entries.']),
                ('## Decisions and team changes (User)', ['- 10:24 Decision (User): yes to the Windows Update policy.',
                                                           '- 13:00 Team change (User): swap two names.']),
                ("### User's words", ['- 10:46 User closed the Copilot app.']),
                ('## Waiting on User', ['1. Publish 17886617.']),
                ("### User's asks: done", ['- [done 15:50] Ada: review order.']),
                ('## Orchestration health', ['Utilization: 11:00 55%, 16:10 48%.']),
                ('## Unsorted', ['- 10:17 Resumed from EOD. State: running.'])):
            with self.subTest(section=section):
                body = text.split(f'{section}\n\n', 1)[1].split('\n\n#', 1)[0]
                for line in lines:
                    self.assertIn(line, body)
        self.assertEqual(text.count('\n- 1'), 9)
        two_days = summary_report.draft(summary_report.logs_since(self.root, date(2026, 12, 15)), STATE, ['Ada'])
        self.assertIn('# Team EOD report: 2026-12-15 to 2026-12-16', two_days)
        self.assertIn('- 12-15 22:00 Ada: late note.', two_days)

    def test_the_draft_adds_done_lines_commits_and_metrics_from_its_first_day(self):
        (self.root / 'ledger.txt').write_text(LEDGER, encoding='utf-8')
        (self.root / 'work.txt').write_text(WORK, encoding='utf-8')
        done = summary_report.done_since({str(self.root / 'ledger.txt'): 'ledger', str(self.root / 'work.txt'): 'work'},
                                      '2026-12-16')
        self.assertEqual(done, ['- rule-diet: Done 12-16 14:00 (Ada): first cut shipped.',
                                '- 2026-12-16 Tests run on the new runner. Impact: 205/205 - id: runner'])

        def run(command, **_):
            if 'log' in command:
                return CompletedProcess(command, 0, stdout='a' * 40 + ' Add a thing\n', stderr='')
            return CompletedProcess(command, 0, stdout='git@github.com-exampleuser:owner/tool.git\n', stderr='')
        shipped = summary_report.commits(['repo'], '2026-12-16', run)
        self.assertEqual(shipped, [f"- tool [aaaaaaa](https://github.com/owner/tool/commit/{'a' * 40}) Add a thing"])
        text = summary_report.draft(summary_report.logs_since(self.root), STATE, ['Ada'], done, shipped, ['corrections 3'])
        for section, line in (('### Done in the work lists', done[1]), ('### Commits', shipped[0]),
                              ('### Metrics now', '- corrections 3')):
            with self.subTest(section=section):
                self.assertIn(line, text.split(f'{section}\n\n', 1)[1].split('\n\n#', 1)[0])

    def test_an_existing_draft_is_never_overwritten(self):
        options = {'logs': str(self.root), 'state': str(self.root / 'state.md')}
        (self.root / 'state.md').write_text(STATE, encoding='utf-8')
        out = self.root / 'draft.md'
        with patch.object(summary_report.teammate, 'members', return_value={'ada': {'name': 'Ada'}}), \
                patch.object(summary_report.teammate, 'roster', return_value=['ada']), redirect_stdout(io.StringIO()):
            self.assertEqual(summary_report.main({}, options, [], str, ['draft', '--out', str(out)]), 0)
            before = out.read_text(encoding='utf-8')
            self.assertEqual(summary_report.main({}, options, [], str, ['draft', '--out', str(out)]), 1)
        self.assertEqual(out.read_text(encoding='utf-8'), before)
        with self.assertRaisesRegex(ValueError, 'ai.teamReport'):
            summary_report.main({}, {'logs': str(self.root)}, [], str, ['draft'])
        with self.assertRaisesRegex(ValueError, 'ai.teamReport'):
            summary_report.main({}, {**options, 'repos': 'one'}, [], str, ['draft'])


if __name__ == '__main__':
    unittest.main()

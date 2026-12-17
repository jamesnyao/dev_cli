"""Tests for the EOD report draft."""

from datetime import date
import io
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import team_report

LOG = """# 2026-12-16 log

- 10:17 Resumed from EOD. State: running.
- 10:24 Decision (James): yes to the Windows Update policy.
- 10:31 Shipped: WinterChimes is clean.
  Task 66319096 completed.
- 10:46 James closed the Copilot app.
- 11:00 Health (10:23-11:00): team 55%; Ada 98%.
- 12:39 Ada: pipeline can't apply the grants today.
- 12:40 Bea's sweep: three findings.
- 13:00 Team change (James): swap two names.
- 16:10 Health (16:06 stats): utilization 48% (ada 98%).
"""
STATE = """# Team state

## Review order

1. Publish 17886617.

## In progress

- Nothing.

## James's asks: done

- [done 15:50] Ada: review order.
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
        paths = team_report.logs_since(self.root)
        self.assertEqual([path.name for path in paths], ['2026-12-16-log.md'])
        self.assertEqual([path.name for path in team_report.logs_since(self.root, date(2026, 12, 15))],
                         ['2026-12-15-log.md', '2026-12-16-log.md'])
        text = team_report.draft(paths, STATE, ['Ada', 'Bea', 'Cy'])
        self.assertTrue(text.startswith('# Team jamyao EOD report: 2026-12-16\n'))
        for section, lines in (
                ('## Shipped', ['- 10:31 Shipped: WinterChimes is clean.\n  Task 66319096 completed.']),
                ('### Ada', ['- 12:39 Ada: pipeline can\'t apply the grants today.']),
                ('### Bea', ["- 12:40 Bea's sweep: three findings."]),
                ('### Cy', ['No entries.']),
                ('## Decisions and team changes (James)', ['- 10:24 Decision (James): yes to the Windows Update policy.',
                                                           '- 13:00 Team change (James): swap two names.']),
                ("### James's words", ['- 10:46 James closed the Copilot app.']),
                ('## Waiting on James', ['1. Publish 17886617.']),
                ("### James's asks: done", ['- [done 15:50] Ada: review order.']),
                ('## Orchestration health', ['Utilization: 11:00 55%, 16:10 48%.']),
                ('## Unsorted', ['- 10:17 Resumed from EOD. State: running.'])):
            with self.subTest(section=section):
                body = text.split(f'{section}\n\n', 1)[1].split('\n\n#', 1)[0]
                for line in lines:
                    self.assertIn(line, body)
        self.assertEqual(text.count('\n- 1'), 9)
        two_days = team_report.draft(team_report.logs_since(self.root, date(2026, 12, 15)), STATE, ['Ada'])
        self.assertIn('# Team jamyao EOD report: 2026-12-15 to 2026-12-16', two_days)
        self.assertIn('- 12-15 22:00 Ada: late note.', two_days)

    def test_an_existing_draft_is_never_overwritten(self):
        options = {'logs': str(self.root), 'state': str(self.root / 'state.md')}
        (self.root / 'state.md').write_text(STATE, encoding='utf-8')
        out = self.root / 'draft.md'
        with patch.object(team_report.team, 'members', return_value={'ada': {'name': 'Ada'}}), \
                patch.object(team_report.team, 'roster', return_value=['ada']), redirect_stdout(io.StringIO()):
            self.assertEqual(team_report.main({}, options, [], str, ['--out', str(out)]), 0)
            before = out.read_text(encoding='utf-8')
            self.assertEqual(team_report.main({}, options, [], str, ['--out', str(out)]), 1)
        self.assertEqual(out.read_text(encoding='utf-8'), before)
        with self.assertRaisesRegex(ValueError, 'ai.teamReport'):
            team_report.main({}, {'logs': str(self.root)}, [], str, [])


if __name__ == '__main__':
    unittest.main()

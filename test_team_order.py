"""Tests for James's Review order in the team state file."""

from datetime import datetime
import io
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import team_order

STATE = """# Team state

## Review order

James's ranked queue: the top 1 to 3 at a time.

With James (sent 16:56):
0. READY: step 1 of the package.

1. Publish 0b 17886617 and solicit reviews.

Done by James: 17929381 published 15:45

Queued, in order:
2. Complete 17889772 (browser).
3. Abandon 17892069 (recommend yes).

Waiting on James's own action, not brought: JIT 17828260.

## In progress

- Nothing.
"""
HINT = 'set its Waiting on: James (or, while other work goes on, James waits: <PR> since <time>) or drop the item'


class TestTeamOrder(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.root / 'state.md'
        self.state.write_bytes(STATE.replace('\n', '\r\n').encode('utf-8'))

    def run_order(self, *arguments, statuses=None):
        dev = type('Dev', (), {})()

        def resolve(lookup):
            lookup.resolved_pr = {'status': (statuses or {}).get(lookup.id, 'active')}
            return True
        dev._resolve_pr_context = resolve  # pylint: disable=protected-access
        with redirect_stdout(io.StringIO()) as out:
            status = team_order.main({'state': str(self.state)}, {'work.txt': 'work'}, str, arguments, dev)
        return status, out.getvalue()

    def test_add_and_done_renumber_and_leave_every_other_line_as_written(self):
        self.assertEqual(self.run_order()[1].splitlines()[1], '1. Publish 0b 17886617 and solicit reviews.')
        self.run_order('add', 'Publish 17913646 (browser).', '--at', '2')
        self.run_order('add', 'Retire pipeline 137595.')
        with patch.object(team_order, 'datetime') as clock:
            clock.now.return_value = datetime(2026, 12, 16, 20, 5)
            self.run_order('done', '1')
        text = self.state.read_bytes().decode('utf-8')
        self.assertNotIn('\n', text.replace('\r\n', ''))
        text = text.replace('\r\n', '\n')
        self.assertEqual([line for line in text.splitlines() if line[:1].isdigit()], [
            '0. READY: step 1 of the package.', '1. Publish 17913646 (browser).', '2. Complete 17889772 (browser).',
            '3. Abandon 17892069 (recommend yes).', '4. Retire pipeline 137595.'])
        self.assertIn('Done by James: 17929381 published 15:45; 20:05 Publish 0b 17886617 and solicit reviews.\n',
                      text)
        for kept in ("James's ranked queue: the top 1 to 3 at a time.", 'With James (sent 16:56):',
                     'Queued, in order:', "Waiting on James's own action, not brought: JIT 17828260.",
                     '## In progress\n\n- Nothing.'):
            self.assertIn(kept, text)
        with self.assertRaisesRegex(ValueError, 'no item 9'):
            self.run_order('done', '9')

    def test_check_flags_a_missed_james_wait_and_an_item_whose_pr_closed(self):
        wips = [('missed', {'State': 'waiting', 'Waiting on': 'James since 2026-12-16 09:00'}, 'missed-text'),
                ('named', {'State': 'waiting', 'Waiting on': 'James since 2026-12-16 09:00'}, 'named-text'),
                ('not-brought', {'State': 'waiting', 'Waiting on': 'James since 2026-12-11 12:35'}, 'jit-text'),
                ('reviewers', {'State': 'waiting', 'Waiting on': 'reviewers since 2026-12-16 09:00'}, 'r-text')]
        links = {'missed-text': [('o', 'p', 'r', 17930125)], 'named-text': [('o', 'p', 'r', 17889772)],
                 'jit-text': [('o', 'p', 'r', 17828260)], 'r-text': [('o', 'p', 'r', 17000001)]}
        with patch.object(team_order.team_downtime, 'active_wips', return_value=wips), \
                patch.object(team_order.work_check, '_linked_prs', side_effect=lambda text: links[text]), \
                patch.object(team_order.work_check, 'configured', return_value={Path('work.txt'): 'work'}):
            status, out = self.run_order('check', statuses={17886617: 'completed', 17892069: None})
        self.assertEqual(status, 1)
        self.assertEqual(out.splitlines(), [
            "order: missed waits on James since 2026-12-16 09:00 but the Review order doesn't name it or its PRs "
            '(17930125)',
            'order: item 1 names PR 17886617, which is completed; move it to Done or drop it',
            'order: unknown: item 3 names PR 17892069, which could not be read',
            '3 findings'])

    def test_check_flags_an_item_whose_pr_belongs_to_a_wip_not_waiting_on_james(self):
        wips = [('gated', {'State': 'waiting', 'Waiting on': 'reviewers since 2026-12-16 09:00'}, 'gated-text'),
                ('nested', {'Owner': 'Bea', 'State': 'waiting'}, 'nested-text'),
                ('reviewing', {'State': 'review'}, 'review-text'),
                ('named', {'State': 'waiting', 'Waiting on': 'James since 2026-12-16 09:00'}, 'named-text')]
        links = {'gated-text': [('o', 'p', 'r', 17886617)], 'nested-text': [('o', 'p', 'r', 17889772)],
                 'review-text': [('o', 'p', 'r', 17892069)], 'named-text': [('o', 'p', 'r', 17892069)]}
        with patch.object(team_order.team_downtime, 'active_wips', return_value=wips[:3]), \
                patch.object(team_order.work_check, '_linked_prs', side_effect=lambda text: links[text]), \
                patch.object(team_order.work_check, 'configured', return_value={Path('work.txt'): 'work'}):
            status, out = self.run_order('check')
        self.assertEqual(status, 1)
        self.assertEqual(out.splitlines(), [
            'order: item 1 names PR 17886617, but gated is waiting on reviewers since 2026-12-16 09:00, not waiting '
            f'on James; {HINT}',
            f'order: item 3 names PR 17892069, but reviewing is in review, not waiting on James; {HINT}',
            '2 findings'])
        with patch.object(team_order.team_downtime, 'active_wips', return_value=wips), \
                patch.object(team_order.work_check, '_linked_prs', side_effect=lambda text: links[text]), \
                patch.object(team_order.work_check, 'configured', return_value={Path('work.txt'): 'work'}):
            self.assertNotIn('item 3', self.run_order('check')[1])


    def test_james_waits_on_an_active_wip_covers_its_named_prs_in_both_directions(self):
        waits = {'State': 'active', 'James waits': '17886617, 17930125 since 2026-12-16 09:00'}
        wips = [('big', waits, 'big-text')]
        links = {'big-text': [('o', 'p', 'r', 17886617), ('o', 'p', 'r', 17889772), ('o', 'p', 'r', 17930125)]}
        with patch.object(team_order.team_downtime, 'active_wips', return_value=wips), \
                patch.object(team_order.work_check, '_linked_prs', side_effect=lambda text: links[text]), \
                patch.object(team_order.work_check, 'configured', return_value={Path('work.txt'): 'work'}):
            out = self.run_order('check')[1].splitlines()
        self.assertEqual(out, ["order: big says James waits on 17930125 but the Review order doesn't name it",
                               f'order: item 2 names PR 17889772, but big is active, not waiting on James; {HINT}',
                               '2 findings'])

if __name__ == '__main__':
    unittest.main()

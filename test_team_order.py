"""Tests for James's Review order in the team state file."""

from datetime import datetime
import io
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import team_order

STATE = """# Team state

## Review order

James's ranked queue: the top 1 to 3 at a time.

With James (sent 16:56):
0. [PC] READY: step 1 of the package.

1. [browser] Publish 0b 17886617 and solicit reviews.

Done by James: 17929381 published 15:45

Queued, in order:
2. [browser] Complete 17889772.
3. [decide] Abandon 17892069 (recommend yes).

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

    def run_order(self, *arguments, statuses=None, merges=None):
        dev = type('Dev', (), {})()

        def resolve(lookup):
            status = (statuses or {}).get(lookup.id, 'active')
            lookup.resolved_pr = status and {'status': status, 'mergeStatus': (merges or {}).get(lookup.id, 'succeeded')}
            return True
        dev._resolve_pr_context = resolve  # pylint: disable=protected-access
        with redirect_stdout(io.StringIO()) as out:
            status = team_order.main({'state': str(self.state)}, {'work.txt': 'work'}, str, arguments, dev)
        return status, out.getvalue()

    def test_add_and_done_renumber_and_leave_every_other_line_as_written(self):
        self.assertEqual(self.run_order()[1].splitlines()[1], '1. [browser] Publish 0b 17886617 and solicit reviews.')
        self.run_order('add', 'Publish 17913646.', '--at', '2', '--where', 'browser', '--gate', 'publish')
        self.run_order('add', 'Retire pipeline 137595.', '--where', 'decide', '--gate', 'james-decision', '--why',
                       'its owner left', '--authority', 'preferences: retiring a pipeline is his call')
        with patch.object(team_order, 'datetime') as clock:
            clock.now.return_value = datetime(2026, 12, 16, 20, 5)
            self.run_order('done', '1')
        text = self.state.read_bytes().decode('utf-8')
        self.assertNotIn('\n', text.replace('\r\n', ''))
        text = text.replace('\r\n', '\n')
        self.assertEqual([line for line in text.splitlines() if line[:1].isdigit()], [
            '0. [PC] READY: step 1 of the package.', '1. [browser] Publish 17913646. (gate: publish)',
            '2. [browser] Complete 17889772.',
            '3. [decide] Abandon 17892069 (recommend yes).',
            '4. [decide] Retire pipeline 137595. (gate: james-decision: its owner left; authority: preferences: '
            'retiring a pipeline is his call)'])
        self.assertIn('Done by James: 17929381 published 15:45; 20:05 Publish 0b 17886617 and solicit reviews.\n',
                      text)
        for kept in ("James's ranked queue: the top 1 to 3 at a time.", 'With James (sent 16:56):',
                     'Queued, in order:', "Waiting on James's own action, not brought: JIT 17828260.",
                     '## In progress\n\n- Nothing.'):
            self.assertIn(kept, text)
        with self.assertRaisesRegex(ValueError, 'no item 9'):
            self.run_order('done', '9')

    def test_where_and_move_change_one_item_and_todo_groups_the_top_by_place(self):
        self.run_order('add', 'Approve PA-070; push 17871264.', '--where', 'pc', '--gate', 'push-to-published')
        self.run_order('where', '3', 'browser')
        self.run_order('move', '4', '--to', '1')
        text = self.state.read_bytes().decode('utf-8').replace('\r\n', '\n')
        self.assertIn('With James (sent 16:56):\n0. [PC] READY: step 1 of the package.\n\n'
                      '1. [PC] Approve PA-070; push 17871264. (gate: push-to-published)\n\nDone by James:', text)
        self.assertIn('Queued, in order:\n2. [browser] Publish 0b 17886617 and solicit reviews.\n'
                      '3. [browser] Complete 17889772.\n4. [browser] Abandon 17892069 (recommend yes).\n\n', text)
        dev = type('Dev', (), {})()
        dev.pr_link = lambda pr_id: None if pr_id == 17889772 else f'[PR {pr_id} T](https://x/{pr_id})'
        dev._resolve_pr_context = lambda lookup: None  # pylint: disable=protected-access
        with redirect_stdout(io.StringIO()) as out:
            status = team_order.main({'state': str(self.state)}, {}, str, ['todo'], dev)
        self.assertEqual(status, 0)
        self.assertEqual(out.getvalue().splitlines(), [
            "1. Act at the PC, in the lead's chat", '   - Item 0: READY: step 1 of the package.',
            '   - [PR 17871264 T](https://x/17871264)',
            '   - Item 1: Approve PA-070; push [17871264](https://x/17871264). (gate: push-to-published)',
            '2. Act in the browser', '   - [PR 17886617 T](https://x/17886617)',
            '   - Item 2: Publish 0b [17886617](https://x/17886617) and solicit reviews.',
            '2 more items in the order.'])
        lines, problems = team_order.todo(team_order._split(self.state.read_text(encoding='utf-8'))[1],
                                          dev.pr_link, top=4)
        self.assertEqual(lines[-2:], ['   - Item 3: Complete 17889772.', '1 more item in the order.'])
        self.assertEqual(problems, ['item 3: PR 17889772 could not be resolved'])
        with self.assertRaisesRegex(ValueError, 'no item 9'):
            self.run_order('move', '9', '--to', '0')
        self.run_order('add', 'Untagged.', '--gate', 'importance')
        self.assertIn('order: item 5 has no place; run ai team order where 5 pc|browser|decide',
                      self.run_order('check')[1].splitlines())

    def test_add_refuses_an_item_without_a_gate_and_lists_them(self):
        before = self.state.read_bytes()
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.run_order('add', 'Background James knew.', '--where', 'decide')[0], 2)
            self.assertEqual(self.run_order('add', 'Pick a tool.', '--gate', 'james-decision')[0], 2)
            self.assertEqual(self.run_order('add', 'Fix it.', '--gate', 'technical')[0], 2)
            self.assertEqual(self.run_order('add', 'Pick a tool.', '--gate', 'james-decision', '--why', 'it is big')[0],
                             2)
            self.assertEqual(self.run_order('add', 'Pick a tool.', '--gate', 'james-decision', '--why', 'it is big',
                                            '--authority', 'he would want to')[0], 2)
        self.assertEqual(self.state.read_bytes(), before)
        self.assertIn('  james-decision: a decision only James can make (--why and --authority)', err.getvalue())
        self.assertIn('--gate james-decision needs --why', err.getvalue())
        self.assertIn('--gate james-decision needs --authority', err.getvalue())
        self.assertEqual(self.run_order('add', 'Pick a tool.', '--gate', 'james-decision', '--why', 'it is big',
                                        '--authority', 'James, 15:04: "you pick the tool"')[0], 0)

    def test_drop_withdraws_an_item_to_its_own_line_and_check_no_longer_counts_it(self):
        with patch.object(team_order, 'datetime') as clock:
            clock.now.return_value = datetime(2026, 12, 17, 4, 5)
            self.run_order('drop', '1', '--reason', 'too thin for James')
            self.run_order('drop', '2', '--reason', 'superseded')
        text = self.state.read_bytes().decode('utf-8').replace('\r\n', '\n')
        self.assertIn('Queued, in order:\n1. [browser] Complete 17889772.\n\nWithdrawn: 04:05 Publish 0b 17886617 and '
                      'solicit reviews. (reason: too thin for James); 04:05 Abandon 17892069 (recommend yes). '
                      '(reason: superseded)\n\nWaiting on', text)
        with self.assertRaisesRegex(ValueError, 'drop needs a --reason'):
            self.run_order('drop', '1', '--reason', ' ')
        wips = [('gone', {'State': 'waiting', 'Waiting on': 'James since 2026-12-16 09:00'}, 'gone-text')]
        with patch.object(team_order.team_downtime, 'active_wips', return_value=wips), \
                patch.object(team_order.work_check, '_linked_prs', return_value=[('o', 'p', 'r', 17886617)]), \
                patch.object(team_order.work_check, 'configured', return_value={Path('work.txt'): 'work'}):
            self.assertIn("order: gone waits on James since 2026-12-16 09:00 but the Review order doesn't name it or "
                          'its PRs (17886617)', self.run_order('check')[1])

    def test_items_stay_numbered_from_0_so_dropping_the_top_and_adding_it_back_round_trips(self):
        before = self.run_order()[1]
        self.run_order('drop', '0', '--reason', 'resent')
        self.assertTrue(self.run_order()[1].startswith('0. [browser] Publish 0b 17886617'))
        self.run_order('add', 'READY: step 1 of the package.', '--at', '0', '--where', 'pc', '--gate', 'publish')
        self.assertEqual(self.run_order()[1], before.replace('package.', 'package. (gate: publish)', 1))

    def test_an_item_whose_pr_cant_be_merged_is_flagged_by_check_and_todo(self):
        merges = {17886617: 'conflicts', 17889772: 'rejectedByPolicy'}
        out = self.run_order('check', merges=merges)[1].splitlines()
        self.assertIn('order: item 1: PR 17886617 has merge conflicts', out)
        self.assertIn('order: item 2: PR 17889772 has merge status rejectedByPolicy', out)
        dev = type('Dev', (), {})()
        dev.pr_link = lambda pr_id: f'[PR {pr_id} T](https://x/{pr_id})'

        def resolve(lookup):
            lookup.resolved_pr = {'status': 'active', 'mergeStatus': merges.get(lookup.id, 'succeeded')}
        dev._resolve_pr_context = resolve  # pylint: disable=protected-access
        with redirect_stdout(io.StringIO()), patch('sys.stderr', new_callable=io.StringIO) as err:
            status = team_order.main({'state': str(self.state)}, {}, str, ['todo'], dev)
        self.assertEqual(status, 1)
        self.assertIn('item 1: PR 17886617 has merge conflicts', err.getvalue())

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

"""Tests for User's Review order in the team state file."""

from datetime import datetime
import io
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from dev_cli.ai import blocked
from dev_cli.dev import pr as dev_pr
from dev_cli.dev.pr import policies as pr_policies

STATE = """# Team state

## Review order

User's ranked queue: the top 1 to 3 at a time.

With User (sent 16:56):
0. [PC] READY: step 1 of the package. (blocks: step 2)

1. [browser] Publish 0b 17886617 and solicit reviews. (blocks: the 0b rollout)

Done by User: 17929381 published 15:45

Queued, in order:
2. [browser] Complete 17889772. (blocks: the next release)
3. [decide] Abandon 17892069 (recommend yes). (blocks: the replacement PR)

Waiting on User's own action, not brought: JIT 17828260.

## In progress

- Nothing.
"""
HINT = 'set its Waiting on: User (or, while other work goes on, User waits: <PR> since <time>) or drop the item'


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
        dev.resolve_pr_context = resolve  # pylint: disable=protected-access
        with redirect_stdout(io.StringIO()) as out:
            status = blocked.main({'state': str(self.state)}, {'work.txt': 'work'}, str, arguments, dev)
        return status, out.getvalue()

    def test_add_and_done_renumber_and_leave_every_other_line_as_written(self):
        self.assertEqual(self.run_order()[1].splitlines()[1], '1. [browser] Publish 0b 17886617 and solicit reviews. (blocks: the 0b rollout)')
        self.run_order('add', 'Publish 17913646.', '--at', '2', '--where', 'browser', '--gate', 'publish', '--blocks',
                       'the insights rollout')
        self.run_order('add', 'Retire pipeline 137595.', '--where', 'decide', '--gate', 'user-decision', '--why',
                       'its owner left', '--authority', 'preferences: retiring a pipeline is his call', '--blocks',
                       'the pipeline cleanup')
        with patch.object(blocked, 'datetime') as clock:
            clock.now.return_value = datetime(2026, 12, 16, 20, 5)
            self.run_order('done', '1')
        text = self.state.read_bytes().decode('utf-8')
        self.assertNotIn('\n', text.replace('\r\n', ''))
        text = text.replace('\r\n', '\n')
        self.assertEqual([line for line in text.splitlines() if line[:1].isdigit()], [
            '0. [PC] READY: step 1 of the package. (blocks: step 2)',
            '1. [browser] Publish 17913646. (gate: publish) (blocks: the insights rollout)',
            '2. [browser] Complete 17889772. (blocks: the next release)',
            '3. [decide] Abandon 17892069 (recommend yes). (blocks: the replacement PR)',
            '4. [decide] Retire pipeline 137595. (gate: user-decision: its owner left; authority: preferences: '
            'retiring a pipeline is his call) (blocks: the pipeline cleanup)'])
        self.assertIn('Done by User: 17929381 published 15:45; 20:05 Publish 0b 17886617 and solicit reviews. '
                      '(blocks: the 0b rollout)\n',
                      text)
        for kept in ("User's ranked queue: the top 1 to 3 at a time.", 'With User (sent 16:56):',
                     'Queued, in order:', "Waiting on User's own action, not brought: JIT 17828260.",
                     '## In progress\n\n- Nothing.'):
            self.assertIn(kept, text)
        with self.assertRaisesRegex(ValueError, 'no item 9'):
            self.run_order('done', '9')

    def test_where_and_move_change_one_item_and_todo_groups_the_top_by_place(self):
        self.run_order('add', 'Approve PA-070; push 17871264.', '--where', 'pc', '--gate', 'push-to-published',
                       '--blocks', 'the PA-070 rollout')
        self.run_order('where', '3', 'browser')
        self.run_order('move', '4', '--to', '1')
        text = self.state.read_bytes().decode('utf-8').replace('\r\n', '\n')
        self.assertIn('With User (sent 16:56):\n0. [PC] READY: step 1 of the package. (blocks: step 2)\n\n'
                      '1. [PC] Approve PA-070; push 17871264. (gate: push-to-published) (blocks: the PA-070 '
                      'rollout)\n\nDone by User:', text)
        self.assertIn('Queued, in order:\n2. [browser] Publish 0b 17886617 and solicit reviews. (blocks: the 0b '
                      'rollout)\n3. [browser] Complete 17889772. (blocks: the next release)\n4. [browser] Abandon '
                      '17892069 (recommend yes). (blocks: the replacement PR)\n\n', text)
        dev = type('Dev', (), {})()
        dev.pr_link = lambda pr_id: None if pr_id == 17889772 else f'[PR {pr_id} T](https://x/{pr_id})'
        dev.resolve_pr_context = lambda lookup: None  # pylint: disable=protected-access
        with redirect_stdout(io.StringIO()) as out, \
                patch.object(blocked, 'publish_hold', return_value=lambda pr_id: None), \
                patch.object(blocked, 'presence_reader', return_value=lambda pr_id: None):
            status = blocked.main({'state': str(self.state)}, {}, str, ['todo'], dev)
        self.assertEqual(status, 0)
        self.assertEqual(out.getvalue().splitlines(), [
            "1. Act at the PC, in the lead's chat", '   - Item 0: READY: step 1 of the package.', '   - Blocks: step 2',
            '   - [PR 17871264 T](https://x/17871264)',
            '   - Item 1: Approve PA-070; push [17871264](https://x/17871264). (gate: push-to-published)',
            '   - Blocks: the PA-070 rollout',
            '2. Act in the browser', '   - [PR 17886617 T](https://x/17886617)',
            '   - Item 2: Publish 0b [17886617](https://x/17886617) and solicit reviews.', '   - Blocks: the 0b rollout',
            '2 more items in the order.'])
        lines, problems = blocked.todo(blocked.split_section(self.state.read_text(encoding='utf-8'))[1],
                                          dev.pr_link, top=4)
        self.assertEqual(lines[-3:], ['   - Item 3: Complete 17889772.', '   - Blocks: the next release',
                                      '1 more item in the order.'])
        self.assertEqual(problems, ['item 3: PR 17889772 could not be resolved'])
        with self.assertRaisesRegex(ValueError, 'no item 9'):
            self.run_order('move', '9', '--to', '0')
        self.run_order('add', 'Untagged.', '--gate', 'importance', '--blocks', 'the next plan')
        self.assertIn('order: item 5 has no place; run ai blocked where 5 pc|browser|decide',
                      self.run_order('check')[1].splitlines())

    def test_the_to_do_hands_over_three_prs_at_a_time_and_holds_an_item_naming_more(self):
        self.run_order('add', 'Publish 17900001 and 17900002.', '--at', '0', '--where', 'browser', '--gate',
                       'publish', '--blocks', 'the rollout')
        self.run_order('add', 'Publish 17900003, 17900004, 17900005 and 17900006.', '--at', '1', '--where',
                       'browser', '--gate', 'publish', '--blocks', 'the rollout')
        section = blocked.split_section(self.state.read_text(encoding='utf-8'))[1]
        lines, problems = blocked.todo(section, lambda pr_id: f'[PR {pr_id} T](https://x/{pr_id})', top=5)
        shown = '\n'.join(lines)
        for pr_id in ('17900001', '17900002', '17886617'):
            self.assertIn(f'[PR {pr_id} T]', shown)
        self.assertNotIn('17889772', shown)
        self.assertEqual(len(problems), 1)
        self.assertRegex(problems[0], r'^item 1 held: it names 4 PRs, more than the 3 .* takes at a time; split it$')

    def test_an_item_naming_one_teammate_starts_with_her_marker_and_others_with_none(self):
        roster = {'alfa': {'color': '\U0001F7E5'}, 'bravo': {'name': 'Bee', 'color': '\U0001F7E6'}, 'charlie': {}}
        marks = blocked.markers(roster)
        self.assertEqual(marks, {'Alfa': '\U0001F7E5', 'Bee': '\U0001F7E6'})
        self.assertEqual([blocked.owner_marker(text, marks) for text in
                          ('Publish 17913646 (P2, Alfa).', 'Alfa and Bee both.', 'Alfalfa only.', 'No owner.')],
                         ['\U0001F7E5 ', '', '', ''])
        self.run_order('add', 'Publish 17913646 (P2, Bee).', '--where', 'browser', '--gate', 'publish', '--blocks',
                       "Alfa's deploy")
        with redirect_stdout(io.StringIO()) as out:
            blocked.main({'state': str(self.state)}, {}, str, ['list'], None, roster)
        self.assertIn("4. \U0001F7E6 [browser] Publish 17913646 (P2, Bee). (gate: publish) (blocks: Alfa's deploy)",
                      out.getvalue().splitlines())
        section = blocked.split_section(self.state.read_text(encoding='utf-8'))[1]  # pylint: disable=protected-access
        with patch.object(blocked, 'BATCH', 4):  # the marked item is the fourth PR
            lines, _ = blocked.todo(section, lambda pr_id: None, top=5, marks=marks)
        self.assertIn('   - \U0001F7E6 Item 4: Publish 17913646 (P2, Bee). (gate: publish)', lines)

    def test_add_refuses_an_item_without_a_gate_and_lists_them(self):
        before = self.state.read_bytes()
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.run_order('add', 'Background User knew.', '--where', 'decide')[0], 2)
            self.assertEqual(self.run_order('add', 'Pick a tool.', '--gate', 'user-decision')[0], 2)
            self.assertEqual(self.run_order('add', 'Fix it.', '--gate', 'technical')[0], 2)
            self.assertEqual(self.run_order('add', 'Pick a tool.', '--gate', 'user-decision', '--why', 'it is big')[0],
                             2)
            self.assertEqual(self.run_order('add', 'Pick a tool.', '--gate', 'user-decision', '--why', 'it is big',
                                            '--authority', 'he would want to')[0], 2)
        self.assertEqual(self.state.read_bytes(), before)
        self.assertIn('  user-decision: a decision only User can make (--why and --authority)', err.getvalue())
        self.assertIn('--gate user-decision needs --why', err.getvalue())
        self.assertIn('--gate user-decision needs --authority', err.getvalue())
        self.assertEqual(self.run_order('add', 'Pick a tool.', '--gate', 'user-decision', '--why', 'it is big',
                                        '--authority', 'User, 15:04: "you pick the tool"', '--blocks', 'the build')[0],
                         0)

    def test_add_or_blocks_refuses_an_item_that_names_no_step_it_blocks(self):
        before = self.state.read_bytes()
        with redirect_stderr(io.StringIO()) as err:
            for blocks in ([], ['--blocks', ' ']):
                self.assertEqual(self.run_order('add', 'Confirm the SDK terms.', '--where', 'decide', '--gate',
                                                'importance', *blocks)[0], 2)
            self.assertEqual(self.run_order('blocks', '0', ' ')[0], 2)
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual(err.getvalue().count("ai blocked add: name the current step that can't move without User"),
                         2)
        self.assertIn("ai blocked blocks: name the current step that can't move without User", err.getvalue())

    def test_todo_links_a_pr_its_step_names_without_counting_it(self):
        self.run_order('blocks', '0', 'merging 17900001 and 17900002')
        self.run_order('blocks', '1', 'the 17889191 rollout')
        held = []
        lines, problems = blocked.todo(blocked.split_section(self.state.read_text(encoding='utf-8'))[1],
                                       lambda pr_id: f'[PR {pr_id} T](https://x/{pr_id})', top=2,
                                       hold=lambda pr_id: held.append(pr_id))
        self.assertEqual((problems, held), ([], [17886617]))
        self.assertEqual(lines, [
            "1. Act at the PC, in the lead's chat", '   - Item 0: READY: step 1 of the package.',
            '   - Blocks: merging [17900001](https://x/17900001) and [17900002](https://x/17900002)',
            '2. Act in the browser', '   - [PR 17886617 T](https://x/17886617)',
            '   - Item 1: Publish 0b [17886617](https://x/17886617) and solicit reviews.',
            '   - Blocks: the [17889191](https://x/17889191) rollout', '2 more items in the order.'])

    def test_check_flags_an_item_that_names_no_step_it_blocks_until_one_is_recorded(self):
        self.state.write_bytes(self.state.read_bytes().replace(b' (blocks: the next release)', b''))
        self.assertEqual(self.run_order('check'), (1, 'order: item 2 names no step it blocks; run ai blocked blocks 2 '
                                                      '"<the step that can\'t move without User>" or drop it\n'
                                                      '1 finding\n'))
        self.run_order('blocks', '2', 'the next release')
        self.run_order('blocks', '2', 'the 2.1 release')
        self.assertEqual(self.run_order('check'), (0, '0 findings\n'))
        self.assertIn('2. [browser] Complete 17889772. (blocks: the 2.1 release)', self.run_order()[1].splitlines())

    def test_drop_withdraws_an_item_to_its_own_line_and_check_no_longer_counts_it(self):
        with patch.object(blocked, 'datetime') as clock:
            clock.now.return_value = datetime(2026, 12, 17, 4, 5)
            self.run_order('drop', '1', '--reason', 'too thin for User')
            self.run_order('drop', '2', '--reason', 'superseded')
        text = self.state.read_bytes().decode('utf-8').replace('\r\n', '\n')
        self.assertIn('Queued, in order:\n1. [browser] Complete 17889772. (blocks: the next release)\n\nWithdrawn: '
                      '04:05 Publish 0b 17886617 and solicit reviews. (blocks: the 0b rollout) (reason: too thin for '
                      'User); 04:05 Abandon 17892069 (recommend yes). (blocks: the replacement PR) (reason: '
                      'superseded)\n\nWaiting on', text)
        with self.assertRaisesRegex(ValueError, 'drop needs a --reason'):
            self.run_order('drop', '1', '--reason', ' ')
        wips = [('gone', {'State': 'waiting', 'Waiting on': 'User since 2026-12-16 09:00'}, 'gone-text')]
        with patch.object(blocked.stats_downtime, 'active_wips', return_value=wips), \
                patch.object(blocked.dev_work, 'linked_prs', return_value=[('o', 'p', 'r', 17886617)]), \
                patch.object(blocked.dev_work, 'configured', return_value={Path('work.txt'): 'work'}):
            self.assertIn("order: gone waits on User since 2026-12-16 09:00 but the Review order doesn't name it or "
                          'its PRs (17886617)', self.run_order('check')[1])

    def test_items_stay_numbered_from_0_so_dropping_the_top_and_adding_it_back_round_trips(self):
        before = self.run_order()[1]
        self.run_order('drop', '0', '--reason', 'resent')
        self.assertTrue(self.run_order()[1].startswith('0. [browser] Publish 0b 17886617'))
        self.run_order('add', 'READY: step 1 of the package.', '--at', '0', '--where', 'pc', '--gate', 'publish',
                       '--blocks', 'step 2')
        self.assertEqual(self.run_order()[1], before.replace('package.', 'package. (gate: publish)', 1))

    def test_a_conflicted_pr_holds_its_item_even_a_push_and_check_flags_any_pr_that_cant_be_merged(self):
        merges = {17886617: 'conflicts', 17889772: 'rejectedByPolicy'}
        out = self.run_order('check', merges=merges)[1].splitlines()
        self.assertIn('order: item 1: PR 17886617 has merge conflicts', out)
        self.assertIn('order: item 2: PR 17889772 has merge status rejectedByPolicy', out)
        dev = type('Dev', (), {})()
        dev.pr_link = lambda pr_id: f'[PR {pr_id} T](https://x/{pr_id})'

        def resolve(lookup):
            lookup.resolved_pr = {'status': 'active', 'mergeStatus': merges.get(lookup.id, 'succeeded')}
        dev.resolve_pr_context = resolve  # pylint: disable=protected-access
        with redirect_stdout(io.StringIO()) as out, patch('sys.stderr', new_callable=io.StringIO) as err:
            status = blocked.main({'state': str(self.state)}, {}, str, ['todo'], dev)
        self.assertEqual(status, 1)
        self.assertIn('item 1 held: PR 17886617 has merge conflicts', err.getvalue())
        self.assertNotIn('17886617', out.getvalue())
        self.assertIn('item 2: PR 17889772 has merge status rejectedByPolicy', err.getvalue())
        self.run_order('add', 'Push the conflict fix to 17886617.', '--at', '0', '--where', 'pc', '--gate',
                       'push-to-published', '--blocks', 'the 0b rollout')
        self.run_order('add', 'Push the policy fix to 17889772.', '--at', '1', '--where', 'pc', '--gate',
                       'push-to-published', '--blocks', 'the next release')
        with redirect_stdout(io.StringIO()) as out, patch('sys.stderr', new_callable=io.StringIO) as err:
            blocked.main({'state': str(self.state)}, {}, str, ['todo', '--top', '1'], dev)
        self.assertIn('Item 1: Push the policy fix to [17889772]', out.getvalue())
        self.assertEqual(err.getvalue().splitlines(), ['ai blocked todo: item 0 held: PR 17886617 has merge conflicts'])

    def test_check_flags_a_missed_user_wait_and_an_item_whose_pr_closed(self):
        wips = [('missed', {'State': 'waiting', 'Waiting on': 'User since 2026-12-16 09:00'}, 'missed-text'),
                ('named', {'State': 'waiting', 'Waiting on': 'User since 2026-12-16 09:00'}, 'named-text'),
                ('not-brought', {'State': 'waiting', 'Waiting on': 'User since 2026-12-11 12:35'}, 'jit-text'),
                ('reviewers', {'State': 'waiting', 'Waiting on': 'reviewers since 2026-12-16 09:00'}, 'r-text')]
        links = {'missed-text': [('o', 'p', 'r', 17930125)], 'named-text': [('o', 'p', 'r', 17889772)],
                 'jit-text': [('o', 'p', 'r', 17828260)], 'r-text': [('o', 'p', 'r', 17000001)]}
        with patch.object(blocked.stats_downtime, 'active_wips', return_value=wips), \
                patch.object(blocked.dev_work, 'linked_prs', side_effect=lambda text: links[text]), \
                patch.object(blocked.dev_work, 'configured', return_value={Path('work.txt'): 'work'}):
            status, out = self.run_order('check', statuses={17886617: 'completed', 17892069: None})
        self.assertEqual(status, 1)
        self.assertEqual(out.splitlines(), [
            "order: missed waits on User since 2026-12-16 09:00 but the Review order doesn't name it or its PRs "
            '(17930125)',
            'order: item 1 names PR 17886617, which is completed; move it to Done or drop it',
            'order: unknown: item 3 names PR 17892069, which could not be read',
            '3 findings'])

    def test_check_flags_an_item_whose_pr_belongs_to_a_wip_not_waiting_on_user(self):
        wips = [('gated', {'State': 'waiting', 'Waiting on': 'reviewers since 2026-12-16 09:00'}, 'gated-text'),
                ('nested', {'Owner': 'Bea', 'State': 'waiting'}, 'nested-text'),
                ('reviewing', {'State': 'review'}, 'review-text'),
                ('named', {'State': 'waiting', 'Waiting on': 'User since 2026-12-16 09:00'}, 'named-text')]
        links = {'gated-text': [('o', 'p', 'r', 17886617)], 'nested-text': [('o', 'p', 'r', 17889772)],
                 'review-text': [('o', 'p', 'r', 17892069)], 'named-text': [('o', 'p', 'r', 17892069)]}
        with patch.object(blocked.stats_downtime, 'active_wips', return_value=wips[:3]), \
                patch.object(blocked.dev_work, 'linked_prs', side_effect=lambda text: links[text]), \
                patch.object(blocked.dev_work, 'configured', return_value={Path('work.txt'): 'work'}):
            status, out = self.run_order('check')
        self.assertEqual(status, 1)
        self.assertEqual(out.splitlines(), [
            'order: item 1 names PR 17886617, but gated is waiting on reviewers since 2026-12-16 09:00, not waiting '
            f'on User; {HINT}',
            f'order: item 3 names PR 17892069, but reviewing is in review, not waiting on User; {HINT}',
            '2 findings'])
        with patch.object(blocked.stats_downtime, 'active_wips', return_value=wips), \
                patch.object(blocked.dev_work, 'linked_prs', side_effect=lambda text: links[text]), \
                patch.object(blocked.dev_work, 'configured', return_value={Path('work.txt'): 'work'}):
            self.assertNotIn('item 3', self.run_order('check')[1])


    def test_a_parents_user_waits_covers_the_pr_of_a_milestone_kept_in_its_folder(self):
        # 12-22 14:51: mac-prefetch (no header, in mac-local-fallback's folder) read "active, not waiting on James"
        # though its parent said "James waits: 17961217, 17982647".
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / 'wip' / 'fallback').mkdir(parents=True)

        def links(*prs):
            return '### Work items and PRs\n\n' + ''.join(f'- https://dev.azure.com/o/p/_git/r/pullrequest/{pr}\n'
                                                          for pr in prs)

        def parent(waits):
            (root / 'wip' / 'wip-fallback.md').write_text(
                '# Fallback\n\n## Work tracking\n\n- Priority: P0\n- Owner: Cy\n- State: active\n- Impact: unproven\n'
                f'- User waits: {waits} since 2026-12-22 12:30\n\n## Tracking\n\n{links(17961217)}', encoding='utf-8')
        (root / 'wip' / 'fallback' / 'wip-prefetch.md').write_text(f'# Prefetch\n\n{links(17982647)}',
                                                                   encoding='utf-8')
        self.run_order('add', 'Publish 17982647.', '--where', 'browser', '--gate', 'publish', '--blocks', 'the arm')
        with patch.object(blocked.dev_work, 'configured', return_value={root / 'work.txt': 'work'}):
            parent('17961217, 17982647')
            self.assertNotIn('17982647, but', self.run_order('check')[1])
            parent('17961217')
            self.assertIn('order: item 4 names PR 17982647, but prefetch is active, not waiting on User',
                          self.run_order('check')[1])

    def test_user_waits_on_an_active_wip_covers_its_named_prs_in_both_directions(self):
        waits = {'State': 'active', 'User waits': '17886617, 17930125 since 2026-12-16 09:00'}
        wips = [('big', waits, 'big-text')]
        links = {'big-text': [('o', 'p', 'r', 17886617), ('o', 'p', 'r', 17889772), ('o', 'p', 'r', 17930125)]}
        with patch.object(blocked.stats_downtime, 'active_wips', return_value=wips), \
                patch.object(blocked.dev_work, 'linked_prs', side_effect=lambda text: links[text]), \
                patch.object(blocked.dev_work, 'configured', return_value={Path('work.txt'): 'work'}):
            out = self.run_order('check')[1].splitlines()
        self.assertEqual(out, ["order: big says User waits on 17930125 but the Review order doesn't name it",
                               f'order: item 2 names PR 17889772, but big is active, not waiting on User; {HINT}',
                               '2 findings'])


def _build(name, status='approved', expired=False, not_current=False, build=168111380):
    return {'status': status, 'context': {'buildId': build, 'isExpired': expired, 'buildIsNotCurrent': not_current},
            'configuration': {'isBlocking': True, 'type': {'displayName': 'Build'},
                              'settings': {'displayName': name, 'validDuration': 720, 'queueOnSourceUpdateOnly': True}}}


def _read(head, merge='succeeded', draft=True, checks=None):
    """team_downtime.read_pr's (pr, iterations, threads, evaluations) for a PR at `head`."""
    pr = {'status': 'active', 'isDraft': draft, 'mergeStatus': merge,
          'lastMergeSourceCommit': {'commitId': head.ljust(40, '0')}}
    return pr, [], [], [_build('pr_checks')] if checks is None else checks


HEAD = 'd1a039de69518be8de9721bec97584b411ddab1d'


def _presence(status, commit=HEAD):
    return {'status': status, 'context': {'evaluatedSourceCommit': commit},
            'configuration': {'isBlocking': True, 'type': {'displayName': 'Proof Of Presence'}}}


class TestPublishGate(unittest.TestCase):
    """`todo` shows a publish item only once its PR is ready, replaying R's 12-17 evidence rows."""

    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'state.md'

    def todo(self, order, top, wips=None, reads=None, policies=None):
        """(exit status, stdout lines, stderr lines) of `todo --top top` over `order`, with `wips` (PR ID to its
        WIP's text) as the active WIPs, `reads` (PR ID to read_pr's result, or the error it raises), and `policies`
        (PR ID to its raw policy evaluations, or the error reading them raises; none by default)."""
        wips, reads, policies = wips or {}, reads or {}, policies or {}
        self.state.write_text('# Team state\n\n## Review order\n\n'
                              + ''.join(f'{number}. {text}\n' for number, text in enumerate(order)), encoding='utf-8')
        dev = type('Dev', (), {})()
        dev.pr_link = lambda pr_id: f'[PR {pr_id} T](https://x/{pr_id})'

        def resolve(lookup):
            lookup.resolved_pr = {'status': 'active', 'mergeStatus': 'succeeded', 'repository': {'project': {'id': 'p'}},
                                  'lastMergeSourceCommit': {'commitId': HEAD},
                                  'url': f'https://dev.azure.com/o/p/_apis/git/repositories/r/pullRequests/{lookup.id}'}
        dev.resolve_pr_context = resolve  # pylint: disable=protected-access

        def evaluations(org, project, pr_id):
            self.assertEqual((org, project), ('o', 'p'))
            if isinstance(policies.get(pr_id), Exception):
                raise policies[pr_id]
            return policies.get(pr_id, [])
        dev.pr_presence = dev_pr.pr_presence  # pylint: disable=protected-access
        self.enterContext(patch.object(pr_policies, 'fetch_pr_policy_evaluations', side_effect=evaluations))

        def read(_dev, *link):
            if isinstance(reads[link[3]], Exception):
                raise reads[link[3]]
            return reads[link[3]]
        rows = [(f'wip-{pr_id}', {'State': 'waiting', 'Waiting on': 'User since 2026-12-17 12:00'}, text)
                for pr_id, text in wips.items()]
        owner = {text: pr_id for pr_id, text in wips.items()}
        with patch.object(blocked.stats_downtime, 'active_wips', return_value=rows), \
                patch.object(blocked.dev_work, 'linked_prs',
                             side_effect=lambda text: [('o', 'p', 'r', owner[text])]), \
                patch.object(blocked.stats_downtime, 'read_pr', side_effect=read), \
                patch.object(blocked.dev_work, 'configured', return_value={Path('work.txt'): 'work'}), \
                redirect_stdout(io.StringIO()) as out, patch('sys.stderr', new_callable=io.StringIO) as err:
            status = blocked.main({'state': str(self.state)}, {'work.txt': 'work'}, str,
                                     ['todo', '--top', str(top)], dev)
        return status, out.getvalue().splitlines(), err.getvalue().splitlines()

    def test_a_conflict_or_a_changed_head_holds_the_item_and_a_ready_one_takes_its_slot(self):
        # 17886617 is the case User caught: its head still matched the final look, but master moved and it
        # conflicted. 17941879's later head is a synthetic stale-head case; 17913646 shows a pass that is only not
        # current (master moved) still counts.
        order = ['[browser] Publish 0b 17886617. (gate: publish)',
                 '[browser] Publish 17941879 image build gate. (gate: publish)',
                 '[decide] Retire pipeline 137595.',
                 '[browser] Publish 17913646 re-container-insights.',
                 '[browser] Complete 17889772.']
        wips = {17886617: '17886617 Ready for User: 2026-12-16 16:48, head `9de83cbcbb`.',
                17941879: '17941879 Ready for User: 2026-12-17 11:58, head `9be0bcfedc`.',
                17913646: '17913646 Ready for User: 2026-12-16 16:40, head `aaad63b53a` (final look).'}
        reads = {17886617: _read('9de83cbcbbc88b795bc7de1045b5fd4bb8d8f156', merge='conflicts'),
                 17941879: _read('da4b9a78954ca0385261e778f7dd1c9ebbcd12fe'),
                 17913646: _read('aaad63b53a77d55279566a19b4602737d5c44d37',
                                 checks=[_build('RE Build and Test', not_current=True)])}
        status, out, err = self.todo(order, 2, wips, reads)
        self.assertEqual(status, 1)
        self.assertEqual(out, ['1. Decide', '   - Item 2: Retire pipeline 137595.', '2. Act in the browser',
                               '   - [PR 17913646 T](https://x/17913646)',
                               '   - Item 3: Publish [17913646](https://x/17913646) re-container-insights.',
                               '3 more items in the order.'])
        self.assertEqual(err, [
            'ai blocked todo: item 0 held: PR 17886617 has merge conflicts',
            'ai blocked todo: item 1 held: PR 17941879 is at head da4b9a7895, not 9be0bcfedc from its last Ready '
            'for User line'])

    def test_expired_or_running_checks_a_missing_receipt_or_an_unknown_pr_hold_the_item(self):
        order = [f'[browser] Publish {pr_id}. (gate: publish)'
                 for pr_id in (17927155, 17907725, 17933248, 17935552, 17914383, 17936830)]
        wips = {17927155: '17927155 Ready for User: 2026-12-16 15:04, head `d32c20586f`.',
                17907725: '17907725 Ready for User: 2026-12-16 16:20, head `0318d4b01d`.',
                17933248: '17933248 Final look Pass at `7792adf5ea2e5`, every cell Pass.',
                17935552: '17935552 Ready for User: 2026-12-17 01:44, head `c6c1a0442c50`.',
                17936830: '17936830 Ready for User: 2026-12-17 17:12, head `9a939ae39a`.'}
        reads = {17927155: _read('d32c20586f', checks=[_build('Integration Pump Validation', status='queued',
                                                              expired=True, build=167925837)]),
                 17907725: _read('0318d4b01d', checks=[_build('Integration Pump Validation', status='running',
                                                              build=168039659)]),
                 17933248: _read('7792adf5ea2e5'),
                 17935552: ValueError('could not read PR 17935552 (HTTP 503)'),
                 17936830: _read('9a939ae39a', draft=False)}
        status, out, err = self.todo(order, 3, wips, reads)
        self.assertEqual(status, 1)
        self.assertEqual(out, ['6 more items in the order.'])
        self.assertEqual(err, [
            'ai blocked todo: item 0 held: PR 17927155 has checks needing a run: Integration Pump Validation',
            'ai blocked todo: item 1 held: PR 17907725 has checks running: Integration Pump Validation',
            'ai blocked todo: item 2 held: PR 17933248 has no Ready for User line in its WIP',
            'ai blocked todo: item 3 held: PR 17935552 is unknown: could not read PR 17935552 (HTTP 503)',
            'ai blocked todo: item 4 held: PR 17914383 is unknown: no active WIP links it',
            'ai blocked todo: item 5 held: PR 17936830 is already published'])
        self.assertEqual(blocked.publish_hold(None, None)(17927155),
                         'is unknown: no work list is configured to find its WIP')

    def test_proof_of_presence_still_needed_is_shown_once_as_user_action_not_held(self):
        # 17809434 rejected at its head d1a039de69 (R's evidence); a pass for an older push isn't proof for the head.
        order = ['[browser] Complete 17809434.', '[browser] Complete 17886617.', '[browser] Complete 17907725.',
                 '[browser] Complete 17941879.', '[browser] Ask reviewers for 17809434.']
        policies = {17809434: [_build('pr_checks'), _presence('rejected')],
                    17886617: OSError('connection reset'), 17907725: [_presence('approved')],
                    17941879: [_presence('approved', '53f604a5afd1eff0044dc681577bb968102a5228')]}
        with patch.object(blocked, 'BATCH', 4):  # four PRs' presence cases in one to-do
            status, out, err = self.todo(order, 5, policies=policies)
        self.assertEqual((status, err), (0, []))
        self.assertEqual(out, [
            '1. Act in the browser', '   - [PR 17809434 T](https://x/17809434)',
            '   - Item 0: Complete [17809434](https://x/17809434).',
            '   - Proof of presence needed on [17809434](https://x/17809434) (policy rejected)',
            '   - [PR 17886617 T](https://x/17886617)', '   - Item 1: Complete [17886617](https://x/17886617).',
            "   - Proof of presence needed on [17886617](https://x/17886617) (couldn't read its policies: "
            'connection reset)',
            '   - [PR 17907725 T](https://x/17907725)', '   - Item 2: Complete [17907725](https://x/17907725).',
            '   - [PR 17941879 T](https://x/17941879)', '   - Item 3: Complete [17941879](https://x/17941879).',
            '   - Proof of presence needed on [17941879](https://x/17941879) (it passed for 53f604a5af, not head '
            'd1a039de69)',
            '   - [PR 17809434 T](https://x/17809434)',
            '   - Item 4: Ask reviewers for [17809434](https://x/17809434).',
            '0 more items in the order.'])


if __name__ == '__main__':
    unittest.main()

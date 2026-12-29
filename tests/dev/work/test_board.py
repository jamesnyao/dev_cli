"""Reconcile a live board shape and tracked work without changing priority."""

from datetime import date
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from dev_cli.dev import work
from dev_cli.dev.work import board as work_board


LOGIN = 'reader@example.test'
ASSIGNEE = {'uniqueName': LOGIN}
ITEM = 'https://dev.azure.com/contoso/Platform/_workitems/edit/'
WORK = ('# Work In Progress\n\n(2) Tracked parent - id: parent - owner: Casey\n'
        '  - active\n\n(1) Closed on board - id: stale - owner: Casey\n  - waiting\n\n'
        '(2) Backlog\n  - Backlog investigation - id: backlog\n\n# Work Done since > Last Connect 11-30\n')


def _cycle(name):
    return {'name': name, 'children': [{'attributes': {
        'startDate': '2000-01-01T00:00:00Z', 'finishDate': '2099-12-31T00:00:00Z',
    }}]}


TREE = {'name': 'Platform', 'children': [_cycle('Current'), _cycle('Future'), _cycle('Archive')]}


def _row(item, **fields):
    return {'id': item, 'fields': {'System.AssignedTo': ASSIGNEE, **fields}}


class TestWorkBoard(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / 'work.txt'
        self.path.write_text(WORK, encoding='utf-8')
        wips = self.root / 'wip'
        wips.mkdir()
        (wips / 'wip-parent.md').write_text('# Parent\n\n#### Work items and PRs\n\n'
                                         '- Primary work item: [Deliverable][primary]\n\n'
                                         f'[primary]: {ITEM}701\n', encoding='utf-8')
        (wips / 'wip-stale.md').write_text('# Stale\n\n#### Work items and PRs\n\n'
                                        f'- Work item: [Bug]({ITEM}702)\n', encoding='utf-8')
        (wips / 'wip-backlog.md').write_text(f'# Backlog\n\n- Work item: {ITEM}704\n', encoding='utf-8')
        self.az = self.enterContext(patch('dev_cli.dev.work.board._az'))
        self.account = self.enterContext(patch('dev_cli.core.ado_client.az_account', return_value=None))
        self.enterContext(patch.dict('os.environ', {'AZURE_DEVOPS_EXT_PAT': ''}))

    def check(self, path, text):
        return work_board.check(path, text, 'contoso/Platform', LOGIN)

    def test_a_readable_az_profile_names_the_login_without_starting_az(self):
        self.account.return_value = (LOGIN.upper(), 'tenant')
        self.az.side_effect = [TREE, [_row(701)], [_row(702, **{'System.State': 'Active'})]]
        self.assertEqual(self.check(self.path, WORK), [])
        self.assertNotIn('account', [call.args[0] for call in self.az.call_args_list])
        self.account.return_value = ('other@example.test', 'tenant')
        self.az.reset_mock(side_effect=True)
        with self.assertRaisesRegex(ValueError, 'configured work-board identity'):
            self.check(self.path, WORK)
        self.az.assert_not_called()

    def test_current_cycle_board_reports_only_missing_rows_and_departed_primary(self):
        board = [_row(701), _row(711, **{'System.Parent': 701}), _row(703), _row(704)]
        outside = [_row(702, **{'System.State': 'Completed'})]
        self.az.side_effect = [LOGIN, TREE, board, outside]
        before = self.path.read_bytes()
        findings = work.sync({self.path: 'work'}, board_check=self.check)
        problems = [line.split(': BOARD ', 1)[1] for line in findings if ': BOARD ' in line]
        self.assertEqual(problems, ['work item 703 has no tracked entry', 'stale primary item 702 is Completed'])
        self.assertEqual(self.path.read_bytes(), before)
        query = self.az.call_args_list[2].args[-1]
        self.assertIn('[System.AssignedTo] = @Me', query)
        self.assertIn("UNDER 'Platform\\Current'", query)
        self.assertNotIn('Future', query)
        self.assertIn("[System.WorkItemType] IN ('Deliverable', 'Task') AND [System.State] = 'Started'", query)
        self.assertIn("[System.WorkItemType] IN ('Bug', 'Measure') AND [System.State] = 'Active'", query)
        self.assertTrue(self.az.call_args.args[-1].endswith('IN (702)'))

    def test_failed_or_wrong_identity_board_read_stops_before_changing_work(self):
        wip = self.root / 'wip' / 'wip-parent.md'
        wip.write_text('# Updated header\n\n## Work tracking\n\n- Priority: P2\n- Owner: Casey\n'
                       '- State: active\n- Impact: unproven\n\n## Design and goals\n', encoding='utf-8')
        before = self.path.read_bytes()
        cases = (
            ('wrong login', ['other@example.test'], 'configured work-board identity'),
            ('missing board', [LOGIN, TREE, ValueError('board unavailable')], 'board unavailable'),
            ('missing primary', [LOGIN, TREE, [_row(701)], []], 'Could not verify the state'),
        )
        for label, replies, diagnostic in cases:
            with self.subTest(label=label):
                self.az.side_effect = replies
                findings = work.sync({self.path: 'work'}, board_check=self.check)
                self.assertIn('not written:', findings[0])
                self.assertIn(diagnostic, findings[0])
                self.assertEqual(self.path.read_bytes(), before)

    def test_closed_reassigned_and_still_owned_outside_cycle_are_distinct(self):
        for name, state, identity, expected in (
                ('moved ownership', 'Active', {'uniqueName': 'elsewhere@example.test'}, 'assigned elsewhere'),
                ('same owner outside cycle', 'Active', ASSIGNEE, None),
                ('same owner closed', 'Closed', ASSIGNEE, 'is Closed')):
            with self.subTest(label=name):
                self.az.side_effect = [
                    LOGIN, TREE, [_row(701)],
                    [_row(702, **{'System.State': state, 'System.AssignedTo': identity})],
                ]
                findings = self.check(self.path, WORK)
                if expected:
                    self.assertIn(expected, findings[0])
                else:
                    self.assertEqual(findings, [])

    def test_only_a_resolved_primary_bug_is_expected_while_its_row_waits_on_the_rollout(self):
        wip = ('# Stale\n\n## Work tracking\n\n- Priority: P1\n- Owner: Casey\n- State: waiting\n- Waiting on: rollout (Staging) since 2026-12-15 09:00\n'
               f'- Impact: unproven\n\n## Design and goals\n\n#### Work items and PRs\n\n- Work item: [Bug]({ITEM}702)\n')
        cases = (('rollout', 'Resolved', []), ('rollout', 'Closed', ['stale primary item 702 is Closed']),
                 ('rollout', 'Removed', ['stale primary item 702 is Removed']),
                 ('active', 'Resolved', ['stale primary item 702 is Resolved']))
        for header, state, expected in cases:
            with self.subTest(header=header, state=state):
                text = wip if header == 'rollout' else wip.replace(
                    '- State: waiting\n- Waiting on: rollout (Staging) since 2026-12-15 09:00\n', '- State: active\n')
                (self.root / 'wip' / 'wip-stale.md').write_text(text, encoding='utf-8')
                self.az.side_effect = [LOGIN, TREE, [_row(701)], [_row(702, **{'System.State': state})]]
                self.assertEqual([line.split(': BOARD ', 1)[1] for line in self.check(self.path, WORK)], expected)

    def test_ambiguous_open_cycles_do_not_produce_a_query(self):
        self.az.side_effect = [LOGIN, dict(TREE, children=[_cycle('One'), _cycle('Two')])]
        with self.assertRaisesRegex(ValueError, 'Expected one dated iteration cycle'):
            self.check(self.path, WORK)
        self.assertEqual(self.az.call_count, 2)

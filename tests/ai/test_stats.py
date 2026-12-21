"""Tests for the team's improvement metrics."""

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from dev_cli.ai import stats as team_metrics

NOW = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)
TODAY = NOW.astimezone().date()
WORK = f"""# Work In Progress

(1) Effort - id: goal-set - owner: Ada

# Work Done since > Last Connect 12-1

{TODAY} Shipped a. Impact: observed: 3 of 3 runs green - id: a
{TODAY} Shipped b. Impact: unproven - id: b
{TODAY} Cut c. Impact: none (cut 12-16) - id: c
"""


def wip(priority, goal=None):
    return ('# An effort\n\n' + (f'Goal (Bea): {goal}\n\n' if goal else '')
            + f'## Work tracking\n\n- Priority: {priority}\n- Owner: Ada\n- State: active\n- Impact: unproven\n')


class TestTeamMetrics(unittest.TestCase):

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / 'wip').mkdir()
        self.write('work.txt', WORK)
        self.write('wip/wip-goal-set.md', wip('P1', '"keep builds moving"'))
        self.write('wip/wip-goal-draft.md', wip('P2', 'unconfirmed - keep releases on time'))
        self.write('wip/wip-goal-missing.md', wip('P1'))
        self.write('wip/wip-low.md', wip('P3'))
        self.write('wip/wip-on-user.md', wip('P3').replace('- State: active', '- State: waiting\n- Waiting on: User since '
                                                           f'{TODAY.fromordinal(TODAY.toordinal() - 2)} 09:00'))
        yesterday = TODAY.fromordinal(TODAY.toordinal() - 1)
        self.write('corrections.md', f'# Log\n\n## {TODAY}\n\n- 09:00 one\n- 09:10 (self-caught) mine\n- 09:20 two\n'
                                     f'- 09:30 three\n\n## {yesterday}\n\n- 10:00 a\n- 10:01 b\n- 10:02 c\n'
                                     '- 10:03 d\n- 10:04 e\n')
        self.write('handbacks.md', f'## {TODAY}\n\n- Ada 09:00: a\n- Ada 09:05: b\n- Ada 09:10: c\n- Bea 09:20: d\n'
                                   f'\n## {yesterday}\n\n- Bea 09:00: e\n')
        self.write('asks.md', f'## {yesterday}\n\n- 13:19 17892846: first step\n\n## {TODAY}\n\n'
                              '- 09:00 17892846: second step\n- 09:05 other-change: only one\n')
        local = NOW.astimezone().replace(tzinfo=None)
        hours = int((local - datetime.combine(TODAY.fromordinal(TODAY.toordinal() - 2), datetime.min.time().replace(hour=9))).total_seconds() // 3600)
        self.waited = f'{hours // 24}d{hours % 24:02}h'
        self.logs = {'corrections': 'corrections.md', 'handbacks': 'handbacks.md', 'manualAsks': 'asks.md'}

    def write(self, name, text):
        (self.root / name).write_text(text, encoding='utf-8')

    def collect(self, logs=None, reader=None):
        return team_metrics.collect({'work.txt': 'work'}, self.logs if logs is None else logs,
                                    lambda path: str(self.root / path), reader, NOW)

    def test_each_metric_reads_its_source(self):
        day, before = f'{TODAY:%m-%d}', f'{TODAY.fromordinal(TODAY.toordinal() - 1):%m-%d}'
        self.assertEqual(self.collect(reader=lambda path: ({1, 2, 3, 4}, {5})), [
            f'corrections {day} 3, {before} 5  not halved',
            'handbacks today Ada 3, Bea 1  at 3+: Ada',
            'repeat manual asks 17892846 x2 (3 asks)',
            'goals P0-P2 3: 1 confirmed, 1 unconfirmed, 1 missing (goal-missing)',
            f'waiting on User 1, oldest on-user {self.waited}',
            f'shipped {day} 3 (observed 1, unproven 1, none 1), {before} 0',
            'fix-squad open 4, unknown origin 1, cap 5  HOLD',
        ])

    def test_an_unreadable_source_is_unknown_and_an_unconfigured_one_is_left_out(self):
        def failing(path):
            raise OSError('ADO unreachable')
        lines = self.collect({'corrections': 'missing.md'}, failing)
        self.assertEqual(len(lines), 5)
        self.assertTrue(lines[0].startswith('corrections unknown: '))
        self.assertEqual(lines[-1], 'fix-squad unknown: ADO unreachable')
        self.assertEqual(len(self.collect({})), 3)
        with self.assertRaisesRegex(ValueError, 'ai.teamLogs'):
            self.collect({'steering': 'corrections.md'})


if __name__ == '__main__':
    unittest.main()

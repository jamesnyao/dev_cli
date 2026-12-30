"""Tests for the team's improvement metrics."""

from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import tempfile
import unittest

from dev_cli.ai import stats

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
                                     '- 09:22 self-caught (rubric 4): mine too\n- 09:24 (self-caught, via Bea) and mine\n'
                                     '- 09:26 What the user looks at: a note\n- What the user looks at, undated: a note\n'
                                     '- 09:27 (caught by Bea) theirs\n- 09:28 User-caught: the user found it\n'
                                     f'- 09:30 three\n\n## {yesterday}\n\n- 10:00 a\n- 10:01 b\n- 10:02 c\n'
                                     '- 10:03 d\n- 10:04 e\n')
        self.write('handbacks.md', f'## {TODAY}\n\n- Ada 09:00: a\n- Ada 09:05: b\n- Ada 09:10: c\n- Bea 09:20: d\n'
                                   f'\n## {yesterday}\n\n- Bea 09:00: e\n')
        self.write('asks.md', f'## {yesterday}\n\n- 13:19 17892846: first step\n\n## {TODAY}\n\n'
                              '- 09:00 17892846: second step\n- 09:05 other-change: only one\n'
                              '- 09:10 17892846: third step\n')
        local = NOW.astimezone().replace(tzinfo=None)
        hours = int((local - datetime.combine(TODAY.fromordinal(TODAY.toordinal() - 2), datetime.min.time().replace(hour=9))).total_seconds() // 3600)
        self.waited = f'{hours // 24}d{hours % 24:02}h'
        self.logs = {'corrections': 'corrections.md', 'handbacks': 'handbacks.md', 'manualAsks': 'asks.md'}

    def write(self, name, text):
        (self.root / name).write_text(text, encoding='utf-8')

    def collect(self, logs=None, reader=None):
        return stats.collect({'work.txt': 'work'}, self.logs if logs is None else logs,
                                    lambda path: str(self.root / path), reader, NOW)

    def test_each_metric_reads_its_source(self):
        day, before = f'{TODAY:%m-%d}', f'{TODAY.fromordinal(TODAY.toordinal() - 1):%m-%d}'
        self.assertEqual(self.collect(reader=lambda path: ({1, 2, 3, 4}, {5})), [
            f'corrections {day} 4, {before} 5  not halved; self-caught {day} 4, {before} 0',
            'handbacks today Ada 3, Bea 1  at 3+: Ada',
            f'repeat manual asks {day} 1 (17892846 x3), {before} 0',
            'goals P0-P2 3: 1 confirmed, 1 unconfirmed, 1 missing (goal-missing)',
            f'waiting on User 1, oldest on-user {self.waited}',
            f'shipped {day} 3 (observed 1, unproven 1, none 1), {before} 0',
            'fix-squad open 4, unknown origin 1, cap 5  HOLD',
        ])

    def test_a_line_dated_in_either_shape_counts_on_its_own_day(self):
        # The steering log's shapes after its last heading, 12-21 on: `- mm-dd HH:MM` and `- yyyy-mm-dd HH:MM`.
        self.write('dated.md', '# Log\n\n## 2026-12-18\n\n- 12-18 19:01 one\n- 12-21 08:10 a\n- 12-21 19:1x b\n'
                               '- 2026-12-21 10:59 (self, caught by Z) c\n- 2026-12-21 11:07 d\n'
                               '- 12-21 12:00 Ada: asked L a routine call (handback)\n'
                               '- 2026-12-22 11:16 e\n- 12-22 11:19 f\n- 12:30 g, undated after f\n\n## 2026-12-30\n\n'
                               '- 01-02 09:00 next year\n')
        path = self.root / 'dated.md'
        self.assertEqual(stats.corrections(path, date(2026, 12, 22)),
                         'corrections 12-22 3, 12-21 4  not halved; self-caught 12-22 0, 12-21 1')
        self.assertEqual(stats.corrections(path, date(2027, 1, 2)),
                         'corrections 01-02 1, 01-01 0; self-caught 01-02 0, 01-01 0')
        self.assertEqual(stats.handbacks(path, date(2026, 12, 21)), 'handbacks today Ada 1')

    def test_a_repeat_manual_ask_shows_on_a_day_it_was_asked_again(self):
        # Every 12-22 hourly read "batch-trusted-pool x4" from four 12-16 asks, resolved that day. The rule is at
        # most one ask per change, ever (James, 12-16 13:20), so an ask today repeats any earlier one.
        old, yesterday = TODAY - timedelta(days=6), TODAY - timedelta(days=1)
        path = self.root / 'asks.md'

        def asks(*days):
            self.write('asks.md', ''.join(f'## {day}\n\n' + ''.join(f'- 09:0{index} {change}: ask\n'
                                                                    for index, change in enumerate(changes)) + '\n'
                                          for day, changes in days))
            return stats.manual_asks(path, TODAY)
        self.assertEqual(asks((old, ['pool', 'pool']), (TODAY, ['other'])),
                         f'repeat manual asks {TODAY:%m-%d} 0, {yesterday:%m-%d} 0')
        self.assertEqual(asks((yesterday, ['cipd']), (TODAY, ['cipd'])),
                         f'repeat manual asks {TODAY:%m-%d} 1 (cipd x2), {yesterday:%m-%d} 0')
        self.assertEqual(asks((old, ['pool', 'pool']), (TODAY, ['pool'])),
                         f'repeat manual asks {TODAY:%m-%d} 1 (pool x3), {yesterday:%m-%d} 0')
        self.assertEqual(asks((old, ['pool']), (yesterday, ['pool', 'pool'])),
                         f'repeat manual asks {TODAY:%m-%d} 0, {yesterday:%m-%d} 1 (pool x3)')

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


class TestTeamCost(unittest.TestCase):
    TEAM = {'alfa': {'agent': 'Infra Engineer - Alfa', 'name': 'Alfa'},
            'beta': {'agent': 'ES Researcher - Beta', 'name': 'Beta'}}
    NOW = datetime(2026, 12, 14, 11, 0, tzinfo=timezone.utc)

    def test_units_and_credits_sum_per_member_inside_the_window_and_an_unpriced_call_is_counted(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def usage(minutes_ago, model, cost=None, aiu_nanos=0, prompt=100):
            data = {'model': model, 'inputTokens': prompt, 'copilotUsage': {'totalNanoAiu': aiu_nanos}}
            if cost is not None:
                data['cost'] = cost
            return {'type': 'session.usage_record', 'data': {'usage': data},
                    'timestamp': (self.NOW - timedelta(minutes=minutes_ago)).isoformat()}
        for name, agent, records in (
                ('a1', 'Infra Engineer - Alfa', [usage(30, 'opus', 15, 12e9, 300), usage(10, 'opus', 15, 13e9, 500),
                                                 usage(60 * 24, 'opus', 15, 1e9)]),
                ('b1', 'ES Researcher - Beta', [usage(5, 'sol', 1, 12e9), usage(4, 'sol')])):
            path = root / name / 'events.jsonl'
            path.parent.mkdir()
            events = [{'__copilotSelectedAgentBuiltin': False, 'type': 'subagent.selected', 'data': {'agentName': agent}}, *records]
            path.write_text('\n'.join(json.dumps(event) for event in events) + '\n', encoding='utf-8')
        with redirect_stdout(io.StringIO()) as out:
            stats.cost(self.TEAM, root, self.NOW - timedelta(hours=2), self.NOW)
        lines = [' '.join(line.split()) for line in out.getvalue().splitlines()[1:]]
        self.assertEqual(lines, ['alfa calls 2 units 30 credits 25.0 avg prompt 400 opus',
                                 'beta calls 2 units 1 credits 12.0 avg prompt 100 sol unpriced 1',
                                 'team calls 4 units 31 credits 37.0'])


class TestTeamStats(unittest.TestCase):
    TEAM = {'alfa': {'agent': 'Infra Engineer - Alfa', 'name': 'Alfa'},
            'beta': {'agent': 'ES Researcher - Beta', 'name': 'Beta'}}
    NOW = datetime(2026, 12, 14, 11, 0, tzinfo=timezone.utc)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def session(self, name, agent, *turns, open_at=None):
        """Write a session's events: (start, end) minutes past 10:00 per turn, plus a turn left open."""
        events = [{'__copilotSelectedAgentBuiltin': False, 'type': 'subagent.selected', 'data': {'agentName': agent}}]
        stamp = lambda minute: (self.NOW - timedelta(minutes=60 - minute)).isoformat().replace('+00:00', 'Z')
        for start, end in turns:
            events += [{'type': 'assistant.turn_start', 'timestamp': stamp(start)},
                       {'type': 'tool.execution_start', 'timestamp': stamp(start)},
                       {'type': 'assistant.turn_end', 'timestamp': stamp(end)}]
        if open_at is not None:
            events.append({'type': 'assistant.turn_start', 'timestamp': stamp(open_at)})
        path = self.root / name / 'events.jsonl'
        path.parent.mkdir()
        path.write_text('\n'.join(json.dumps(event) for event in events) + '\nnot json\n', encoding='utf-8')
        last = (self.NOW - timedelta(minutes=60 - (open_at + 5 if open_at is not None else 59))).timestamp()
        os.utime(path, (last, last))

    def lines(self, owners=None, team_specs=None, unread=()):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(stats.stats(team_specs or self.TEAM, self.root, None, self.NOW, owners, unread), 0)
        return {line.split()[0]: ' '.join(line.split()) for line in out.getvalue().splitlines()}

    def test_a_member_whose_first_session_began_later_counts_from_then(self):
        self.session('a1', 'Infra Engineer - Alfa', (0, 10))
        self.session('b1', 'ES Researcher - Beta', (40, 50))
        path = self.root / 'b1' / 'events.jsonl'
        began = json.dumps({'type': 'session.start', 'timestamp': (self.NOW - timedelta(minutes=30)).isoformat()})
        stamp = path.stat().st_mtime
        path.write_text(began + '\n' + path.read_text(encoding='utf-8'), encoding='utf-8')
        os.utime(path, (stamp, stamp))
        lines = self.lines()
        self.assertEqual(lines['beta'], 'beta busy 10m idle 20m 33% longest idle 10m idle >10m 0 idle now 10m '
                                        f"from {(self.NOW - timedelta(minutes=30)).astimezone():%H:%M}")
        self.assertEqual(lines['team'], 'team busy 20m idle 1h10m 22%')

    def test_busy_is_the_union_of_turns_across_a_members_sessions(self):
        self.session('a1', 'Infra Engineer - Alfa', (0, 10), (30, 40))
        self.session('a2', 'Infra Engineer - Alfa', (5, 15))
        self.session('s1', 'Researcher - Beta', (20, 25), open_at=50)  # retitled agent, turn still open
        self.session('x1', 'Someone Else', (0, 60))
        lines = self.lines()
        # The window starts at the team's first turn (10:00): Alfa is busy 10:00-10:15 and 10:30-10:40.
        self.assertEqual(lines['Team'], 'Team stats 12-14 '
                         f"{(self.NOW - timedelta(hours=1)).astimezone():%H:%M}-{self.NOW.astimezone():%H:%M}"
                         ' (1h00m), from Copilot session turn events')
        self.assertEqual(lines['alfa'], 'alfa busy 25m idle 35m 42% longest idle 20m idle >10m 2 idle now 20m')
        # Beta's open turn ends at the file's last write (10:55): idle 20m before, 25m between, 5m now.
        self.assertEqual(lines['beta'], 'beta busy 10m idle 50m 17% longest idle 25m idle >10m 2 idle now 5m')
        self.assertEqual(lines['team'], 'team busy 35m idle 1h25m 29%')

    def test_owners_show_who_has_a_job_and_who_is_idle_without_one(self):
        self.session('a1', 'Infra Engineer - Alfa', (0, 10))
        self.session('s1', 'ES Researcher - Beta', (0, 10))
        lines = self.lines({'beta': ['some-job']})
        self.assertTrue(lines['alfa'].endswith('idle now 50m job no'))
        self.assertTrue(lines['beta'].endswith('job yes'))
        self.assertEqual(lines['idle'], 'idle in turn history with no job in flight '
                         '(confirm live with ai teammate check): alfa')
        # A scheduled member, woken by her automation, or an on-call one, waiting for someone, is never flagged.
        for flag in ('scheduled', 'onCall'):
            exempt = {**self.TEAM, 'alfa': {**self.TEAM['alfa'], flag: True}}
            self.assertNotIn('idle', self.lines({'beta': ['some-job']}, exempt))
        # With a work list unread, a member without a known job may own one there: unknown, not flagged.
        lines = self.lines({'beta': ['some-job']}, unread=['ledger.txt'])
        self.assertTrue(lines['alfa'].endswith('idle now 50m job ?'))
        self.assertTrue(lines['beta'].endswith('job yes'))
        self.assertEqual(lines['job'], 'job ? : could not read ledger.txt')
        self.assertNotIn('idle', lines)

    def test_since_takes_durations_and_iso_times(self):
        self.assertEqual(stats.parse_since('90m', self.NOW), self.NOW - timedelta(minutes=90))  # pylint: disable=protected-access
        self.assertEqual(stats.parse_since('2026-12-14T09:30:00Z', self.NOW),  # pylint: disable=protected-access
                         datetime(2026, 12, 14, 9, 30, tzinfo=timezone.utc))
        with self.assertRaisesRegex(ValueError, 'duration such as 90m, 2h, or 1d'):
            stats.parse_since('bogus', self.NOW)  # pylint: disable=protected-access
        with self.assertRaisesRegex(ValueError, 'must be in the past'):
            stats.parse_since('2026-12-15T09:30:00Z', self.NOW)  # pylint: disable=protected-access


if __name__ == '__main__':
    unittest.main()

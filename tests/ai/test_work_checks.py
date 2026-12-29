"""Tests for the timed checks the heartbeat runs on hours."""

from datetime import datetime, timedelta
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from dev_cli.ai import _work_checks as work_checks

OPTIONS = {'lead': 'alfa', 'replay': 'bravo', 'tooling': 'charlie', 'stale': ['alfa', 'delta']}
HEADER = ('# {entry}\n\n## Work tracking\n\n- Priority: P2\n- Owner: {owner}\n- State: {state}\n- Impact: unproven\n'
          '{extra}\n## Design and goals\n\nx\n')
CLEAN_STALE = (0, ['2 folders under w: 0 remove, 0 archive, 0 ask, 2 keep',
                   '1 entries in t: 0 delete, 0 archive, 0 ask, 1 keep'])


def local(*parts):
    return datetime(*parts).astimezone()


class TestTimers(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch('dev_cli.ai._session_runtime.state_dir', return_value=self.root / 'state'))
        (self.root / 'wip').mkdir()
        (self.root / 'work.txt').write_text('# Work In Progress\n', encoding='utf-8')
        self.lists = {self.root / 'work.txt': 'work'}
        self.outputs = {'work': (0, ['0 findings']), 'repo': (0, ['Up to date']), 'wt': CLEAN_STALE}
        self.dev = self.enterContext(patch('dev_cli.ai._work_checks._dev',
                                           side_effect=lambda *arguments: self.outputs[arguments[0]]))

    def wip(self, entry, owner='Delta', state='active', extra='', folder=None):
        path = self.root / 'wip' / (folder or '') / f'wip-{entry}.md'
        path.parent.mkdir(exist_ok=True)
        path.write_text(HEADER.format(entry=entry, owner=owner, state=state, extra=extra), encoding='utf-8')

    def checks(self, now, options=None):
        return work_checks.checks(options or {**OPTIONS, 'replay': None}, self.lists, None, now)

    def test_the_replay_wake_goes_out_once_each_weekday_at_or_after_eight(self):
        wake = [('bravo', work_checks.REPLAY)]
        for now, expected in ((local(2026, 12, 18, 7, 59), []), (local(2026, 12, 18, 8, 0), wake),
                              (local(2026, 12, 18, 9, 0), []), (local(2026, 12, 19, 8, 30), []),
                              (local(2026, 12, 21, 8, 5), wake), (local(2026, 12, 22, 20, 5), []),
                              (local(2026, 12, 23, 16, 59), wake)):
            with self.subTest(now=now):
                self.assertEqual([message for message in self.checks(now, OPTIONS) if message[0] == 'bravo'], expected)

    def test_the_rsi_check_tells_the_lead_once_each_working_day_from_four_when_no_lasting_fix_shipped(self):
        # The user, 12-29 11:05: "make sure you rsi every day".
        ledger, steering = self.root / 'ledger.txt', self.root / 'steering.md'
        self.lists[ledger] = 'ledger'
        ledger.write_text('# Done\n\n- (P2) Old - id: old - owner: Alfa\n'
                          '  - Done 12-28 15:00 (Alfa): rsi: corrections in the steering log\n', encoding='utf-8')
        steering.write_text('## 2026-12-29\n\n- 08:25 self-caught (rubric 4): x\n- 11:00 the user: y\n'
                            '- 12-28 17:00 z\n', encoding='utf-8')
        logs = {'corrections': str(steering)}

        def rsi(now, given=logs):
            return [text for member, text in work_checks.checks({**OPTIONS, 'replay': None}, self.lists, None, now,
                                                                given) if text.startswith('rsi')]
        self.assertEqual(rsi(local(2026, 12, 29, 15, 59)), [])
        self.assertEqual(rsi(local(2026, 12, 29, 16, 0)),
                         ["rsi: no lasting fix shipped today; today's misses: 2 in the steering log"])
        self.assertEqual(rsi(local(2026, 12, 29, 17, 0)), [])  # once a day
        self.assertEqual(rsi(local(2027, 1, 2, 16, 30)), [])  # a Saturday
        with ledger.open('a', encoding='utf-8') as stream:
            stream.write('  - Done 12-30 14:10 (Alfa): live as dev_cli abc; RSI: Evidence-class corrections\n')
        self.assertEqual(rsi(local(2026, 12, 30, 16, 5)), [])  # one shipped today
        self.assertEqual(rsi(local(2026, 12, 31, 16, 5)), ['rsi: no lasting fix shipped today; no misses logged today'])
        self.assertEqual(rsi(local(2027, 1, 4, 16, 5), {}), [
            "rsi: no lasting fix shipped today; today's misses unknown (ai.teamLogs.corrections isn't set)"])
        ledger.unlink()
        self.assertTrue(rsi(local(2027, 1, 5, 16, 5))[0].startswith('rsi check failed: FileNotFoundError'))

    def test_checks_run_only_when_due(self):
        start = local(2026, 12, 18, 10, 0)
        for offset, commands in ((0, ['work', 'repo', 'wt']), (30, []), (60, ['work', 'repo']),
                                 (60 * 24, ['work', 'repo', 'wt'])):
            with self.subTest(minutes=offset):
                self.dev.reset_mock()
                self.checks(start + timedelta(minutes=offset))
                self.assertEqual(sorted(call.args[0] for call in self.dev.call_args_list), sorted(commands))

    def test_discovery_sends_only_new_findings_to_the_lead_and_each_owner(self):
        self.wip('ship-thing', owner='Delta')
        cap, header = r'D:\d\work.txt: FIXSQUAD cap', r'D:\d\wip\wip-ship-thing.md: HEADER bad'
        self.outputs['work'] = (1, [cap, header, '2 findings'])
        start = local(2026, 12, 18, 10, 0)
        self.assertEqual(self.checks(start), [('alfa', f'PR discovery: 2 findings; new:\n- {cap}\n- {header}'),
                                              ('delta', f'PR discovery, your work:\n- {header}')])
        self.assertEqual(self.checks(start + timedelta(hours=1)), [])
        self.outputs['work'] = (1, [cap, header, r'D:\d\work.txt: VIEW ship-thing differs', '3 findings'])
        self.assertEqual(self.checks(start + timedelta(hours=2)), [
            ('alfa', 'PR discovery: 3 findings (+1 since the last run); new:\n'
                       '- D:\\d\\work.txt: VIEW ship-thing differs'),
            ('delta', 'PR discovery, your work:\n- D:\\d\\work.txt: VIEW ship-thing differs')])
        self.outputs['work'] = (2, [])
        self.assertIn(('alfa', 'PR discovery could not run: `dev work check --live` exited 2 with no output'),
                      self.checks(start + timedelta(hours=3)))

    def test_a_tooling_sync_failure_is_sent_once_per_distinct_failure(self):
        start = local(2026, 12, 18, 10, 0)
        refused = (1, ['refused: local changes'])
        for hours, output, expected in ((0, refused, True), (1, refused, False), (2, (0, ['Up to date']), False),
                                        (3, refused, True)):
            with self.subTest(hours=hours):
                self.outputs['repo'] = output
                sent = [text for member, text in self.checks(start + timedelta(hours=hours)) if member == 'charlie']
                self.assertEqual(sent, ['tooling sync failed (exit 1):\nrefused: local changes'] if expected else [])

    def test_stale_files_report_anything_but_keep_or_a_run_without_counts(self):
        counts = ['3 folders under w: 1 remove, 0 archive, 1 ask, 1 keep',
                  '1 entries in t: 0 delete, 0 archive, 0 ask, 1 keep']
        self.outputs['wt'] = (0, ['ask      _wt/odd  no tracking found', *counts])
        text = 'stale files (dry run):\n- ' + '\n- '.join([*counts, 'ask      _wt/odd  no tracking found'])
        self.assertEqual([message for message in self.checks(local(2026, 12, 18, 10, 0)) if 'stale' in message[1]],
                         [('alfa', text), ('delta', text)])
        self.outputs['wt'] = CLEAN_STALE
        self.assertFalse([message for message in self.checks(local(2026, 12, 19, 10, 0)) if 'stale' in message[1]])
        self.outputs['wt'] = (1, ['Traceback'])
        self.assertIn(('delta', 'stale files could not run: `dev wt stale` exited 1 without its counts'),
                      self.checks(local(2026, 12, 20, 10, 0)))

    def test_rollout_waits_report_what_started_ended_and_aged(self):
        self.wip('old-wait', state='waiting', extra='- Waiting on: rollout (Prod) since 2026-12-08 09:00\n')
        self.assertEqual(self.checks(local(2026, 12, 18, 10, 0)), [
            ('alfa', 'waiting rollouts:\n- rollout wait aged: old-wait (Delta) waiting on rollout (Prod) since '
                       '2026-12-08 09:00 (10 days)')])
        (self.root / 'wip' / 'wip-old-wait.md').unlink()
        self.wip('new-wait', owner='Echo', state='shipped')
        self.assertEqual(self.checks(local(2026, 12, 19, 10, 0)), [
            ('alfa', 'waiting rollouts:\n- rollout wait started: new-wait (Echo): shipped; closeout pending\n'
                       '- rollout wait ended: old-wait')])

    def test_a_milestone_in_its_parents_folder_has_its_rollout_wait_watched(self):
        self.checks(local(2026, 12, 18, 10, 0))
        self.wip('folder-wait', owner='Echo', state='shipped', folder='parent')
        rollouts = [text for _, text in self.checks(local(2026, 12, 19, 10, 0)) if text.startswith('waiting rollouts')]
        self.assertEqual(rollouts, ['waiting rollouts:\n- rollout wait started: folder-wait (Echo): shipped; '
                                    'closeout pending'])

    def test_a_check_that_raises_is_itself_a_finding(self):
        self.dev.side_effect = lambda *arguments: (_ for _ in ()).throw(subprocess.TimeoutExpired(arguments, 900))
        messages = self.checks(local(2026, 12, 18, 10, 0))
        self.assertEqual([name for name, _ in work_checks.CHECKS if any(text.startswith(f'{name} check failed')
                                                                        for _, text in messages)],
                         ['discovery', 'stale', 'tooling'])

    def test_a_corrupt_state_file_is_a_finding_and_the_sync_runs_last(self):
        (self.root / 'state').mkdir()
        (self.root / 'state' / 'timers.json').write_text('{"at": "bad", "discovery": 5}', encoding='utf-8')
        self.outputs['work'] = (1, ['D:\\d\\work.txt: FIXSQUAD cap', '1 finding'])
        messages = self.checks(local(2026, 12, 18, 10, 0))
        failed = [text for _, text in messages if text.startswith('discovery check failed: TypeError')]
        self.assertTrue(failed, messages)
        self.assertEqual([call.args[0] for call in self.dev.call_args_list], ['work', 'wt', 'repo'])


if __name__ == '__main__':
    unittest.main()

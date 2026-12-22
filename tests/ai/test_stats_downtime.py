"""Tests for `ai stats downtime`: each active task's time without progress and what it waits on."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from dev_cli.ai import stats_downtime

NOW = datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc)
PR = {'creationDate': '2026-12-14T10:00:00Z', 'isDraft': True}


def _stamp(minutes):
    return (NOW - timedelta(minutes=minutes)).isoformat().replace('+00:00', 'Z')


def _thread(*minutes, status='active', system=False):
    properties = {'CodeReviewThreadType': {'$value': 'VoteUpdate'}} if system else {}
    return {'id': 7, 'status': status, 'properties': properties,
            'comments': [{'commentType': 'text', 'publishedDate': _stamp(minute)} for minute in minutes]}


def _policy(kind, status, blocking=True, name=None, build=None):
    return {'status': status, 'context': {'buildId': build} if build else {},
            'configuration': {'isBlocking': blocking, 'type': {'displayName': kind},
                              'settings': {'displayName': name} if name else {}}}


class TestLastProgress(unittest.TestCase):
    def test_the_newest_push_or_comment_counts_and_creation_is_the_floor(self):
        self.assertEqual(stats_downtime.last_progress(PR, [{'createdDate': _stamp(90)}], [_thread(30)]),
                         NOW - timedelta(minutes=30))
        self.assertEqual(stats_downtime.last_progress(PR, [{'createdDate': _stamp(90)}], []),
                         NOW - timedelta(minutes=90))
        self.assertEqual(stats_downtime.last_progress(PR, [], []), datetime(2026, 12, 14, 10, tzinfo=timezone.utc))


class TestUserAction(unittest.TestCase):
    PR = {'createdBy': {'displayName': 'Ann Lee'}}

    @staticmethod
    def system(minute, content):
        return {'comments': [{'commentType': 'system', 'content': content,
                              'publishedDate': f'2026-12-17T00:{minute:02}:00Z'}]}

    def test_publish_and_auto_complete_count_and_an_auto_completion_does_not(self):
        threads = [self.system(7, 'Ann Lee published the pull request.'), self.system(14, 'Ann Lee set auto-complete'),
                   self.system(27, 'Ann Lee updated the pull request status to Completed'),
                   self.system(30, 'Bea Kim set auto-complete'),
                   {'comments': [{'commentType': 'text', 'content': 'Ann Lee set auto-complete',
                                  'publishedDate': '2026-12-17T00:31:00Z'}]}]
        self.assertEqual(stats_downtime.user_action(self.PR, threads),
                         datetime(2026, 12, 17, 0, 14, tzinfo=timezone.utc))
        threads.insert(3, self.system(20, 'Ann Lee cancelled auto-complete'))
        self.assertEqual(stats_downtime.user_action(self.PR, threads),
                         datetime(2026, 12, 17, 0, 27, tzinfo=timezone.utc))
        self.assertIsNone(stats_downtime.user_action({}, threads))


class TestWaitsOn(unittest.TestCase):
    def waits(self, pr=None, threads=(), evaluations=()):
        return stats_downtime.waits_on(pr or PR, list(threads), list(evaluations), 'Gamma')[0]

    def test_a_running_build_waits_on_policy_but_a_pending_approval_does_not(self):
        self.assertEqual(self.waits(evaluations=[_policy('Build', 'running', name='RE Build and Test', build=5)]),
                         'policy')
        self.assertEqual(self.waits(evaluations=[_policy('Status', 'queued')]), 'policy')
        self.assertEqual(self.waits(evaluations=[_policy('Minimum number of reviewers', 'queued')]), 'review')
        self.assertEqual(self.waits(evaluations=[_policy('Build', 'running', blocking=False)]), 'review')
        expired = _policy('Build', 'approved', name='pr_checks', build=5)
        expired['context']['isExpired'] = True
        immediate = _policy('Build', 'approved', name='pr_checks', build=5)
        immediate['context']['buildIsNotCurrent'] = True
        immediate['configuration']['settings'].update(queueOnSourceUpdateOnly=False, validDuration=0)
        for stale in (expired, immediate):
            self.assertEqual(stats_downtime.waits_on(PR, [], [stale], 'Gamma'),
                             ('Gamma', 'needs a fresh run (expired): pr_checks'))
        # A pass ADO still accepts on a newer target (a timed expiry that hasn't elapsed) waits on review, not a run.
        accepted = _policy('Build', 'approved', name='pr_checks', build=5)
        accepted['context']['buildIsNotCurrent'] = True
        accepted['configuration']['settings'].update(queueOnSourceUpdateOnly=True, validDuration=720)
        self.assertEqual(self.waits(evaluations=[accepted]), 'review')
        self.assertEqual(self.waits(evaluations=[_policy('Build', 'approved', build=5)]), 'review')

    def test_an_unanswered_human_thread_or_a_failed_check_waits_on_the_owner(self):
        self.assertEqual(self.waits(threads=[_thread(5)]), 'Gamma')
        self.assertEqual(self.waits(threads=[_thread(5, 3)]), 'review')
        self.assertEqual(self.waits(threads=[_thread(5, system=True)]), 'review')
        status = _thread(5)
        status['comments'][0]['content'] = 'Code-review-bot: pushed abc1234'
        self.assertEqual(self.waits(threads=[status]), 'review')
        self.assertEqual(self.waits(evaluations=[_policy('Status', 'rejected')]), 'Gamma')

    def test_only_a_live_run_is_running_and_a_queued_evaluation_with_no_live_run_needs_a_requeue(self):
        no_run = _policy('Build', 'queued', name='pr_checks')
        lapsed = _policy('Build', 'queued', name='pr_checks', build=5)
        lapsed['context'].update(isExpired=True, buildIsNotCurrent=True)
        for waiting in (no_run, lapsed):
            self.assertEqual(stats_downtime.waits_on(PR, [], [waiting], 'Gamma'),
                             ('Gamma', 'waiting to queue (needs requeue): pr_checks'))
        running = _policy('Build', 'running', name='pr_checks', build=6)
        running['context'].update(isExpired=False, buildIsNotCurrent=False)
        self.assertEqual(stats_downtime.waits_on(PR, [], [running, lapsed], 'Gamma'),
                         ('policy', 'running: pr_checks'))
        not_current = _policy('Build', 'approved', name='pr_checks', build=5)
        not_current['context'].update(isExpired=False, buildIsNotCurrent=True)
        not_current['configuration']['settings'].update(queueOnSourceUpdateOnly=True, validDuration=720)
        self.assertEqual(stats_downtime.waits_on(PR, [], [not_current], 'Gamma'),
                         ('review', 'draft with green checks'))

    def test_a_published_pr_waits_on_reviewers_unless_user_has_an_open_thread_or_a_requested_vote(self):
        published = {**PR, 'isDraft': False, 'createdBy': {'id': 'user'}, 'reviewers': [{'id': 'owners', 'vote': 0}]}

        def opened(content, status='active'):
            thread = _thread(9, 5, status=status)
            thread['comments'][0].update(author={'id': 'user'}, content=content)
            return thread
        self.assertEqual(self.waits(pr=published, evaluations=[_policy('Required reviewers', 'queued')]), 'reviewers')
        self.assertEqual(self.waits(pr=published, threads=[opened('Code-review-bot: noted')]), 'reviewers')
        self.assertEqual(self.waits(pr=published, threads=[opened('Why here?', status='fixed')]), 'reviewers')
        self.assertEqual(stats_downtime.waits_on(published, [opened('Why here?')], [], 'Gamma'),
                         ('User', 'published, their thread 7 is open'))
        self.assertEqual(self.waits(pr={**published, 'reviewers': [{'id': 'user', 'vote': 0}]}), 'User')
        deleted = _thread(9)
        deleted['comments'][0].update(author={'id': 'user'}, content='', isDeleted=True)
        self.assertEqual(self.waits(pr=published, threads=[deleted]), 'reviewers')
        self.assertEqual(self.waits(pr={**published, 'reviewers': [{'id': 'user', 'vote': 10}]}), 'reviewers')


class TestPoliciesDone(unittest.TestCase):
    ITERATIONS = [{'id': 1}, {'id': 2}]

    @staticmethod
    def status(state, iteration=2, number=1, name='Policy Service'):
        return {'id': number, 'state': state, 'iterationId': iteration, 'context': {'name': name},
                'creationDate': '2026-12-17T11:39:03Z'}

    def test_an_aggregate_status_or_every_blocking_policy_must_pass_on_the_newest_push(self):
        done = stats_downtime.policies_done([], [self.status('pending', number=1), self.status('succeeded', number=2)],
                                           self.ITERATIONS)
        self.assertEqual(done, ('Policy Service', datetime(2026, 12, 17, 11, 39, 3, tzinfo=timezone.utc)))
        for statuses in ([self.status('succeeded', number=1), self.status('pending', number=2)],
                         [self.status('succeeded', iteration=1)], []):
            self.assertIsNone(stats_downtime.policies_done([], statuses, self.ITERATIONS))
        passed = _policy('Build', 'approved', name='pr_checks', build=5)
        passed['completedDate'] = '2026-12-17T10:14:00Z'
        self.assertEqual(stats_downtime.policies_done([passed, _policy('Build', 'running', blocking=False)], [],
                                                     self.ITERATIONS),
                         ('1 blocking policy', datetime(2026, 12, 17, 10, 14, tzinfo=timezone.utc)))
        expired = _policy('Build', 'approved', name='pr_checks', build=5)
        expired['context']['isExpired'] = True
        for blocking in (expired, _policy('Status', 'queued')):
            self.assertIsNone(stats_downtime.policies_done([passed, blocking], [], self.ITERATIONS))


class TestReviewStage(unittest.TestCase):
    PR = {'lastMergeSourceCommit': {'commitId': 'abc1234def'}}
    TABLE = '| Box | Check |\n| --- | --- |\n| Site | {} |\n'

    def stage(self, text, pr_id=5):
        return stats_downtime.review_stage(text, pr_id, self.PR)[0]

    def test_open_cells_wait_on_review_and_a_passing_handoff_waits_on_the_final_look(self):
        section = '## Review coverage\n\n' + self.TABLE
        self.assertEqual(self.stage(section.format('Waiting')), 'review')
        self.assertEqual(self.stage(section.format('Pass') + '\nHanded to Ann for her final look.\n'), 'final look')
        stale = '\nHanded to Ann for her final look (head `{}`).\n'
        self.assertEqual(self.stage(section.format('Pass') + stale.format('abc1234')), 'final look')
        self.assertEqual(self.stage(section.format('Pass') + stale.format('0000000')), 'review')
        self.assertEqual(self.stage(section.format('Needs work') + '\nHanded to Ann for her final look.\n'), 'review')
        self.assertEqual(self.stage('# T\n'), 'review')

    def test_ready_for_user_counts_only_at_the_current_head_and_in_the_prs_own_section(self):
        ready = '\nHanded to Ann for her final look. Ready for User: 2026-12-15 14:36 PST, head `{}`.\n'
        other = '### PR 4 review coverage\n\n' + self.TABLE.format('Pass') + ready.format('abc1234')
        own = '### PR 5 review coverage\n\n' + self.TABLE.format('Pass')
        self.assertEqual(self.stage(own + ready.format('abc1234')), 'User')
        self.assertEqual(self.stage(own + ready.format('0000000')), 'review')
        self.assertEqual(self.stage(other + own), 'review')

    def test_a_ready_line_outside_every_coverage_section_counts_but_an_author_handoff_does_not(self):
        own = '## Review coverage\n\n' + self.TABLE.format('Pass')
        author = '\n## Tracking\n\n### Author fix-pr handoff\n\n- source `abc1234`.\n'
        self.assertEqual(self.stage(own + author), 'review')
        self.assertEqual(self.stage(own + author + '\n## References\n\nReady for User: 2026-12-15 19:41, '
                                    'head `abc1234` (final look passed).\n'), 'User')


class TestTask(unittest.TestCase):
    HEADER = {'Owner': 'Theta'}
    SECTION = '### Work items and PRs\n\n- https://dev.azure.com/contoso/Platform/_git/repo/pullrequest/{}\n'

    def task(self, text, header=None, reads=None):
        with patch.object(stats_downtime, 'read_pr', side_effect=lambda dev, org, project, repo, pr_id: reads[pr_id]):
            return stats_downtime._task(text, header or self.HEADER, None, NOW)  # pylint: disable=protected-access

    def test_a_waiting_on_field_wins_and_an_upstream_wait_is_external(self):
        header = {**self.HEADER, 'Waiting on': 'upstream (next DirectX-Headers roll) since 2026-12-14 11:46'}
        idle, waits, reason = self.task('', header)
        self.assertEqual((waits, reason), ('external', header['Waiting on']))
        self.assertGreater(idle, timedelta(hours=20))

    def test_no_pr_section_is_unknown_but_a_section_with_no_open_pr_waits_on_nobody(self):
        self.assertEqual(self.task('# T\n')[:2], (None, '?'))
        self.assertEqual(self.task(self.SECTION.format(1), reads={1: None}),
                         (None, 'nobody', 'no open PR and no Waiting on line'))

    def test_the_newest_pr_decides_how_long_a_task_has_been_idle(self):
        stale = ({**PR, 'creationDate': _stamp(9000)}, [], [], [])
        fresh = (PR, [{'createdDate': _stamp(20)}], [], [])
        text = self.SECTION.format(1) + '- https://dev.azure.com/contoso/Platform/_git/repo/pullrequest/2\n'
        self.assertEqual(self.task(text, reads={1: stale, 2: fresh}),
                         (timedelta(minutes=20), 'review', '!2 draft with green checks'))


class TestTasks(unittest.TestCase):
    def test_a_nested_wip_takes_its_ancestors_header_and_a_broken_chain_is_unknown(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        (root / 'wip').mkdir()
        header = '# Top\n\n## Work tracking\n\n- Priority: P1\n- Owner: Ann\n- State: active\n- Impact: unproven\n'
        for name, text in (('top', header), ('mid', '# Mid\n\nNested under top.\n'),
                           ('leaf', '# Leaf\n\nNested under mid.\n'), ('lost', '# Lost\n\nNested under gone.\n'),
                           ('loop', '# Loop\n\nNested under loop.\n'), ('loose', '# Loose\n'),
                           ('under-loose', '# Under loose\n\nNested under loose.\n')):
            (root / 'wip' / f'wip-{name}.md').write_text(text, encoding='utf-8')
        found = {entry: (header and header['Owner'], text) for entry, header, text in
                 stats_downtime.active_wips(root / 'work.txt')}
        self.assertEqual({entry: owner for entry, (owner, _) in found.items()},
                         {'leaf': 'Ann', 'loop': None, 'lost': None, 'mid': 'Ann', 'top': 'Ann'})
        self.assertIn('leads to no WIP', found['lost'][1])

    def test_a_milestone_in_its_parents_folder_takes_the_parents_header(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        (root / 'wip' / 'top').mkdir(parents=True)
        (root / 'wip' / 'wip-top.md').write_text(
            '# Top\n\n## Work tracking\n\n- Priority: P1\n- Owner: Ann\n- State: active\n- Impact: unproven\n',
            encoding='utf-8')
        (root / 'wip' / 'top' / 'wip-leaf.md').write_text('# Leaf\n', encoding='utf-8')
        self.assertEqual({entry: header and header['Owner']
                          for entry, header, _ in stats_downtime.active_wips(root / 'work.txt')},
                         {'top': 'Ann', 'leaf': 'Ann'})

    def test_a_nested_wip_under_a_waiting_parent_waits_on_its_own_prs(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        (root / 'wip').mkdir()
        (root / 'wip' / 'wip-top.md').write_text(
            '# Top\n\n## Work tracking\n\n- Priority: P1\n- Owner: Ann\n- State: waiting\n'
            '- Waiting on: User since 2026-12-15 16:29\n- Impact: unproven\n', encoding='utf-8')
        (root / 'wip' / 'wip-leaf.md').write_text('# Leaf\n\nNested under top.\n\n' + TestTask.SECTION.format(1),
                                                  encoding='utf-8')
        # Its own Waiting on line outranks the PR it would otherwise read; a malformed one is unknown.
        (root / 'wip' / 'wip-own.md').write_text('# Own\n\nNested under top.\n\n' + TestTask.SECTION.format(1)
                                                 + '\n## Tracking\n\n- Waiting on: Bea since 2026-12-15 16:40\n',
                                                 encoding='utf-8')
        (root / 'wip' / 'wip-bad.md').write_text('# Bad\n\nNested under top.\n\n- Waiting on: Bea\n', encoding='utf-8')
        running = (PR, [], [], [_policy('Build', 'running', name='Build', build=5)])
        with patch.object(stats_downtime, 'read_pr', return_value=running):
            rows = {row[2]: row[1:] for row in stats_downtime.tasks(root / 'work.txt', None, NOW)}
        self.assertEqual(rows['top'][0], 'User')
        self.assertEqual(rows['leaf'][:3], ('policy', 'leaf', 'Ann'))
        self.assertEqual(rows['own'], ('Bea', 'own', 'Ann', 'Bea since 2026-12-15 16:40'))
        self.assertEqual(rows['bad'][0], '?')

    def test_a_wip_with_a_bad_header_is_a_question_mark_not_skipped(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        (root / 'wip').mkdir()
        (root / 'wip' / 'wip-broken.md').write_text('# Broken\n\n## Work tracking\n\n- State: active\n',
                                                    encoding='utf-8')
        rows = stats_downtime.tasks(root / 'work.txt', None, NOW)
        self.assertEqual([row[:3] for row in rows], [(None, '?', 'broken')])


class TestReport(unittest.TestCase):
    def test_worst_first_then_unmeasured_then_totals_by_what_it_waits_on(self):
        rows = [(timedelta(minutes=30), 'User', 'a', 'Gamma', '!1 published'),
                (None, '?', 'b', 'Theta', 'unknown: could not read PR 2'),
                (timedelta(hours=26), 'policy', 'c', 'Zeta', '!3 running: Build'),
                (timedelta(minutes=45), 'User', 'd', 'Eta', '!4 published')]
        self.assertEqual(stats_downtime.report(rows), [
            '  1d02h  policy    c (Zeta): !3 running: Build',
            '  0h45m  User      d (Eta): !4 published',
            '  0h30m  User      a (Gamma): !1 published',
            '      -  ?         b (Theta): unknown: could not read PR 2',
            'waiting: policy 1d02h, User 1h15m'])


class TestReadOnce(unittest.TestCase):
    def test_a_failed_read_is_retried_once_and_a_second_failure_names_its_class_for_the_run(self):
        class Rejected(ValueError):
            code = 429
        pr = {'pullRequestId': 5, 'status': 'active', 'repository': {'project': {'id': 'pid'}}}
        answers = {'5': [OSError('timed out'), pr], '5/threads': [None, {'value': []}],
                   '6': [Rejected('ADO GET failed (429): TF400733: request was blocked'), Rejected('again TF400733')]}

        def request(method, url):
            del method
            if '/iterations' in url:
                return {'value': []}
            answer = answers[url.split('/pullrequests/')[1].split('?')[0]].pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        dev = MagicMock(ADO_API_VERSION='7.1')
        dev.ado_request.side_effect = request  # pylint: disable=protected-access
        dev.fetch_pr_policy_evaluations.return_value = []  # pylint: disable=protected-access
        reads = stats_downtime.ReadOnce(dev)
        with patch.object(stats_downtime.time, 'sleep') as sleep:
            self.assertEqual(stats_downtime.read_threads(reads, 'o', 'p', 'r', 5), (pr, []))
            self.assertEqual(stats_downtime.read_pr(reads, 'o', 'p', 'r', 5), (pr, [], [], []))
            for _ in range(2):
                with self.assertRaisesRegex(ValueError, r'^could not read PR 6 \(HTTP 429 TF400733\)$'):
                    stats_downtime.read_threads(reads, 'o', 'p', 'r', 6)
        self.assertEqual(sleep.call_count, 3)
        self.assertEqual(dev.ado_request.call_count, 7)  # pylint: disable=protected-access
        self.assertEqual(stats_downtime.failure(OSError('timed out')), 'OSError: timed out')


if __name__ == '__main__':
    unittest.main()

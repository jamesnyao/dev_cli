"""Tests for `ai team downtime`: each active task's time without progress and what it waits on."""

from datetime import datetime, timedelta, timezone
import unittest

import team_downtime

NOW = datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc)
PR = {'creationDate': '2026-12-14T10:00:00Z', 'isDraft': True}


def _stamp(minutes):
    return (NOW - timedelta(minutes=minutes)).isoformat().replace('+00:00', 'Z')


def _thread(*minutes, status='active', system=False):
    properties = {'CodeReviewThreadType': {'$value': 'VoteUpdate'}} if system else {}
    return {'id': 7, 'status': status, 'properties': properties,
            'comments': [{'commentType': 'text', 'publishedDate': _stamp(minute)} for minute in minutes]}


def _policy(kind, status, blocking=True, name=None):
    return {'status': status, 'configuration': {'isBlocking': blocking, 'type': {'displayName': kind},
                                                'settings': {'displayName': name} if name else {}}}


class TestLastProgress(unittest.TestCase):
    def test_the_newest_push_or_comment_counts_and_creation_is_the_floor(self):
        self.assertEqual(team_downtime.last_progress(PR, [{'createdDate': _stamp(90)}], [_thread(30)]),
                         NOW - timedelta(minutes=30))
        self.assertEqual(team_downtime.last_progress(PR, [{'createdDate': _stamp(90)}], []),
                         NOW - timedelta(minutes=90))
        self.assertEqual(team_downtime.last_progress(PR, [], []), datetime(2026, 12, 14, 10, tzinfo=timezone.utc))


class TestWaitsOn(unittest.TestCase):
    def waits(self, pr=None, threads=(), evaluations=()):
        return team_downtime.waits_on(pr or PR, list(threads), list(evaluations), 'Zulu')[0]

    def test_a_running_build_waits_on_policy_but_a_pending_approval_does_not(self):
        self.assertEqual(self.waits(evaluations=[_policy('Build', 'running', name='RE Build and Test')]), 'policy')
        self.assertEqual(self.waits(evaluations=[_policy('Minimum number of reviewers', 'queued')]), 'review')
        self.assertEqual(self.waits(evaluations=[_policy('Build', 'running', blocking=False)]), 'review')

    def test_an_unanswered_human_thread_or_a_failed_check_waits_on_the_owner(self):
        self.assertEqual(self.waits(threads=[_thread(5)]), 'Zulu')
        self.assertEqual(self.waits(threads=[_thread(5, 3)]), 'review')
        self.assertEqual(self.waits(threads=[_thread(5, system=True)]), 'review')
        self.assertEqual(self.waits(evaluations=[_policy('Status', 'rejected')]), 'Zulu')

    def test_a_published_pr_with_nothing_else_open_waits_on_user(self):
        self.assertEqual(self.waits(pr={**PR, 'isDraft': False},
                                    evaluations=[_policy('Required reviewers', 'queued')]), 'User')


class TestTask(unittest.TestCase):
    def test_a_waiting_on_line_wins_and_an_upstream_wait_is_external(self):
        text = '- Waiting on: upstream (next DirectX-Headers roll) since 2026-12-14 11:46\n'
        idle, waits, reason = team_downtime._task(text, 'Romeo', None, NOW)  # pylint: disable=protected-access
        self.assertEqual((waits, reason), ('external', 'upstream (next DirectX-Headers roll) since 2026-12-14 11:46'))
        self.assertGreater(idle, timedelta(hours=20))

    def test_a_wip_with_no_open_pr_waits_on_nobody(self):
        self.assertEqual(team_downtime._task('# T\n', 'Romeo', None, NOW),  # pylint: disable=protected-access
                         (None, 'nobody', 'no open PR and no Waiting on line'))


class TestReport(unittest.TestCase):
    def test_worst_first_then_unmeasured_then_totals_by_what_it_waits_on(self):
        rows = [(timedelta(minutes=30), 'User', 'a', 'Zulu', '!1 published'),
                (None, '?', 'b', 'Romeo', 'unknown: could not read PR 2'),
                (timedelta(hours=26), 'policy', 'c', 'Echo', '!3 running: Build'),
                (timedelta(minutes=45), 'User', 'd', 'Papa', '!4 published')]
        self.assertEqual(team_downtime.report(rows), [
            '  1d02h  policy   c (Echo): !3 running: Build',
            '  0h45m  User    d (Papa): !4 published',
            '  0h30m  User    a (Zulu): !1 published',
            '      -  ?        b (Romeo): unknown: could not read PR 2',
            'waiting: policy 1d02h, User 1h15m'])


if __name__ == '__main__':
    unittest.main()

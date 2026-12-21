"""Tests for the PR description rules a tool can check exactly, and the record of what the tooling wrote."""

from pathlib import Path
import tempfile
import unittest

from dev_cli.dev.pr import descriptions as pr_descriptions

GOOD = """Seven of the ten Blink presubmit tests fail on Windows: the shared mock returns an iterator.

Make the mock return a list. `--flag` and `a \u2014 b` in code don't count.

Motivating build: https://dev.azure.com/o/p/_build/results?buildId=167974483 (7 of 10 failed)
Parent: !17934524"""


class TestProblems(unittest.TestCase):
    def test_a_description_following_the_exact_rules_passes(self):
        self.assertEqual(pr_descriptions.problems(GOOD, lambda build_id: False), ([], []))

    def test_each_exact_rule_refuses(self):
        cases = {'an em or en dash': ['Fix it \u2013 now.'], 'bold': ['Fix **it**.'], 'an emoji': ['Ship it \U0001F680'],
                 'a work-item link or ID': ['Fixes AB#66317790.', 'See #66317790.',
                                            'https://dev.azure.com/o/p/_workitems/edit/66317790'],
                 'local validation': ['Local validation: ran it.', '- Tests: all green', '12 tests passed.',
                                      'pylint rated 10.00/10'],
                 '"test run" lines; keep one': ['Test run: https://x/r?buildId=1\nTest run: https://x/r?buildId=2'],
                 '"motivating build" lines; keep one': ['Motivating build: https://x/r?buildId=1\n'
                                                        'Motivating build: https://x/r?buildId=2'],
                 '"parent" lines; keep one': ['Parent: !17934524\nParent: !17929220'],
                 'a version chain': ['This is version 1.2.1, on !17929220 (1.2.0).']}
        for expected, texts in cases.items():
            for text in texts:
                with self.subTest(text=text):
                    refusals, _ = pr_descriptions.problems(text)
                    self.assertEqual(len(refusals), 1)
                    self.assertIn(expected, refusals[0])

    def test_a_test_run_that_is_the_prs_own_policy_run_refuses_and_an_unreadable_one_warns(self):
        text = 'Fix it.\n\nTest run: https://dev.azure.com/o/p/_build/results?buildId=168011025'
        self.assertEqual(pr_descriptions.problems(text, lambda build_id: build_id == 168011025)[0],
                         ["test run 168011025 is one of the PR's own policy runs; its policies already show it"])
        self.assertEqual(pr_descriptions.problems(text, lambda build_id: None),
                         ([], ["test run 168011025: could not tell whether it is one of the PR's own policy runs"]))

    def test_length_and_a_pr_url_only_warn(self):
        long = ' '.join(['word'] * 251) + '\n\nMotivating build: https://x/r?buildId=1'
        self.assertEqual(pr_descriptions.problems(long), ([], ['251 words; keep it under about 250']))
        self.assertEqual(pr_descriptions.words(long[:-40] + '\nmore'), 252)
        self.assertEqual(pr_descriptions.problems('Base: https://dev.azure.com/o/p/_git/r/pullrequest/41'),
                         ([], ['a link to PR 41; write !41']))
        self.assertEqual(pr_descriptions.problems('It merges after !17929220 and !17930125.\n\nParent: !17934524'),
                         ([], ['the prose names 2 PRs (!17929220, !17930125); keep stack order and other PRs out of it']))
        self.assertEqual(pr_descriptions.problems('It needs !17929220 first.\n\nParent: !17934524'), ([], []))
        self.assertEqual(pr_descriptions.problems("Fix it.\n\nI'll enable it once the pin moves."),
                         ([], ['a plan in the prose ("I\'ll enable it once the pin moves."); plans and enablement steps '
                               'live in the WIP']))
        self.assertEqual(pr_descriptions.problems("Fix it.\n\n```text\nI will not trip in code\n```"), ([], []))

    def test_a_title_listing_changes_or_running_long_only_warns(self):
        self.assertEqual(pr_descriptions.title_warnings('[BicepShared] Support private access in Edge ES Linux Functions'),
                         [])
        self.assertEqual(len(pr_descriptions.title_warnings(
            '[BicepShared] Fix deploys, add private access and turn off SCM basic auth in Edge ES Linux Functions')), 2)
        self.assertIn('joins changes ("and")', ' '.join(pr_descriptions.title_warnings('[A, B] Fix x and y')))
        self.assertEqual(pr_descriptions.title_warnings('[A, B] Replace the grants'), [])


class TestRecord(unittest.TestCase):
    def test_the_last_write_and_one_in_flight_count_as_ours_by_normalized_fingerprint(self):
        record = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'nested' / 'record.json'
        first, second = pr_descriptions.fingerprint('Fix it.\nNow.'), pr_descriptions.fingerprint('Fix it now.')
        pr_descriptions.remember('Org', 7, 'Fix it.', record, pending=True)
        self.assertEqual(pr_descriptions.written('org', 7, record), set())
        pr_descriptions.remember('Org', 7, 'Fix it.  \r\nNow.\r\n', record)
        self.assertEqual(pr_descriptions.written('org', 7, record), {first})
        pr_descriptions.remember('Org', 7, 'Fix it now.', record, pending=True)
        self.assertEqual(pr_descriptions.written('org', 7, record), {first, second})
        pr_descriptions.remember('Org', 7, 'Fix it now.', record)
        self.assertEqual(pr_descriptions.written('org', 7, record), {second})
        self.assertEqual(pr_descriptions.titles('org', 7, record), set())
        pr_descriptions.remember('Org', 7, 'Fix it now.', record, pending=True, title='[A] New')
        pr_descriptions.remember('Org', 7, 'Fix it now.', record, title='[A] Old')
        self.assertEqual(pr_descriptions.titles('org', 7, record), {pr_descriptions.fingerprint('[A] Old')})

    def test_a_reviewed_title_or_description_replaces_only_its_own_fingerprint(self):
        record = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'record.json'
        pr_descriptions.remember('Org', 7, 'Ours.', record, title='[A] Ours')
        pr_descriptions.reviewed('Org', 7, title='[A] His', path=record)
        self.assertEqual(pr_descriptions.written('org', 7, record), {pr_descriptions.fingerprint('Ours.')})
        self.assertEqual(pr_descriptions.titles('org', 7, record), {pr_descriptions.fingerprint('[A] His')})
        pr_descriptions.reviewed('Org', 7, description='His.', path=record)
        self.assertEqual(pr_descriptions.written('org', 7, record), {pr_descriptions.fingerprint('His.')})
        self.assertEqual(pr_descriptions.titles('org', 7, record), {pr_descriptions.fingerprint('[A] His')})


if __name__ == '__main__':
    unittest.main()

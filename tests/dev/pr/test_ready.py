"""Tests for `dev pr ready`, the read-only final look at one PR."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from dev_cli.dev import work
from dev_cli.dev.pr import ready

HEAD, MERGE, OLD_MERGE = 'a1' * 20, 'c8' * 20, 'b2' * 20


def _pr(**fields):
    return {'pullRequestId': 17933248, 'title': 'Fix tests', 'status': 'active', 'isDraft': True,
            'mergeStatus': 'succeeded', 'targetRefName': 'refs/heads/main',
            'lastMergeSourceCommit': {'commitId': HEAD}, 'lastMergeCommit': {'commitId': MERGE}, **fields}


def _build(build_id, name, job=None, source=MERGE, result='succeeded', definition=7):
    return {'id': build_id, 'reason': 'pullRequest', 'status': 'completed', 'result': result, 'sourceVersion': source,
            'definition': {'id': definition, 'name': name}, 'templateParameters': {'BuildJobName': job} if job else {}}


def _evaluation(name, status='approved', definition=None, expired=False, not_current=False, kind='Build'):
    settings = {'displayName': name, **({'buildDefinitionId': definition} if definition else {})}
    return {'status': status, 'context': {'isExpired': expired, 'buildIsNotCurrent': not_current},
            'configuration': {'isBlocking': True, 'type': {'displayName': kind}, 'settings': settings}}


STATUS = {'id': 9, 'state': 'succeeded', 'iterationId': 2, 'description': 'Required Policies: 2 passed.',
          'context': {'name': 'Policy Service'}}
PASSING = [('pr-ssl', True, 'succeeded, run 3', 'run')]
COVERAGE = """## Review coverage

| Review | Reviewer | Head | Verdict |
| --- | --- | --- | --- |
| Business | Ada | `{head}` | Pass |
| Safety | Bea | `{head}` (re-pinned) | Pass |
| Safety, routing | S | Routing PR 17990951 at `480a882bd5` | Pass |
| Infra | N/A | `{head}` | N/A |
"""


class TestReady(unittest.TestCase):

    def test_a_service_check_counts_on_the_current_merge_or_when_every_status_accepts_it(self):
        builds = [_build(3, 'pr-ssl'), _build(2, 'pr-build-test', 'Win x64'),
                  _build(1, 'pr-build-test', 'Win x64', source=OLD_MERGE, result='failed'),
                  _build(4, 'pr-build-test', 'Mac ARM64', source=OLD_MERGE),
                  _build(5, 'EoL normalization', definition=99)]
        evaluations = [_evaluation('EoL normalization', definition=99, not_current=True)]
        stale = {**STATUS, 'id': 10, 'state': 'pending', 'description': 'Required Policies: 1 expired.'}
        found = ready.checks(_pr(), evaluations, builds, [STATUS, stale], [{'id': 1}, {'id': 2}])
        self.assertEqual(found, [
            ('EoL normalization', True, 'approved on an older target merge, still accepted', 'policy'),
            ('pr-ssl', True, 'succeeded, run 3', 'run'), ('pr-build-test (Win x64)', True, 'succeeded, run 2', 'run'),
            ('pr-build-test (Mac ARM64)', False, f'succeeded on an older merge {OLD_MERGE[:10]}, not current, run 4',
             'run'),
            ('Policy Service', False, 'pending: Required Policies: 1 expired.', 'status')])
        self.assertEqual(ready.verdict(_pr(), found, [], None),
                         f'pr-build-test (Mac ARM64) is succeeded on an older merge {OLD_MERGE[:10]}, not current, '
                         'run 4')
        # 17871204: an older-merge prism run the service's own status, on the newest iteration, accepts.
        accepted = ready.checks(_pr(), evaluations, builds, [STATUS], [{'id': 1}, {'id': 2}])
        self.assertEqual(accepted[3], ('pr-build-test (Mac ARM64)', True, f'succeeded on an older merge '
                                       f'{OLD_MERGE[:10]}, accepted: every status passes on the newest iteration, '
                                       'run 4', 'run'))
        expired = ready.checks(_pr(), [_evaluation('Validation', definition=8, expired=True)], [], [{**STATUS,
                               'iterationId': 1}], [{'id': 1}, {'id': 2}])
        self.assertEqual([passed for _, passed, _, _ in expired], [False, False])
        self.assertEqual(expired[1][2], 'succeeded: Required Policies: 2 passed. (iteration 1, not 2)')

    def test_an_optional_policys_own_report_from_an_older_iteration_is_listed_but_does_not_count(self):
        # 17871264: the optional rolling test's coverage status from iteration 1; the head is on iteration 2, and the
        # test reruns only when queued by hand. Its run is gone to retention, so its name comes from the definition.
        optional = _evaluation('Integration Tests', definition=86)
        optional['configuration']['isBlocking'] = False
        evaluations = [optional, _evaluation('Validation', definition=8)]
        definitions = {86: {'name': 'Rolling Test'}}

        def get(url):
            number = int(url.split('/definitions/')[1].split('?')[0])
            if number not in definitions:
                raise ready.ado_client.AdoError('ADO GET failed (404)', 404)
            return definitions[number]
        with patch.object(ready.ado_client, 'ado_get_json', side_effect=get) as read:
            names = ready.optional_pipelines('o', 'p', evaluations)
            self.assertEqual(names, {'rolling test'})
            self.assertEqual(read.call_count, 1)  # the blocking policy's definition is never read
            del definitions[86]
            self.assertEqual(ready.optional_pipelines('o', 'p', evaluations), set())  # unreadable: it keeps counting
        builds = [_build(3, 'pr-ssl', source=OLD_MERGE), _build(6, 'Validation', definition=8)]
        coverage = {'id': 11, 'state': 'notApplicable', 'iterationId': 1, 'description': 'Coverage not applicable',
                    'context': {'genre': 'rolling test', 'name': 'codecoverage'}}

        def found(*statuses):
            return ready.checks(_pr(), evaluations, builds, list(statuses), [{'id': 1}, {'id': 2}], optional=names)
        self.assertIn(('rolling test/codecoverage', True, 'notApplicable: Coverage not applicable (iteration 1, not 2; '
                       "an optional policy's run, not required)", 'status'), found(STATUS, coverage))
        self.assertTrue(all(passed for _, passed, _, _ in found(STATUS, coverage)))
        self.assertTrue(found(STATUS, {**coverage, 'state': 'failed'})[-1][1])
        # On the newest iteration it counts as before, and a blocking pipeline's old report still doesn't pass.
        self.assertFalse(found(STATUS, {**coverage, 'state': 'failed', 'iterationId': 2})[-1][1])
        self.assertFalse(found(STATUS, {**coverage, 'context': {'genre': 'validation', 'name': 'codecoverage'}})[-1][1])
        # Alone, it can't accept another service's run on an older merge.
        self.assertIn(('pr-ssl', False, f'succeeded on an older merge {OLD_MERGE[:10]}, not current, run 3', 'run'),
                      found(coverage))

    def test_a_path_filtered_policys_old_run_and_reports_are_listed_but_do_not_count(self):
        # 17809441: after a push, the diff touches only service/, so ADO no longer evaluates two policies path-filtered
        # to sync/ files: sync-checks (202287) and Sync Validation (35537, the "Sync PR validation" pipeline). Their run
        # and coverage reports from iteration 5 still read as not ready on iteration 17.
        evaluations = [_evaluation('Service validation', definition=58946)]
        configurations = [
            {'isEnabled': True, 'settings': {'buildDefinitionId': 202287,
                                             'filenamePatterns': ['/sync/ci.yml']}},
            {'isEnabled': True, 'settings': {'buildDefinitionId': 35537, 'filenamePatterns': ['/sync/*']}},
            {'isEnabled': True, 'settings': {'buildDefinitionId': 58946, 'filenamePatterns': ['/service/*']}},
            {'isEnabled': False, 'settings': {'buildDefinitionId': 137595, 'filenamePatterns': ['/sync/*']}},
            {'isEnabled': True, 'settings': {'buildDefinitionId': 147718}},
        ]
        definitions = [{'id': 35537, 'name': 'Sync PR validation'}, {'id': 202287, 'name': 'sync-checks'}]
        pr = _pr(repository={'id': 'repo-id'}, targetRefName='refs/heads/master')

        def request(method, url):
            self.assertEqual(method, 'GET')
            if '/policy/configurations?' in url:
                self.assertIn('repositoryId=repo-id&refName=refs%2Fheads%2Fmaster&policyType=', url)
                return {'value': configurations}
            self.assertIn('/build/definitions?definitionIds=35537,202287&', url)
            return {'value': definitions}
        with patch.object(ready.ado_client, 'ado_request', side_effect=request):
            filtered = ready.path_filtered('o', 'p', pr, evaluations)
        self.assertEqual(filtered, ({35537, 202287}, {'sync pr validation', 'sync-checks'}))
        for failure in (ready.ado_client.AdoError('ADO GET failed (403)', 403), OSError('timed out')):
            with patch.object(ready.ado_client, 'ado_request', side_effect=failure):
                self.assertEqual(ready.path_filtered('o', 'p', pr, evaluations), (set(), set()))
        self.assertEqual(ready.path_filtered('o', 'p', _pr(), evaluations), (set(), set()))

        builds = [_build(166998035, 'sync-checks', source=OLD_MERGE, definition=202287),
                  _build(169628775, 'Service validation', definition=58946)]
        reports = [{**STATUS, 'iterationId': 17},
                   {'id': 10, 'state': 'succeeded', 'iterationId': 5, 'description': 'Coverage succeeded',
                    'context': {'genre': 'sync pr validation', 'name': 'codecoverage'}},
                   {'id': 11, 'state': 'notApplicable', 'iterationId': 5, 'description': 'Coverage not applicable',
                    'context': {'genre': 'sync-checks', 'name': 'codecoverage'}}]

        def found(runs=builds, **options):
            return ready.checks(pr, evaluations, runs, reports, [{'id': 5}, {'id': 17}], **options)
        before = found()
        self.assertEqual([name for name, passed, _, _ in before if not passed],
                         ['sync-checks', 'sync pr validation/codecoverage', 'sync-checks/codecoverage'])
        after = found(filtered=filtered)
        self.assertTrue(all(passed for _, passed, _, _ in after))
        self.assertIn(('sync-checks', True, f'succeeded on an older merge {OLD_MERGE[:10]}; its policy\'s '
                       'path filter leaves out this diff, not required, run 166998035', 'run'), after)
        self.assertIn(('sync pr validation/codecoverage', True, "succeeded: Coverage succeeded (iteration 5, not 17; "
                       "its policy's path filter leaves out this diff, not required)", 'status'), after)
        # A run of that pipeline on the current merge still counts, as before.
        current = [_build(169700000, 'sync-checks', result='failed', definition=202287)]
        self.assertIn(('sync-checks', False, 'failed, run 169700000', 'run'),
                      found(current, filtered=filtered))

    def test_a_status_whose_policy_keeps_older_iterations_passes_when_stale(self):
        # 18039668: the cg statuses from iteration 2 read as not ready on iteration 5, though their Status policies
        # don't invalidate on a source update, so ADO still accepts them.
        configurations = [
            {'isEnabled': True, 'settings': {'statusGenre': 'cg', 'statusName': 'ComponentGovernance',
                                             'invalidateOnSourceUpdate': False}},
            {'isEnabled': True, 'settings': {'statusName': 'Policy Service', 'invalidateOnSourceUpdate': True}},
            {'isEnabled': False, 'settings': {'statusGenre': 'cg', 'statusName': 'LicenseCheck',
                                              'invalidateOnSourceUpdate': False}},
        ]
        pr = _pr(repository={'id': 'repo-id'}, targetRefName='refs/heads/master')

        def request(method, url):
            self.assertIn(f'policyType={ready.STATUS_POLICY}', url)
            return {'value': configurations}
        with patch.object(ready.ado_client, 'ado_request', side_effect=request):
            lasting = ready.lasting_statuses('o', 'p', pr)
        self.assertEqual(lasting, {('cg', 'componentgovernance')})
        with patch.object(ready.ado_client, 'ado_request', side_effect=OSError('timed out')):
            self.assertEqual(ready.lasting_statuses('o', 'p', pr), frozenset())

        governance = {'id': 12, 'state': 'succeeded', 'iterationId': 2, 'description': 'Component Governance check',
                      'context': {'genre': 'cg', 'name': 'ComponentGovernance'}}
        license_check = {**governance, 'id': 13, 'context': {'genre': 'cg', 'name': 'LicenseCheck'}}

        def found(*statuses):
            return ready.checks(pr, [], [], list(statuses), [{'id': 2}, {'id': 5}], lasting=lasting)
        self.assertEqual(found(governance), [('cg/ComponentGovernance', True, 'succeeded: Component Governance check '
                                              '(iteration 2, not 5; its policy accepts a status from an older '
                                              'iteration)', 'status')])
        # A failed one still fails, and a policy that invalidates, or no lasting policy, still needs the newest.
        self.assertFalse(found({**governance, 'state': 'failed'})[0][1])
        self.assertFalse(found({**STATUS, 'iterationId': 2})[0][1])
        self.assertFalse(found(license_check)[0][1])
        # S-RLS-1: it vouches only for itself, never for another service's run on an older merge.
        run = [_build(4, 'prism', source=OLD_MERGE)]
        self.assertEqual(ready.checks(pr, [], run, [governance], [{'id': 2}, {'id': 5}], lasting=lasting)[0],
                         ('prism', False, f'succeeded on an older merge {OLD_MERGE[:10]}, not current, run 4', 'run'))
        self.assertTrue(ready.checks(pr, [], run, [governance, {**STATUS, 'iterationId': 5}], [{'id': 2}, {'id': 5}],
                                     lasting=lasting)[0][1])

    def test_a_blocking_policy_that_stops_completion_is_named_first(self):
        # 17871204: the missing vote, not a Prism run, is what stops it.
        evaluations = [_evaluation('RE Build and Test', definition=8),
                       _evaluation('', status='queued', kind='Minimum number of reviewers')]
        found = ready.checks(_pr(isDraft=False), evaluations, [_build(4, 'prism', source=OLD_MERGE)],
                             [{**STATUS, 'state': 'pending'}], [{'id': 2}])
        self.assertEqual(found[1], ('Minimum number of reviewers', False, 'queued', 'policy'))
        self.assertEqual(ready.verdict(_pr(isDraft=False), found, [], None), 'Minimum number of reviewers is queued')
        # S-RD-5: a conflicted PR isn't ready whatever else waits (James: "merge conflicts = pR not ready").
        self.assertEqual(ready.verdict(_pr(isDraft=False, mergeStatus='conflicts'), found, [], None),
                         'its merge status is conflicts')

    def test_a_coverage_row_at_an_older_head_holds_when_the_head_only_merged_the_target_since(self):
        rows = ('wip', work.coverage_rows(COVERAGE.format(head='e5' * 5)))
        self.assertEqual(ready.verdict(_pr(), PASSING, [], rows),
                         f'coverage Business (Ada) is at {"e5" * 5}, not head {HEAD[:10]}')
        self.assertIsNone(ready.verdict(_pr(), PASSING, [], rows, same=lambda pin: pin == 'e5' * 5))
        lines, _ = ready.report(_pr(), PASSING, [], rows, same=lambda pin: pin == 'e5' * 5)
        self.assertIn(f'  [OK] Business (Ada) at {"e5" * 5}: Pass (the head only merged the target since)', lines)

    def test_coverage_comes_from_the_section_for_this_pr_and_flags_a_row_not_at_the_head(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / 'wip').mkdir()
        link = '# Effort\n\n### Work items and PRs\n\n- https://dev.azure.com/o/p/_git/r/pullrequest/17933248\n\n'
        other = '## Review coverage\n\n| Box | Logic |\n| --- | --- |\n| A | Pass (Bea @ `d4d4d4d4d4`) |\n'
        (root / 'wip' / 'wip-other.md').write_text(link + other, encoding='utf-8')
        lists = {str(root / 'work.txt'): 'work'}

        def coverage(head):
            (root / 'wip' / 'wip-mine.md').write_text(link + COVERAGE.format(head=head), encoding='utf-8')
            return work.pr_coverage(17933248, {HEAD, 'e5' * 20}, lists)
        found = coverage(HEAD[:13])
        self.assertEqual(found[0], 'mine')
        self.assertIsNone(ready.verdict(_pr(), PASSING, [], found))
        lines, is_ready = ready.report(_pr(), PASSING, [], found)
        self.assertTrue(is_ready)
        self.assertIn('  [--] Safety, routing (S) at 480a882bd5: Pass (PR 17990951\'s row)', lines)
        self.assertEqual(lines[-1], 'verdict: ready for User')
        self.assertEqual(ready.verdict(_pr(), PASSING, [], coverage('e5' * 5)),
                         f'coverage Business (Ada) is at {"e5" * 5}, not head {HEAD[:10]}')
        self.assertEqual(work.coverage_rows(other), [('Bea', 'd4d4d4d4d4', 'Pass', frozenset(), None)])
        (root / 'wip' / 'wip-mine.md').unlink()
        self.assertIsNone(work.pr_coverage(17933248, {HEAD}, lists))

    def test_coverage_is_ready_only_with_a_passing_row_for_this_pr_for_each_required_review(self):
        # S-RD-1 and S-RD-2: each of these read "ready" before.
        def rows(*lines):
            return ('wip', work.coverage_rows('## Review coverage\n\n| Review | Reviewer | Head | Verdict | Findings |\n'
                                              '| --- | --- | --- | --- | --- |\n' + ''.join(f'{line}\n' for line in lines)))
        business = f'| Business | Ada | `{HEAD[:10]}` | Pass | none |'
        cited = f'| Safety | Bea | `{HEAD[:10]}` | Requested | waits on PR 17888917 merging first |'
        self.assertEqual(ready.verdict(_pr(), PASSING, [], rows(cited, business)), 'coverage Safety (Bea) is Requested')
        self.assertEqual(ready.verdict(_pr(), PASSING, [], rows('| Safety, logging | Bea | PR 200 at `9999999` | Pass | |')),
                         'no Review coverage row for this PR')
        reviews = ('Business', 'Safety', 'Hygiene')
        self.assertEqual(ready.verdict(_pr(), PASSING, [], rows(business), reviews), 'coverage has no Safety row')
        self.assertEqual(ready.verdict(_pr(), PASSING, [], ('wip', work.coverage_rows(COVERAGE.format(head=HEAD[:13]))),
                                       reviews), 'coverage has no Hygiene row')
        self.assertIsNone(ready.verdict(_pr(), PASSING, [], rows(
            business, business.replace('Business', 'Safety'), f'| Hygiene | Cy | `{HEAD[:10]}` | N/A | docs only |'),
            reviews))
        self.assertEqual(ready.verdict(_pr(), [], [], rows(business)), 'no required checks read')
        # S-RD-3: pr-ready's own header names the column "Head SHA", and one row may cover two reviews.
        standard = work.coverage_rows('## Review coverage\n\n| Review | Reviewer | Head SHA | Verdict | Finding IDs |\n'
                                      f'| --- | --- | --- | --- | --- |\n| Business | Ada | `{HEAD}` | Pass | - |\n'
                                      f'| Safety and hygiene | Bea | `{HEAD[:12]}` | Pass | - |\n')
        self.assertEqual([row[1] for row in standard], [HEAD, HEAD[:12]])
        self.assertIsNone(ready.verdict(_pr(), PASSING, [], ('wip', standard), reviews))

    def test_a_wip_owning_several_prs_gives_each_its_own_coverage_rows(self):
        # 12-22: wip-mac-local-fallback holds 17961217's host-logging table, whose rows name no PR, with one routing row
        # for 17990951, whose other rows sit in a subsection naming it; dev pr ready read only the first table.
        host, route = 'ab' * 20, 'cd' * 20
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / 'wip').mkdir()
        head = '| Review | Reviewer | Head | Verdict | Findings |\n| --- | --- | --- | --- | --- |\n'
        (root / 'wip' / 'wip-mac.md').write_text(
            '# Mac\n\n### Work items and PRs\n\n- https://dev.azure.com/o/p/_git/r/pullrequest/100\n'
            '- https://dev.azure.com/o/p/_git/r/pullrequest/200\n\n## Review coverage\n\n' + head
            + ''.join(f'| {review}, host logging | {who} | `{host}` | Pass | none |\n'
                      for review, who in (('Business', 'Ada'), ('Safety', 'Bea'), ('Hygiene', 'Cy')))
            + f'| Safety, routing | Bea | PR 200 at `{route[:10]}` | Pass | none |\n\n### Routing review (PR 200)\n\n'
            + head + f'| Business, routing | Ada | `{route}` | Pass | none |\n| Hygiene, routing | Cy | `{route}` | Pass | |\n'
            + '\n| Measure | Value |\n| --- | --- |\n| wait | 3m |\n\n## Earlier reviews\n\n' + head
            + f'| Safety, old | Bea | `{"ef" * 20}` | Findings | S-1 |\n', encoding='utf-8')
        lists, reviews = {str(root / 'work.txt'): 'work'}, ('Business', 'Safety', 'Hygiene')
        for pr_id, pin in ((200, route), (100, host)):
            pr = _pr(pullRequestId=pr_id, lastMergeSourceCommit={'commitId': pin})
            coverage = work.pr_coverage(pr_id, {pin}, lists)
            self.assertIsNone(ready.verdict(pr, PASSING, [], coverage, reviews))
            self.assertEqual(len(coverage[1]), 6)  # neither the measure table nor the earlier reviews
        lines, _ = ready.report(pr, PASSING, [], work.pr_coverage(100, {host}, lists))
        self.assertIn(f"  [--] Business, routing (Ada) at {route}: Pass (PR 200's row)", lines)
        lines, _ = ready.report(_pr(pullRequestId=200, lastMergeSourceCommit={'commitId': route}), PASSING, [],
                                work.pr_coverage(200, {route}, lists))
        self.assertIn(f"  [--] Business, host logging (Ada) at {host}: Pass (pins another PR's commit)", lines)
        # S-RD-6: a failing unnamed row at a commit that isn't the PR's still blocks, and a heading naming two PRs
        # credits neither.
        rows = work.coverage_rows(head + f'| Safety | Bea | `{"0f" * 20}` | Requested | |\n\n### Review of PR 300 '
                                         f'(stacked on PR 400)\n\n{head}| Business | Ada | `{route}` | Pass | |\n')
        self.assertEqual([row[3] for row in rows], [frozenset(), frozenset()])
        with patch.object(work, 'coverage_rows', return_value=rows):
            failing = work.pr_coverage(200, {route}, lists)
        self.assertEqual(ready.verdict(_pr(pullRequestId=200, lastMergeSourceCommit={'commitId': route}), PASSING, [],
                                       failing), 'coverage Safety (Bea) is Requested')

    def test_an_escaped_pipe_stays_in_its_cell_and_a_malformed_row_blocks_at_its_wip_line(self):
        # 12-23: on 18002139 a valid `\|` in a findings cell dropped the reviewer's rows without a word, so a Revise row
        # there read green; `&#124;` kept them.
        head = '| Review | Reviewer | Head | Verdict | Findings |\n| --- | --- | --- | --- | --- |\n'

        def row(review, findings, verdict='Pass'):
            return f'| {review} | Cy | `{HEAD[:10]}` | {verdict} | {findings} |\n'

        def section(*lines):
            return '## Review coverage\n\n' + head + ''.join(lines)
        for bar in ('/', '&#124;', '\\|'):
            with self.subTest(bar=bar):
                self.assertEqual(work.coverage_rows(section(row('Hygiene', f'`git (fetch{bar}checkout)`'))),
                                 [('Hygiene (Cy)', HEAD[:10], 'Pass', frozenset(), 'Hygiene')])
                self.assertFalse(work.unreviewed_coverage(section(row('Hygiene', f'`a{bar}b`'))))
        reviews, escaped = ('Business', 'Hygiene'), row('Hygiene', '`git (fetch\\|checkout) (?!-q )`')
        self.assertIsNone(ready.verdict(_pr(), PASSING, [], ('wip', work.coverage_rows(
            section(row('Business', 'none'), escaped))), reviews))
        self.assertEqual(ready.verdict(_pr(), PASSING, [], ('wip', work.coverage_rows(
            section(row('Business', 'none'), escaped.replace('Pass', 'Revise')))), reviews),
            'coverage Hygiene (Cy) is Revise')
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / 'wip').mkdir()
        lists, broken = {str(root / 'work.txt'): 'work'}, row('Hygiene', '`git (fetch|checkout)`')
        text = ('# Effort\n\n### Work items and PRs\n\n- https://dev.azure.com/o/p/_git/r/pullrequest/17933248\n\n'
                + section(row('Business', 'none'), broken, row('Safety, PR 200', '`a|b`')))
        (root / 'wip' / 'wip-mine.md').write_text(text, encoding='utf-8')
        line = text.splitlines().index(broken.rstrip('\n')) + 1
        coverage = work.pr_coverage(17933248, {HEAD}, lists)
        self.assertEqual(ready.verdict(_pr(), PASSING, [], coverage, reviews),
                         f'coverage Hygiene is Malformed: 6 cells for 5 columns at wip-mine.md:{line}')
        lines, _ = ready.report(_pr(), PASSING, [], coverage, reviews)
        self.assertIn(f'  [X] Hygiene at no head: Malformed: 6 cells for 5 columns at wip-mine.md:{line}', lines)
        self.assertIn(f"  [--] Safety, PR 200 at no head: Malformed: 6 cells for 5 columns at wip-mine.md:{line + 1} "
                      "(PR 200's row)", lines)

    def test_a_wip_linking_the_pr_whose_header_cant_be_read_is_named_and_blocks(self):
        # 12-23 13:39: a waits line with two groups made the WIP's header unreadable, and `dev pr ready` read "no Review
        # coverage section" for its four PRs.
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / 'wip').mkdir()
        lists, link = {str(root / 'work.txt'): 'work'}, '- https://dev.azure.com/o/p/_git/r/pullrequest/17933248\n\n'
        waits = '- User waits: 18000295 since 2026-12-23 10:38; 17933248 since 2026-12-23 13:39\n'
        (root / 'wip' / 'wip-scope.md').write_text(
            '# Scope\n\n## Work tracking\n\n- Priority: P1\n- Owner: Ada\n- State: active\n- Impact: unproven\n'
            f'{waits}\n## Plan\n\n### Work items and PRs\n\n{link}{COVERAGE.format(head=HEAD)}', encoding='utf-8')
        coverage = work.pr_coverage(17933248, {HEAD}, lists)
        why = ready.verdict(_pr(), PASSING, [], coverage)
        self.assertRegex(why, r"^coverage wip-scope\.md is Unreadable: its tracking header can't be read \(Work "
                              r'tracking User waits must be ')
        lines, is_ready = ready.report(_pr(), PASSING, [], coverage)
        self.assertFalse(is_ready)
        self.assertEqual(lines[lines.index('coverage (scope):') + 1],
                         f"  [X] wip-scope.md at no head: {why.removeprefix('coverage wip-scope.md is ')}")
        (root / 'wip' / 'wip-mine.md').write_text(f'# Effort\n\n### Work items and PRs\n\n{link}'
                                                  + COVERAGE.format(head=HEAD), encoding='utf-8')
        coverage = work.pr_coverage(17933248, {HEAD}, lists)
        self.assertEqual((coverage[0], len(coverage[1])), ('mine', 5))
        self.assertEqual(ready.verdict(_pr(), PASSING, [], coverage), why)

    def test_the_verdict_names_the_first_thing_that_isnt_ready(self):
        coverage = ('wip', work.coverage_rows(COVERAGE.format(head=HEAD[:13])))
        failing = [('pr-ssl', False, 'failed, run 3', 'run')]
        self.assertEqual(ready.verdict(_pr(mergeStatus='conflicts'), failing, [{}], coverage),
                         'its merge status is conflicts')
        self.assertEqual(ready.verdict(_pr(), failing, [{}], coverage), 'pr-ssl is failed, run 3')
        threads = ready.active_threads([{'status': 'active', 'comments': [{'commentType': 'text'}]},
                                        {'status': 'active', 'comments': [{'commentType': 'system'}]},
                                        {'status': 'fixed', 'comments': [{'commentType': 'text'}]}])
        self.assertEqual(ready.verdict(_pr(), PASSING, threads, coverage), '1 active thread')
        self.assertEqual(ready.verdict(_pr(), PASSING, [], None),
                         'no Review coverage section for this PR in an active WIP')


if __name__ == '__main__':
    unittest.main()

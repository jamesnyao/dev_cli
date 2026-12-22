"""Tests for the read-only join of local tracking with Azure DevOps."""

from datetime import date
from pathlib import Path
import tempfile
import unittest

from dev_cli.dev import work
from dev_cli.dev.work import join

TODAY = date(2026, 12, 15)
CURRENT = 'Platform\\26-C5\\S6'
WORK = """# Work In Progress

(1) Live effort - id: live-effort - owner: Ada
(2) Old sprint effort - id: old-sprint - owner: Ada
(3) Backlog
- Parked work - id: parked
- Shipped but open - id: shipped-open

# Work Done since > Last Connect 12-1

2026-12-10 Finished work. Impact: unproven - id: finished
"""


def wip(primary=None, prs=(), owner='Ada', nested=None, state='active', kind=None):
    lines = ['# An effort', '']
    lines += [f'Nested under {nested}', ''] if nested else []
    if owner or state == 'backlog':
        lines += ['## Work tracking', '', *(['- Priority: P1'] if state != 'backlog' else []),
                  *([f'- Owner: {owner}'] if owner else []), f'- State: {state}', '- Impact: unproven',
                  *([f'- Kind: {kind}'] if kind else []), '']
    lines += ['## Design and goals', '', '#### Work items and PRs', '']
    if primary:
        lines.append(f'- Primary work item: https://dev.azure.com/contoso/Platform/_workitems/edit/{primary}')
    lines += [f'- PR: https://dev.azure.com/contoso/Platform/_git/{repo}/pullrequest/{pr_id}' for repo, pr_id in prs]
    return '\n'.join(lines) + '\n'


class Reads:
    def __init__(self, items, prs=(), cohort=(), leaves=((CURRENT, date(2026, 12, 7), date(2026, 12, 20)),)):
        self.data, self.prs, self.ids, self.leaves = items, list(prs), list(cohort), list(leaves)
        self.fail = None

    def items(self, ids):
        if self.fail:
            raise OSError(self.fail)
        return {item: self.data[item] for item in ids if item in self.data}

    def iterations(self):
        return self.leaves

    def cohort(self):
        return self.ids

    def authored_prs(self):
        return self.prs


def item(kind, state, iteration=CURRENT, parent=None, text=''):
    return {'type': kind, 'state': state, 'iteration': iteration, 'parent': parent, 'text': text}


def pr(pr_id, *refs, draft=False, repo='repo', base=None):
    return {'id': pr_id, 'repository': repo, 'draft': draft, 'workItems': list(refs), 'base': base}


class TestWorkJoin(unittest.TestCase):

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / 'wip').mkdir()
        (self.root / 'work.txt').write_text(WORK, encoding='utf-8')
        self.write('live-effort', wip(200, prs=[('repo', 11), ('other-repo', 12)]))
        self.write('old-sprint', wip(210))
        self.write('parked', wip(220, owner=None))
        self.write('shipped-open', wip(230, owner=None))
        self.items = {
            100: item('Deliverable', 'Completed'), 200: item('Deliverable', 'Started'),
            210: item('Bug', 'Active', iteration='Platform\\26-C5\\S5'), 220: item('Bug', 'Active', iteration=None),
            230: item('Deliverable', 'Completed'), 301: item('Task', 'Completed', parent=100),
            302: item('Task', 'Started', parent=200), 401: item('Bug', 'Active'),
        }

    def write(self, entry_id, text):
        (self.root / 'wip' / f'wip-{entry_id}.md').write_text(text, encoding='utf-8')

    def run_join(self, reads, excluded=frozenset()):
        report = work.Report()
        join.check(report, self.root / 'work.txt', 'contoso', 'Platform', reads, today=TODAY, excluded=excluded)
        return [line.split(': ', 1)[1] for line in report.lines]

    def rules(self, lines, rule):
        return [line for line in lines if line.startswith(f'{rule} ')]

    def test_row_states_and_the_current_iteration_follow_each_items_native_type(self):
        lines = self.run_join(Reads(self.items))
        self.assertEqual(self.rules(lines, 'ITERATION'),
                         ['ITERATION old-sprint item 210 is in Platform\\26-C5\\S5, not the current Platform\\26-C5\\S6'])
        self.assertEqual(self.rules(lines, 'STATE'),
                         ['STATE shipped-open is a backlog row but its Deliverable 230 is Completed'])
        # A Resolved Bug or a Cut Deliverable is not shipped, so it can't sit under Done.
        (self.root / 'finished.md').write_text(wip(240), encoding='utf-8')
        for state, kind in (('Resolved', 'Bug'), ('Cut', 'Deliverable')):
            with self.subTest(state=state):
                self.items[240] = item(kind, state)
                self.assertIn(f'STATE finished is a done row but its {kind} 240 is {state}',
                              self.run_join(Reads(self.items)))

    def test_pr_listing_and_native_links_are_checked_independently(self):
        prs = [pr(11, 301, 302), pr(12, 301, repo='other-repo'), pr(13), pr(14, 401), pr(15, 999)]
        lines = self.run_join(Reads(self.items, prs))
        # 11 keeps a closed historical Task beside the valid one under the active successor Deliverable.
        self.assertFalse([line for line in lines if 'PR 11 ' in line])
        self.assertIn("LINK active PR 12 links only closed or cut items; it links Task 301 (Completed)", lines)
        self.assertIn('UNLISTED active PR 13 (repo) is not listed under Work items and PRs in any WIP', lines)
        self.assertIn('LINK active PR 13 has no linked work item', lines)
        self.assertEqual([line for line in lines if 'PR 14 ' in line],
                         ['UNLISTED active PR 14 (repo) is not listed under Work items and PRs in any WIP'])
        self.assertIn('UNKNOWN active PR 15 links a work item (or parent) that was not readable', lines)

    def test_a_listed_pr_must_link_a_task_under_its_own_efforts_deliverable(self):
        self.items[303] = item('Task', 'Started', parent=100)
        self.items[100] = item('Deliverable', 'Started')
        lines = self.run_join(Reads(self.items, [pr(11, 303)]))
        self.assertIn("LINK active PR 11 links no Task under live-effort's open Deliverable 200; "
                      'it links Task 303 (Started)', lines)

    def test_nested_wips_join_their_parent_and_bad_nesting_or_duplicates_are_reported(self):
        self.write('stack-layer', wip(prs=[('repo', 21)], owner=None, nested='live-effort'))
        self.write('lost-layer', wip(prs=[('repo', 22)], owner=None, nested='no-such-effort'))
        self.write('headerless', wip(owner=None))
        self.write('parked', wip(220, owner=None, prs=[('repo', 11)]))
        lines = self.run_join(Reads(self.items, [pr(21, 302), pr(22, 302), pr(11, 302)]))
        self.assertFalse([line for line in lines if 'PR 21 ' in line])
        self.assertIn('UNLISTED active PR 22 (repo) is not listed under Work items and PRs in any WIP', lines)
        self.assertIn('NESTED parent no-such-effort does not lead to a work.txt row (missing or cyclic)', lines)
        self.assertIn('UNCLASSIFIED headerless WIP with no work.txt row and no "Nested under <id>" line', lines)
        self.assertIn('DUPLICATE active PR 11 is listed by live-effort, parked; one effort owns it, others cite it '
                      'outside Work items and PRs', lines)
        self.write('cycle-a', wip(owner=None, nested='cycle-b'))
        self.write('cycle-b', wip(owner=None, nested='cycle-a'))
        self.assertEqual(len(self.rules(self.run_join(Reads(self.items)), 'NESTED')), 3)

    def test_a_milestone_kept_in_its_parents_folder_joins_that_parent(self):
        for folder, name, pr_id in (('live-effort', 'milestone', 23), ('no-such-effort', 'orphan', 24)):
            (self.root / 'wip' / folder).mkdir()
            (self.root / 'wip' / folder / f'wip-{name}.md').write_text(wip(prs=[('repo', pr_id)], owner=None),
                                                                       encoding='utf-8')
        lines = self.run_join(Reads(self.items, [pr(23, 302), pr(24, 302)]))
        self.assertFalse([line for line in lines if 'PR 23 ' in line])
        self.assertIn('UNLISTED active PR 24 (repo) is not listed under Work items and PRs in any WIP', lines)
        self.assertIn('NESTED parent no-such-effort does not lead to a work.txt row (missing or cyclic)', lines)

    def test_drafts_need_a_confirmed_owner_in_their_owning_wip(self):
        self.write('parked', wip(220, owner=None, prs=[('repo', 31)]))
        lines = self.run_join(Reads(self.items, [pr(31, 401, draft=True), pr(11, 302, draft=True)]))
        self.assertEqual(self.rules(lines, 'OWNER'), ["OWNER draft PR 31 has no confirmed owner in parked's WIP"])

    def test_a_backlog_wip_needs_an_owner_only_for_a_retained_draft(self):
        self.write('parked', wip(220, prs=[('repo', 31)], state='backlog'))
        self.write('shipped-open', wip(230, owner=None, prs=[('repo', 32)], state='backlog'))
        reads = Reads(self.items, [pr(31, 220, draft=True), pr(32, 230, draft=True)])
        self.assertEqual(self.rules(self.run_join(reads), 'OWNER'),
                         ["OWNER draft PR 32 has no confirmed owner in shipped-open's WIP"])
        self.write('shipped-open', wip(230, owner=None, state='backlog'))
        self.assertEqual(self.rules(self.run_join(Reads(self.items, [pr(31, 220, draft=True)])), 'OWNER'), [])

    def test_open_fix_squad_prs_are_capped_and_an_unclassified_origin_is_never_a_free_slot(self):
        self.write('live-effort', wip(200, prs=[('repo', 11), ('repo', 12), ('repo', 13)], kind='fix-squad'))
        self.write('stack-layer', wip(prs=[('repo', 14)], owner=None, nested='live-effort'))
        self.write('old-sprint', wip(210, prs=[('repo', 15)], kind='team-found'))
        prs = [pr(11, 302), pr(12, 302, draft=True), pr(13, 302), pr(14, 302), pr(15, 210)]
        self.assertEqual(self.rules(self.run_join(Reads(self.items, prs)), 'FIXSQUAD'), [])
        self.write('parked', wip(220, prs=[('repo', 16)]))
        lines = self.run_join(Reads(self.items, [*prs, pr(16, 220)]))
        self.assertEqual(self.rules(lines, 'KIND'), ['KIND parked has an active PR but no Kind (fix-squad, '
                                                     'team-found, requested); its PRs count as unknown toward the '
                                                     'fix-squad cap'])
        self.assertEqual(self.rules(lines, 'FIXSQUAD'), [
            'FIXSQUAD HOLD: 4 open fix-squad PRs (11, 12, 13, 14) and 1 of unknown origin (16) reach the cap of 5; '
            'no new fix-squad proposal until one lands and the confirmed count is below 5'])
        self.write('parked', wip(220, prs=[('repo', 16), ('repo', 17)], kind='fix-squad'))
        lines = self.run_join(Reads(self.items, [*prs, pr(16, 220), pr(17, 220), pr(18, 220)]))
        self.assertEqual(self.rules(lines, 'KIND'), [])
        self.assertEqual(self.rules(lines, 'FIXSQUAD'), [
            'FIXSQUAD OVER CAP: 6 open fix-squad PRs (11, 12, 13, 14, 16, 17) and 1 of unknown origin (18) exceed '
            'the cap of 5; no new fix-squad proposal until one lands and the confirmed count is below 5'])

    def test_every_work_items_and_prs_section_lists_prs_and_a_stack_split_across_efforts_is_reported(self):
        link = 'https://dev.azure.com/contoso/Platform/_git/repo/pullrequest/{}'
        self.write('old-sprint', wip(210) + f'\n##### Writer stack work items and PRs\n\n- {link.format(41)}\n'
                                            f'- {link.format(11)}\n')
        prs = [pr(11, 302), pr(41, 210), pr(42, 210, base=41), pr(43, 302, base=42)]
        self.write('live-effort', wip(200, prs=[('repo', 11), ('repo', 43)]))
        lines = self.run_join(Reads(self.items, prs))
        self.assertEqual(self.rules(lines, 'UNLISTED'),
                         ['UNLISTED active PR 42 (repo) is not listed under Work items and PRs in any WIP'])
        self.assertIn('DUPLICATE active PR 11 is listed by live-effort, old-sprint; one effort owns it, others cite it '
                      'outside Work items and PRs', lines)
        self.assertEqual(self.rules(lines, 'STACK'), [
            'STACK one native stack is listed by live-effort (43); old-sprint (41); one effort owns a stack, or the '
            'upper effort records "Stacked on <id>"'])
        self.write('live-effort', 'Stacked on old-sprint\n\n' + wip(200, prs=[('repo', 11), ('repo', 43)]))
        self.assertEqual(self.rules(self.run_join(Reads(self.items, prs)), 'STACK'), [])

    def test_an_active_row_waiting_on_its_rollout_accepts_only_its_resolved_bug(self):
        self.items[200] = item('Bug', 'Resolved', iteration='Platform\\26-C5\\S5')
        self.assertIn('STATE live-effort is a active row but its Bug 200 is Resolved', self.run_join(Reads(self.items)))
        for header in ("- State: waiting\n- Waiting on: rollout (Staging) since 2026-12-15 09:00", '- State: shipped'):
            self.write('live-effort', wip(200).replace('- State: active', header))
            for state in ('Resolved', 'Closed', 'Removed'):
                with self.subTest(header=header, state=state):
                    self.items[200] = item('Bug', state, iteration='Platform\\26-C5\\S5')
                    lines = self.run_join(Reads(self.items))
                    if state == 'Resolved':
                        self.assertFalse([line for line in lines if 'live-effort' in line and 'Bug 200' in line], lines)
                        self.assertFalse([line for line in lines if 'live-effort item 200' in line], lines)
                    else:
                        self.assertIn(f'STATE live-effort is a active row but its Bug 200 is {state}', lines)

    def test_an_effort_whose_primary_is_a_bug_accepts_a_task_per_pr_under_it(self):
        self.write('old-sprint', wip(210, prs=[('repo', 61), ('repo', 62), ('repo', 63)]))
        self.items.update({601: item('Task', 'Started', parent=210), 602: item('Task', 'Started', parent=210),
                           603: item('Task', 'Started', parent=200)})
        lines = self.run_join(Reads(self.items, [pr(61, 601), pr(62, 602), pr(63, 603)]))
        self.assertFalse([line for line in lines if 'PR 61 ' in line or 'PR 62 ' in line], lines)
        self.assertFalse(self.rules(lines, 'SHARED'))
        self.assertIn("LINK active PR 63 links neither old-sprint's open Bug 210 nor a Task under it; "
                      'it links Task 603 (Started)', lines)

    def test_an_open_item_linked_by_two_active_prs_is_shared(self):
        self.write('live-effort', wip(200, prs=[('repo', 11), ('repo', 12), ('repo', 13), ('repo', 14)]))
        prs = [pr(11, 302), pr(12, 302, 200), pr(13, 401), pr(14, 301, 200)]
        lines = self.rules(self.run_join(Reads(self.items, prs)), 'SHARED')
        self.assertEqual(lines, [
            'SHARED Deliverable 200 is linked by active PRs 12, 14; completing one completes it for all, so give each '
            'PR its own Task or Bug',
            'SHARED Task 302 is linked by active PRs 11, 12; completing one completes it for all, so give each PR its '
            'own Task or Bug'])
        self.assertFalse([line for line in lines if '401' in line or '301' in line])
        lines = self.rules(self.run_join(Reads(self.items, [*prs, pr(15, 401, 301)])), 'SHARED')
        self.assertIn('SHARED Bug 401 is linked by active PRs 13, 15; completing one completes it for all, so give each '
                      'PR its own Task or Bug', lines)
        self.assertFalse([line for line in lines if '301' in line])

    def test_excluded_prs_are_skipped_by_their_canonical_identity_only(self):
        excluded = join.excluded_prs(['https://dev.azure.com/contoso/Platform/_git/Repo/pullrequest/51'])
        lines = self.run_join(Reads(self.items, [pr(51, draft=True), pr(51, repo='other-repo')]), excluded)
        self.assertEqual([line for line in lines if ' 51 ' in line], [
            'UNLISTED active PR 51 (other-repo) is not listed under Work items and PRs in any WIP',
            'LINK active PR 51 has no linked work item'])
        for urls in ('https://dev.azure.com/contoso/Platform/_git/repo/pullrequest/51',
                     ['https://github.com/contoso/repo/pull/51'], [51]):
            with self.subTest(urls=urls), self.assertRaisesRegex(ValueError, 'workExcludePRs'):
                join.excluded_prs(urls)

    def test_linked_open_bugs_and_deliverables_need_more_than_one_short_sentence(self):
        long_sentence = 'Staging clusters send no pod inventory because no source enables the agent ' * 3
        self.items.update({
            200: item('Deliverable', 'Started', text='Ship it.'),  # the live effort's primary, one short sentence
            210: item('Bug', 'Active', iteration='Platform\\26-C5\\S5', text=long_sentence),
            220: item('Bug', 'Active', iteration=None, text='Symptom: X fails. Cause: Y.'),
            302: item('Task', 'Started', parent=200),
            401: item('Bug', 'Active'),  # linked from an active PR, empty
            230: item('Deliverable', 'Completed')})  # closed, never flagged
        lines = self.rules(self.run_join(Reads(self.items, [pr(11, 302), pr(31, 401)])), 'DESCRIPTION')
        self.assertEqual(lines, [
            'DESCRIPTION Deliverable 200 has one short sentence: "Ship it." in its Description; '
            'add the symptom, evidence and cause (dev ado wi update)',
            'DESCRIPTION Bug 401 has nothing in its Description or Repro Steps; '
            'add the symptom, evidence and cause (dev ado wi update)'])

    def test_the_deliverable_cohort_matches_backlog_and_active_rows_both_ways(self):
        self.items.update({500: item('Deliverable', 'Proposed'), 501: item('Deliverable', 'Started'),
                           502: item('Deliverable', 'Committed'), 220: item('Deliverable', 'Proposed')})
        lines = self.run_join(Reads(self.items, cohort=[200, 220, 500, 501, 502]))
        self.assertEqual(self.rules(lines, 'COHORT'), ['COHORT Proposed Deliverable 500 has no Backlog row',
                                                        'COHORT Started Deliverable 501 has no active row',
                                                        'COHORT Committed Deliverable 502 has no row'])

    def test_rows_need_exactly_one_primary_item(self):
        self.write('old-sprint', wip())
        lines = self.run_join(Reads(self.items))
        self.assertIn('PRIMARY old-sprint needs exactly one primary work item line; found 0', lines)

    def test_failed_or_ambiguous_reads_are_unknown_never_a_pass(self):
        reads = Reads(self.items)
        reads.fail = 'timed out'
        self.assertEqual(self.run_join(reads)[-1], 'UNKNOWN could not read ADO, nothing verified live: timed out')
        del self.items[210]
        two = Reads(self.items, leaves=[(CURRENT, date(2026, 12, 7), date(2026, 12, 20)),
                                        ('Platform\\Other', date(2026, 12, 14), date(2026, 12, 16))])
        lines = self.run_join(two)
        self.assertIn('UNKNOWN 2 dated iterations contain today; iteration not verified', lines)
        self.assertIn('UNKNOWN old-sprint primary item 210 was not readable', lines)
        self.assertFalse(self.rules(lines, 'ITERATION'))

    def test_a_listing_under_the_wrong_repository_does_not_claim_the_pr(self):
        self.write('live-effort', wip(200, prs=[('wrong-repo', 11)]))
        lines = self.run_join(Reads(self.items, [pr(11, 302, repo='right-repo')]))
        self.assertIn('UNLISTED active PR 11 (right-repo) is not listed under Work items and PRs in any WIP', lines)

    def test_two_efforts_cannot_share_a_primary_item(self):
        self.write('old-sprint', wip(200))
        lines = self.run_join(Reads(self.items))
        self.assertIn('PRIMARY item 200 is the primary of live-effort, old-sprint; one effort owns it '
                      '(nest the others under it)', lines)

    def test_a_task_under_a_closed_deliverable_is_not_a_valid_link(self):
        self.items[304] = item('Task', 'Started', parent=100)
        lines = self.run_join(Reads(self.items, [pr(41, 304)]))
        self.assertIn('LINK active PR 41 links no Task under an open Deliverable or Bug, and no open Bug; '
                      'it links Task 304 (Started)', lines)

    def test_an_effort_whose_primary_is_a_task_accepts_prs_linking_that_task(self):
        self.write('live-effort', wip(302, prs=[('repo', 11)]))
        self.assertFalse([line for line in self.run_join(Reads(self.items, [pr(11, 302)])) if 'PR 11 ' in line])

    def test_items_without_a_state_or_type_are_unknown_not_open(self):
        self.items.update({306: item('Task', None, parent=200), 402: item('Bug', ''), 997: item(None, 'Proposed')})
        lines = self.run_join(Reads(self.items, [pr(43, 306), pr(44, 402)], cohort=[997]))
        self.assertIn('UNKNOWN active PR 43 links a work item (or parent) that was not readable', lines)
        self.assertIn('UNKNOWN active PR 44 links a work item (or parent) that was not readable', lines)
        self.assertIn('UNKNOWN cohort Deliverable 997 was not readable', lines)

    def test_a_malformed_ado_response_is_unknown(self):
        reads = Reads(self.items, [{'id': 51}])
        self.assertTrue(self.run_join(reads)[-1].startswith('UNKNOWN could not read ADO, nothing verified live: '
                                                            "'repository'"))

    def test_unreadable_cohort_items_and_parents_are_unknown(self):
        self.items[305] = item('Task', 'Started', parent=999)
        lines = self.run_join(Reads(self.items, [pr(42, 305)], cohort=[998]))
        self.assertIn('UNKNOWN cohort Deliverable 998 was not readable', lines)
        self.assertIn('UNKNOWN active PR 42 links a work item (or parent) that was not readable', lines)
        self.assertFalse([line for line in lines if line.startswith('LINK active PR 42')])


if __name__ == '__main__':
    unittest.main()

"""Tests for `dev work check`: work.txt, team ledger, and WIP rules on temporary folders."""

from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
import io
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import Mock, patch

from dev_cli.dev import work as work_check

WIP = '# x\n\n## Design and goals\n\n**Problem statement:** p\n\n**Brief description:** d\n\n### Invariants\n\n- i\n'
WORK = '''# Work In Progress

(1) Ship the thing - id: ship-thing - owner: Zeta
  - Milestone reached; waiting on review.

(2) Backlog
  - Later idea - id: later-idea
  - Untracked idea with no id

# Work Done since > Last Connect 11-30

Shipped the old thing. Impact: unproven - id: old-thing
'''
LEDGER = '''# Team ledger

Intro text.

# In Progress

- (P1) Build the tool - id: build-tool - owner: Iota
  - Status line.

# Published, closeout pending

# Backlog
- (P2) Someday - id: someday

# Done

- Finished - id: finished
'''


def rules(lines):
    """The rule names of findings, sorted."""
    return sorted(re.search(r': ([A-Z]+) ', line).group(1) for line in lines)


class TestWorkCheck(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / 'wip').mkdir()
        for wip in ('wip/wip-ship-thing', 'wip/wip-later-idea'):
            (self.root / f'{wip}.md').write_text(WIP, encoding='utf-8')
        (self.root / 'old-thing.md').write_text('# Old thing\n', encoding='utf-8')
        self.write('work.txt', WORK)
        (self.root / 'team').mkdir()
        self.write('team/ledger.txt', LEDGER)

    def write(self, name, text):
        (self.root / name).write_text(text, encoding='utf-8')

    def track(self, entry_id, title='New title', priority='P2', owner='Alfa', state='waiting', impact='unproven',
              waiting_on='User since 2026-12-01 09:00'):
        waiting = f'- Waiting on: {waiting_on}\n' if waiting_on and state == 'waiting' else ''
        header = (f'# {title}\n\n## Work tracking\n\n' + (f'- Priority: {priority}\n' if priority else '')
                  + (f'- Owner: {owner}\n' if owner else '') + f'- State: {state}\n- Impact: {impact}\n{waiting}\n')
        self.write(f'wip/wip-{entry_id}.md', header + WIP.split('\n\n', 1)[1])

    def test_lists_that_follow_the_rules_have_no_findings(self):
        self.assertEqual(work_check.check({self.root / 'work.txt': 'work',
                                           self.root / 'team' / 'ledger.txt': 'ledger'}), [])

    def test_work_txt_rules(self):
        self.write('work.txt', WORK.replace('(1) Ship the thing - id: ship-thing - owner: Zeta',
                                            '(1) Ship the thing - id: ship-thing - owner: Zeta\n\n(1) No id here\n'
                                            '(2) Again - id: ship-thing\n(3) Bad - id: Bad_Id\n'
                                            '(3) Gone - id: no-such-wip\nstray text')
                                    .replace('  - Milestone reached', '  - See https://x/pr/1 and 17809441; milestone')
                                    .replace('  - Untracked idea', '\u00a0 - Untracked idea')
                                    + '# Extra heading\n')
        lines = work_check.check({self.root / 'work.txt': 'work'})
        # The three entries after the first lack an owner.
        self.assertEqual(rules(lines), sorted(['ENTRY', 'ONE', 'ID', 'DOC', 'DOC', 'ENTRY', 'LINK', 'ENTRY', 'HEADING',
                                               'OWNER', 'OWNER', 'OWNER']))
        self.assertTrue(any('indent with spaces, not U+00A0' in line for line in lines))

    def test_ledger_rules(self):
        self.write('team/ledger.txt', LEDGER.replace('- (P1) Build the tool - id: build-tool - owner: Iota',
                                                     '- Build the tool - id: build-tool\n- Not an entry\n'
                                                     '- Link https://example.com - id: linked - owner: Alfa')
                                             .replace('# Published, closeout pending', '# Shipped'))
        (self.root / 'team' / 'wip').mkdir()
        (self.root / 'team' / 'wip' / 'wip-stray.md').write_text('# Old team WIP\n', encoding='utf-8')
        lines = work_check.check({self.root / 'team' / 'ledger.txt': 'ledger'}, orphans=True)
        # Backlog and Done need no owner, and Done needs no priority, so only the two In Progress entries lack one.
        # Ledger entries need no WIP, and WIPs beside the ledger are not checked.
        self.assertEqual(rules(lines), sorted(['OWNER', 'ENTRY', 'LINK', 'HEADING', 'PRIORITY', 'PRIORITY']))

    def test_a_heading_suffix_still_checks_its_ledger_section(self):
        self.write('team/ledger.txt', '# In Progress (2)\n- bad entry without id\n')
        self.assertEqual(rules(work_check.check({self.root / 'team' / 'ledger.txt': 'ledger'})), ['ENTRY'])

    def test_a_utf8_bom_does_not_hide_entries(self):
        broken = WORK.replace('id: ship-thing', 'id: no-such-wip')
        for name, kind, rule in (('work.txt', 'work', 'DOC'), ('team/ledger.txt', 'ledger', 'ID')):
            text = broken if kind == 'work' else LEDGER.replace('id: build-tool', 'id: Bad_Id')
            (self.root / name).write_bytes(b'\xef\xbb\xbf' + text.encode('utf-8'))
            with self.subTest(kind=kind):
                self.assertEqual(rules(work_check.check({self.root / name: kind})), [rule])

    def test_wip_opening_and_opt_in_orphans(self):
        (self.root / 'wip' / 'wip-ship-thing.md').write_text('# x\n\n## Status\n\n## Design and goals\n',
                                                             encoding='utf-8')
        (self.root / 'wip' / 'wip-later-idea.md').write_text(WIP.replace('### Invariants', '### Notes'),
                                                             encoding='utf-8')
        (self.root / 'wip' / 'wip-stray.md').write_text(WIP, encoding='utf-8')
        (self.root / 'wip' / 'wip-ship-thing-review-r1.md').write_text('review', encoding='utf-8')
        lists = {self.root / 'work.txt': 'work'}
        self.assertEqual(sorted(line.rsplit(': ', 1)[1] for line in work_check.check(lists)), [
            'OPENING Design and goals lacks ### Invariants',
            'OPENING the first section must be "## Design and goals"'])
        self.assertEqual([line for line in work_check.check(lists, orphans=True) if 'ORPHAN' in line],
                         [f"{self.root / 'wip' / 'wip-stray.md'}: ORPHAN no entry in work.txt"])

    def test_a_handed_off_wip_with_pending_review_coverage_is_flagged(self):
        coverage = ('\n### Review coverage\n\n| Box | Business logic | Evidence fit |\n| --- | --- | --- |\n'
                    '| Fetch | Pass | {cell} |\n\n## Tracking\n\n| Run | Pending |\n{handoff}')
        lists = {self.root / 'work.txt': 'work'}
        wip = self.root / 'wip' / 'wip-ship-thing.md'
        handed = '- Handed to Kappa for her final look.\n'
        for cell, handoff, expected in (('Pending (Beta)', handed, ['COVERAGE']), ('Not stated', handed, ['COVERAGE']),
                                        ('Pending (Beta)', '', []), ('Pass (Beta)', handed, []),
                                        ('**N/A**: untouched', handed, [])):
            with self.subTest(cell=cell, handoff=handoff):
                wip.write_text(WIP + coverage.format(cell=cell, handoff=handoff), encoding='utf-8')
                self.assertEqual(rules(work_check.check(lists)), expected)
        # A missing table, a header with no rows, or a row short of a cell is not reviewed either.
        short = coverage.format(cell='Pass', handoff=handed).replace('| Fetch | Pass | Pass |', '| Fetch | Pass |')
        for text in (WIP + '\n## Tracking\n\n' + handed, WIP + coverage.split('| Fetch')[0] + '\n' + handed,
                     WIP + short):
            with self.subTest(text=text[-80:]):
                wip.write_text(text, encoding='utf-8')
                self.assertEqual(rules(work_check.check(lists)), ['COVERAGE'])

    def test_a_one_row_per_review_table_is_judged_by_its_verdict_column(self):
        coverage = ('\n### Review coverage\n\n| Review | Reviewer | Head | Verdict | Findings |\n| --- | --- | --- | --- | --- |\n'
                    '| Business | Bea | abc123 | Pass | - |\n| Safety | Dee | abc123 | {verdict} | {findings} |\n\n'
                    '- Handed to Kappa for her final look.\n')
        lists = {self.root / 'work.txt': 'work'}
        wip = self.root / 'wip' / 'wip-ship-thing.md'
        for verdict, findings, expected in (('Pass', '-', []), ('**N/A**', 'none', []), ('Findings', 'S-1', ['COVERAGE'])):
            with self.subTest(verdict=verdict):
                wip.write_text(WIP + coverage.format(verdict=verdict, findings=findings), encoding='utf-8')
                self.assertEqual(rules(work_check.check(lists)), expected)

    def test_multi_pr_coverage_is_judged_in_the_handoff_section(self):
        lists = {self.root / 'work.txt': 'work'}
        wip = self.root / 'wip' / 'wip-ship-thing.md'
        table = '\n\n| Box | Business logic |\n| --- | --- |\n| Fetch | {cell} |\n'

        def write(handed_section):
            sections = [f'\n### Module PR 11 review coverage (Reviewer){table.format(cell="Pass")}',
                        f'\n### Stack PR 12 review coverage{table.format(cell="Waiting on staging")}']
            sections[handed_section] += '- Handed to Ada for her final look.\n'
            wip.write_text(WIP + ''.join(sections), encoding='utf-8')
            return rules(work_check.check(lists))

        self.assertEqual(write(0), [])
        self.assertEqual(write(1), ['COVERAGE'])
        wip.write_text(WIP + f'\n### Module PR 11 review coverage{table.format(cell="Pass")}'
                       f'\n### Stack PR 12 review coverage{table.format(cell="Pass")}'
                       '\n## Status\n\n- Handed to Ada for her final look.\n', encoding='utf-8')
        self.assertEqual(rules(work_check.check(lists)), ['COVERAGE'])
        # A nested author-handoff subsection, with its own table, stays inside its PR's coverage section.
        wip.write_text(WIP + f'\n### Module PR 11 review coverage{table.format(cell="Pass")}'
                       '\n#### Module PR 11 author fix-pr handoff\n\n| Check | State |\n| --- | --- |\n'
                       '| Policy | Waiting |\n\n- Handed to Ada for her final look.\n'
                       f'\n### Stack PR 12 review coverage{table.format(cell="Waiting on staging")}', encoding='utf-8')
        self.assertEqual(rules(work_check.check(lists)), [])
        # A PR's coverage subsection nested in an outer Review coverage section owns the handoff in it, not the
        # outer section's first table, which holds an earlier PR's Findings rows.
        wip.write_text(WIP + f'\n## Review coverage{table.format(cell="Findings: S-1")}'
                       f'\n### Review coverage: PR 13{table.format(cell="Pass")}\n'
                       '- Handed to Ada for her final look.\n', encoding='utf-8')
        self.assertEqual(rules(work_check.check(lists)), [])

    def test_active_owners_reads_work_in_progress_and_owned_ledger_sections(self):
        lists = {self.root / 'work.txt': 'work', self.root / 'team' / 'ledger.txt': 'ledger',
                 self.root / 'missing.txt': 'work'}
        self.assertEqual(work_check.active_owners(lists),
                         ({'zeta': ['ship-thing'], 'iota': ['build-tool']}, [self.root / 'missing.txt']))

    def test_a_blank_ledger_owner_is_a_malformed_entry_and_owns_nothing(self):
        self.write('team/ledger.txt', LEDGER.replace('- owner: Iota', '- owner:  '))
        ledger = {self.root / 'team' / 'ledger.txt': 'ledger'}
        self.assertEqual(rules(work_check.check(ledger)), ['ENTRY'])
        self.assertEqual(work_check.active_owners(ledger), ({}, []))

    def test_sync_projects_priority_title_owner_and_state_without_rewriting_history(self):
        path = self.root / 'work.txt'
        ledger = self.root / 'team' / 'ledger.txt'
        lists = {path: 'work', ledger: 'ledger'}
        prefix = b'\xef\xbb\xbf'
        work = WORK.replace('  - Milestone reached; waiting on review.', '  - active')
        path.write_bytes(prefix + work.replace('\n', '\r\n').encode())
        self.track('ship-thing', title='Ship the renamed thing')
        self.track('new-item', title='New work', priority='P1', owner='Iota', state='active', impact='12 fewer retries')
        expected = work.replace('(1) Ship the thing - id: ship-thing - owner: Zeta\n'
                                '  - active',
                                '(1) New work - id: new-item - owner: Iota\n  - active\n\n'
                                '(2) Ship the renamed thing - id: ship-thing - owner: Alfa\n  - waiting')
        self.assertIn('VIEW', rules(work_check.check(lists)))
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(work_check.sync(lists), [])
            self.assertEqual(work_check.sync(lists), [])
        self.assertEqual(path.read_bytes(), prefix + expected.replace('\n', '\r\n').encode())
        self.assertEqual(ledger.read_text(encoding='utf-8'), LEDGER)
        self.assertIn('Synced:', output.getvalue())
        self.assertIn('Unchanged:', output.getvalue())
        self.assertEqual(work_check.check(lists), [])

    def test_sync_updates_matched_title_preserving_milestones_and_a_clean_check(self):
        path = self.root / 'work.txt'
        original = WORK.replace('  - Milestone reached; waiting on review.',
                                '  - Milestone reached; waiting on review.\n'
                                '  - Verified both live consumers.\n'
                                '  - Rollout remains pending.')
        self.write('work.txt', original)
        self.track('ship-thing', title='Ship the renamed thing')
        with redirect_stdout(io.StringIO()):
            findings = work_check.sync({path: 'work'})
        expected = original.replace('(1) Ship the thing - id: ship-thing - owner: Zeta',
                                    '(2) Ship the renamed thing - id: ship-thing - owner: Alfa')
        self.assertEqual(path.read_text(encoding='utf-8'), expected)
        self.assertEqual(findings, [])
        self.assertEqual(work_check.check({path: 'work'}), [])

    def test_sync_sorts_each_entry_run_without_moving_a_manager_note(self):
        path = self.root / 'work.txt'
        self.write('work.txt', '# Work In Progress\n\n'
                   '(3) First - id: first - owner: Zeta\n  - active\n\n'
                   '(3) Second - id: second - owner: Zeta\n  - active\n\n'
                   'Manager talking points\n  - Keep this note.\n\n'
                   '(1) Third - id: third - owner: Zeta\n  - active\n\n'
                   '# Work Done since > Last Connect 11-30\n')
        self.track('first', title='First', priority='P3', owner='Zeta', state='active')
        self.track('second', title='Second', priority='P2', owner='Zeta', state='active')
        self.track('third', title='Third', priority='P1', owner='Zeta', state='active')
        with redirect_stdout(io.StringIO()):
            findings = work_check.sync({path: 'work'})
        self.assertEqual(rules(findings), ['RETAINED'])
        self.assertEqual(path.read_text(encoding='utf-8'), '# Work In Progress\n\n'
                         '(2) Second - id: second - owner: Zeta\n  - active\n\n'
                         '(3) First - id: first - owner: Zeta\n  - active\n\n'
                         'Manager talking points\n  - Keep this note.\n\n'
                         '(1) Third - id: third - owner: Zeta\n  - active\n\n'
                         '# Work Done since > Last Connect 11-30\n')

    def test_sync_keeps_grouped_and_unmatched_legacy_blocks(self):
        path = self.root / 'work.txt'
        work = WORK.replace('  - Milestone reached; waiting on review.',
                            '  - Milestone reached; waiting on review.\n'
                            '  - Still tracked as a child - id: later-idea')
        work = work.replace('(2) Backlog', '(2) Handwritten item - id: no-wip - owner: Beta\n'
                            '  - Keep this note.\n\n(2) Backlog')
        self.write('work.txt', work)
        self.track('ship-thing')
        self.track('later-idea', title='Do not duplicate child')
        self.track('fresh', title='Fresh', priority='P3', state='active')
        with redirect_stdout(io.StringIO()):
            findings = work_check.sync({path: 'work'})
        expected = work.replace('(2) Backlog', '(3) Fresh - id: fresh - owner: Alfa\n  - active\n\n(2) Backlog')
        self.assertEqual(path.read_text(encoding='utf-8'), expected)
        self.assertEqual(rules(findings), ['RETAINED', 'RETAINED'])
        self.assertNotIn('Do not duplicate child', path.read_text(encoding='utf-8'))

    def test_backlog_headers_project_under_backlog_whatever_their_priority_or_draft(self):
        path = self.root / 'work.txt'
        self.track('ship-thing', title='Ship the thing', priority='P1', owner='Zeta', state='backlog')
        self.track('later-idea', title='Later idea, renamed', priority=None, owner=None, state='backlog')
        self.track('unassigned', title='Unassigned idea', priority=None, owner=None, state='backlog')
        self.assertEqual(rules(work_check.check({path: 'work'})), ['VIEW', 'VIEW', 'VIEW'])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(work_check.sync({path: 'work'}), [])
            once = path.read_bytes()
            self.assertEqual(work_check.sync({path: 'work'}), [])
        self.assertEqual(path.read_bytes(), once)
        self.assertEqual(path.read_text(encoding='utf-8'), '''# Work In Progress

(2) Backlog
  - Later idea, renamed - id: later-idea
  - Untracked idea with no id
  - Ship the thing - id: ship-thing
    - Milestone reached; waiting on review.
  - Unassigned idea - id: unassigned

# Work Done since > Last Connect 11-30

Shipped the old thing. Impact: unproven - id: old-thing
''')
        self.assertEqual(work_check.check({path: 'work'}), [])

    def test_sync_moves_a_backlog_row_up_once_its_wip_turns_active(self):
        path = self.root / 'work.txt'
        for generated, body in ((False, '  - Scoped with Alfa\n'), (True, '  - active\n')):
            with self.subTest(generated=generated):
                self.write('work.txt', WORK.replace('  - Later idea - id: later-idea\n',
                                                    '  - Later idea - id: later-idea\n    - Scoped with Alfa\n'))
                self.track('later-idea', title='Later idea', priority='P1', owner='Zeta', state='active')
                self.assertEqual(work_check.check({path: 'work'}, generated=generated), [
                    f'{path}: VIEW later-idea is active in its WIP header but sits in Backlog; run dev work sync'])
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(rules(work_check.sync({path: 'work'}, generated=generated)), ['RETAINED'])
                self.assertEqual(path.read_text(encoding='utf-8'), WORK.replace(
                    '(2) Backlog\n  - Later idea - id: later-idea\n',
                    f'(1) Later idea - id: later-idea - owner: Zeta\n{body}\n(2) Backlog\n'))
                self.assertEqual(work_check.check({path: 'work'}, generated=generated), [])

    def test_in_flight_is_checked_in_any_state_and_stays_out_of_work_txt(self):
        path = self.root / 'work.txt'
        self.track('ship-thing', title='Ship the thing', priority='P1', owner='Zeta', state='shipped')
        wip = self.root / 'wip' / 'wip-ship-thing.md'
        text = wip.read_text(encoding='utf-8')
        flight = '- In flight: run 168303169; any run of 200754 after 2026-12-18 18:15\n'
        wip.write_text(text.replace('- Impact: unproven\n', '- Impact: unproven\n' + flight), encoding='utf-8')
        self.assertFalse([line for line in work_check.check({path: 'work'}) if 'In flight' in line])
        with redirect_stdout(io.StringIO()):
            work_check.sync({path: 'work'})
        self.assertNotIn('168303169', path.read_text(encoding='utf-8'))
        for value in ('run 1;', 'run 1;; run 2', 'any run of 200754 after 2026-13-40 18:15', 'build 5'):
            with self.subTest(value=value):
                wip.write_text(text.replace('- Impact: unproven\n', f'- Impact: unproven\n- In flight: {value}\n'),
                               encoding='utf-8')
                self.assertIn(f'Work tracking In flight must be "run <id>|any run of <definition> after '
                              f'<yyyy-mm-dd HH:MM>[; ...]", not "{value}"', '\n'.join(work_check.check({path: 'work'})))

    def test_header_writes_a_valid_header_or_names_the_accepted_form(self):
        path = self.root / 'work.txt'
        self.track('ship-thing', title='Ship the thing', priority='P1', owner='Zeta', state='waiting')
        wip = self.root / 'wip' / 'wip-ship-thing.md'
        wip.write_text(wip.read_text(encoding='utf-8').replace(
            '- Impact: unproven\n', '- Impact: unproven\n- User waits: 1 since 2026-12-01 09:00\n'
            '- User waits: 2 since 2026-12-01 09:00\n'), encoding='utf-8')
        self.assertIn('Work tracking has duplicate User waits; keep one `- User waits: <PR ID>[, <PR ID>] since '
                      '<yyyy-mm-dd HH:MM>` line', '\n'.join(work_check.check({path: 'work'})))
        notes = work_check.set_header(wip, ['State=active', 'Priority=P0', 'User waits=17941879'],
                                      now=datetime(2026, 12, 2, 9, 30))
        self.assertEqual(notes, ['User waits: added the time, 17941879 since 2026-12-02 09:30',
                                 'Waiting on: dropped (User since 2026-12-01 09:00), since State is not waiting'])
        text = wip.read_text(encoding='utf-8')
        self.assertIn('## Work tracking\n\n- Priority: P0\n- Owner: Zeta\n- State: active\n- Impact: unproven\n'
                      '- User waits: 17941879 since 2026-12-02 09:30\n\n## Design and goals', text)
        for change, accepted in (('Priority=high', 'accepted: `- Priority: P0|P1|P2|P3`'),
                                 ('State=waiting', 'with `- Waiting on: <who> since <yyyy-mm-dd HH:MM>`'),
                                 ('Status=done', 'with Field one of Priority, Owner, State')):
            with self.subTest(change=change), self.assertRaises(ValueError) as caught:
                work_check.set_header(wip, [change])
            self.assertIn(accepted, str(caught.exception))
        self.assertEqual(wip.read_text(encoding='utf-8'), text)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(work_check.main({str(path): 'work'}, ['header', 'ship-thing', '--set', 'State=review'],
                                             Path), 1)
        self.assertIn('Wrote: ', output.getvalue())
        self.assertIn('VIEW ship-thing differs from its WIP header; run dev work sync', output.getvalue())

    def test_header_sets_a_wip_with_mixed_line_endings_keeping_each_line_ending(self):
        wip = self.root / 'wip' / 'wip-ship-thing.md'
        text = ('# Ship the thing\n\nGoal (User): "a goal above the header".\n\n## Work tracking\n\n- Priority: P1\n'
                '- Owner: Zeta\n- State: active\n- Impact: unproven\n\n## Design and goals\n\nLast line.\n')
        # LF with one CRLF line, as wip-shared-azure-functions.md has; and CRLF with one LF line in the header.
        for mixed in (text.replace('Last line.\n', 'Last line.\r\n'),
                      text.replace('\n', '\r\n').replace('- Owner: Zeta\r\n', '- Owner: Zeta\n')):
            with self.subTest(mixed=mixed):
                wip.write_bytes(mixed.encode('utf-8'))
                work_check.set_header(wip, ['State=review'])
                self.assertEqual(wip.read_bytes().decode('utf-8'), mixed.replace('State: active', 'State: review'))

    def test_kind_is_optional_and_names_the_efforts_origin(self):
        path = self.root / 'work.txt'
        wip = self.root / 'wip' / 'wip-ship-thing.md'
        for kind, findings in (('fix-squad', []), ('team-found', []), ('requested', []), ('proactive', ['HEADER'])):
            with self.subTest(kind=kind):
                self.track('ship-thing', title='Ship the thing', priority='P1', owner='Zeta')
                wip.write_text(wip.read_text(encoding='utf-8').replace('- Impact:', f'- Kind: {kind}\n- Impact:'),
                               encoding='utf-8')
                self.assertEqual(rules(work_check.check({path: 'work'})), findings)

    def test_only_backlog_headers_may_omit_priority_and_owner(self):
        path = self.root / 'work.txt'
        for priority, owner, missing in ((None, 'Zeta', 'Priority'), ('P2', None, 'Owner')):
            with self.subTest(missing=missing):
                self.track('ship-thing', priority=priority, owner=owner, state='active')
                findings = work_check.check({path: 'work'})
                self.assertEqual(rules(findings), ['HEADER'])
                self.assertIn(f'Work tracking lacks {missing}', findings[0])
        self.write('work.txt', WORK.replace('(2) Backlog\n', '').replace('  - Later idea - id: later-idea\n', '')
                   .replace('  - Untracked idea with no id\n', ''))
        self.track('later-idea', title='Later idea', priority=None, owner=None, state='backlog')
        with redirect_stdout(io.StringIO()):
            work_check.sync({path: 'work'})
        self.assertIn('\n(4) Backlog\n  - Later idea - id: later-idea\n\n# Work Done since', path.read_text(encoding='utf-8'))

    def test_generated_view_shows_milestones_and_a_checked_status(self):
        path = self.root / 'work.txt'
        lists = {path: 'work'}
        self.track('ship-thing', title='Ship the thing', priority='P1', owner='Zeta')
        wip = self.root / 'wip' / 'wip-ship-thing.md'
        wip.write_text(wip.read_text(encoding='utf-8') + '\n## Milestones\n\n- Built the tool\n  - a nested detail\n'
                       'prose\n- Shipped one consumer\n\n## Tracking\n\n- Not a milestone\n', encoding='utf-8')
        self.track('fresh', title='Fresh', priority='P3', owner='Zeta', state='review')
        before = path.read_bytes()
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(work_check.sync(lists, dry_run=True), [])
        self.assertEqual(path.read_bytes(), before)
        self.assertIn('+  - Built the tool\n+  - Shipped one consumer\n+  - waiting on User since 2026-12-01 09:00\n',
                      output.getvalue())
        self.assertEqual(rules(work_check.check(lists, generated=True)), ['VIEW', 'VIEW'])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(work_check.sync(lists, generated=True), [])
            once = path.read_bytes()
            self.assertEqual(work_check.sync(lists, generated=True), [])
        self.assertEqual(path.read_bytes(), once)
        self.assertEqual(path.read_text(encoding='utf-8'), WORK.replace(
            '(1) Ship the thing - id: ship-thing - owner: Zeta\n  - Milestone reached; waiting on review.\n',
            '(1) Ship the thing - id: ship-thing - owner: Zeta\n  - Built the tool\n  - Shipped one consumer\n'
            '  - waiting on User since 2026-12-01 09:00\n\n(3) Fresh - id: fresh - owner: Zeta\n  - in review\n'))
        self.assertEqual(work_check.check(lists, generated=True), [])

    def test_generated_view_moves_a_row_to_backlog_and_still_renders_the_rows_after_it(self):
        path = self.root / 'work.txt'
        self.write('work.txt', WORK.replace('(2) Backlog', '(2) Next thing - id: next-thing - owner: Zeta\n'
                                            '  - active\n\n(2) Backlog'))
        self.track('ship-thing', title='Ship the thing', priority='P1', owner='Zeta', state='backlog')
        self.track('next-thing', title='Next thing', priority='P2', owner='Zeta', state='review')
        with redirect_stdout(io.StringIO()):
            self.assertEqual(work_check.sync({path: 'work'}, generated=True), [])
        self.assertEqual(path.read_text(encoding='utf-8'), WORK.replace(
            '(1) Ship the thing - id: ship-thing - owner: Zeta\n  - Milestone reached; waiting on review.\n\n', '')
            .replace('(2) Backlog', '(2) Next thing - id: next-thing - owner: Zeta\n  - in review\n\n(2) Backlog')
            .replace('  - Untracked idea with no id\n', '  - Untracked idea with no id\n  - Ship the thing - id: '
                     'ship-thing\n    - Milestone reached; waiting on review.\n'))
        self.assertEqual(work_check.check({path: 'work'}, generated=True), [])

    def test_generated_view_backlog_rows_drop_the_in_flight_status_they_carried(self):
        path = self.root / 'work.txt'
        self.write('work.txt', WORK.replace(
            '(1) Ship the thing - id: ship-thing - owner: Zeta\n  - Milestone reached; waiting on review.\n',
            '(1) Ship the thing - id: ship-thing - owner: Zeta\n  - Built it\n  - waiting on User since 2026-12-15 18:54\n')
            .replace('  - Later idea - id: later-idea\n', '  - Later idea - id: later-idea\n    - Drafted\n'
                     '    - waiting on User since 2026-12-15 17:10\n'))
        self.track('ship-thing', title='Ship the thing', priority='P1', owner='Zeta', state='backlog')
        self.track('later-idea', title='Later idea', priority=None, owner=None, state='backlog')
        with redirect_stdout(io.StringIO()):
            self.assertEqual(work_check.sync({path: 'work'}, generated=True), [])
        text = path.read_text(encoding='utf-8')
        self.assertIn('  - Later idea - id: later-idea\n    - Drafted\n  - Untracked idea', text)
        self.assertIn('  - Ship the thing - id: ship-thing\n    - Built it\n\n# Work Done', text)
        self.assertNotIn('waiting on User', text)
        self.assertEqual(work_check.check({path: 'work'}, generated=True), [])

    def test_sync_drops_the_row_of_an_effort_merged_into_another_wip(self):
        path = self.root / 'work.txt'
        self.track('ship-thing', title='Ship the thing', priority='P1', owner='Zeta', state='active')
        wip = self.root / 'wip' / 'wip-ship-thing.md'
        wip.write_text(wip.read_text(encoding='utf-8').replace('- Impact: unproven\n',
                                                              '- Impact: unproven\n- Merged: later-idea\n'),
                       encoding='utf-8')
        self.assertTrue(any('HEADER Merged names later-idea, which still has a WIP' in line
                            for line in work_check.check({path: 'work'})))
        (self.root / 'wip' / 'wip-later-idea.md').unlink()
        self.assertTrue(any('VIEW later-idea was merged into ship-thing' in line
                            for line in work_check.check({path: 'work'})))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(work_check.sync({path: 'work'}), [])
        text = path.read_text(encoding='utf-8')
        self.assertNotIn('later-idea', text)
        self.assertIn('(2) Backlog\n  - Untracked idea with no id\n\n# Work Done', text)
        self.assertEqual(work_check.check({path: 'work'}), [])

    def test_drop_removes_one_backlog_row_without_a_wip_and_logs_why(self):
        path = self.root / 'work.txt'
        with self.assertRaisesRegex(ValueError, 'later-idea has a WIP'):
            work_check.drop({path: 'work'}, 'later-idea', 'parked')
        with self.assertRaisesRegex(ValueError, 'No Backlog rows match'):
            work_check.drop({path: 'work'}, 'Untracked idea', 'parked')
        self.assertEqual(path.read_text(encoding='utf-8'), WORK)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(work_check.main({str(path): 'work'}, ['drop', 'Untracked idea with no id', '--reason',
                                                                   'superseded by an alert'], str), 0)
        self.assertIn('Dropped: Untracked idea with no id', output.getvalue())
        self.assertEqual(path.read_text(encoding='utf-8'), WORK.replace('  - Untracked idea with no id\n', ''))
        log = (self.root / 'work' / 'dropped.txt').read_text(encoding='utf-8')
        self.assertRegex(log, r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2} Untracked idea with no id: superseded by an alert\n$')

    def test_check_validates_a_headerless_wips_own_waiting_on_line(self):
        self.write('wip/wip-nested.md', '# Nested\n\nNested under ship-thing.\n\n- Waiting on: User\n')
        self.assertTrue(any('wip-nested.md: HEADER Waiting on must be' in line
                            for line in work_check.check({self.root / 'work.txt': 'work'})))

    def test_user_waits_names_prs_and_a_time_on_an_active_or_review_wip_only(self):
        header = '# T\n\n## Work tracking\n\n- Priority: P1\n- Owner: Zeta\n- State: {}\n- Impact: unproven\n{}'
        valid = work_check.tracking_header(header.format('active', '- User waits: 17809434, 17809435 since '
                                                                    '2026-12-16 18:00\n'))
        self.assertEqual(work_check.user_waits(valid), ['17809434', '17809435'])
        for state, line in (('waiting', '- Waiting on: User since 2026-12-16 18:00\n- User waits: 17809434 since '
                                        '2026-12-16 18:00\n'),
                            ('active', '- User waits: the push since 2026-12-16 18:00\n'),
                            ('review', '- User waits: 17809434\n')):
            with self.assertRaisesRegex(ValueError, 'User waits|Waiting on must be'):
                work_check.tracking_header(header.format(state, line))

    def test_p0_is_a_priority_in_a_wip_header_and_the_ledger(self):
        header = '# T\n\n## Work tracking\n\n- Priority: {}\n- Owner: Zeta\n- State: active\n- Impact: unproven\n'
        self.assertEqual(work_check.tracking_header(header.format('P0'))['Priority'], 'P0')
        with self.assertRaisesRegex(ValueError, 'Priority must be P0, P1, P2, or P3'):
            work_check.tracking_header(header.format('P4'))
        self.write('team/ledger.txt', LEDGER.replace('- (P1) Build the tool', '- (P0) Build the tool'))
        lines = work_check.check({self.root / 'team' / 'ledger.txt': 'ledger'})
        self.assertFalse(any('PRIORITY' in line for line in lines))

    def test_generated_view_refuses_unsuitable_milestones_and_an_unstable_projection(self):
        path = self.root / 'work.txt'
        self.track('ship-thing', title='Ship the thing', priority='P1', owner='Zeta')
        wip = self.root / 'wip' / 'wip-ship-thing.md'
        wip.write_text(wip.read_text(encoding='utf-8') + '\n## Milestones\n\n- See https://x/pr/1\n', encoding='utf-8')
        findings = work_check.check({path: 'work'}, generated=True)
        self.assertEqual(rules(findings), ['HEADER'])
        self.assertIn('Milestones bullets must be', findings[0])
        with patch('dev_cli.dev.work._revise', side_effect=['first\n', 'second\n']), \
             redirect_stdout(io.StringIO()):
            findings = work_check.sync({path: 'work'}, dry_run=True)
        self.assertEqual(rules(findings), ['VIEW'])
        self.assertIn('not stable', findings[0])
        with self.assertRaisesRegex(ValueError, 'workView'):
            work_check.main({str(path): 'work'}, ['sync'], str, view='handwritten')

    def test_invalid_header_does_not_replace_the_existing_entry(self):
        path = self.root / 'work.txt'
        before = path.read_bytes()
        self.track('ship-thing', state='blocked')
        self.assertEqual(rules(work_check.check({path: 'work'})), ['HEADER'])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(rules(work_check.sync({path: 'work'})), ['HEADER', 'RETAINED'])
        self.assertEqual(path.read_bytes(), before)

    def test_waiting_on_is_required_exactly_when_waiting_and_never_in_the_future(self):
        path = self.root / 'work.txt'
        future = (datetime.now() + timedelta(days=1)).strftime('%Y-%m-%d %H:%M')
        matching = {'title': 'Ship the thing', 'priority': 'P1', 'owner': 'Zeta'}
        self.track('ship-thing', state='waiting', **matching)
        self.assertEqual(work_check.check({path: 'work'}), [])
        for label, state, waiting_on, message in (
                ('missing', 'waiting', None, 'exactly when State is waiting'),
                ('not waiting', 'active', 'User since 2026-12-01 09:00', 'exactly when State is waiting'),
                ('no time', 'waiting', 'User', 'must be "<who> since <yyyy-mm-dd HH:MM>"'),
                ('impossible time', 'waiting', 'User since 2026-13-01 09:00', 'must be "<who>'),
                ('future', 'waiting', f'policy since {future}', 'must not be in the future')):
            with self.subTest(label=label):
                self.track('ship-thing', state=state, waiting_on=waiting_on, **matching)
                if label == 'not waiting':
                    document = self.root / 'wip' / 'wip-ship-thing.md'
                    document.write_text(document.read_text(encoding='utf-8').replace(
                        '- Impact: unproven\n', f'- Impact: unproven\n- Waiting on: {waiting_on}\n'), encoding='utf-8')
                findings = work_check.check({path: 'work'})
                self.assertEqual(rules(findings), ['HEADER'])
                self.assertIn(message, findings[0])

    def test_ledger_waiting_on_is_checked_when_present_under_in_progress_only(self):
        path = self.root / 'team' / 'ledger.txt'
        future = (datetime.now() + timedelta(days=1)).strftime('%Y-%m-%d %H:%M')
        self.write('team/ledger.txt', LEDGER.replace('  - Status line.', '  - Waiting on: Iota since 2026-12-01 09:00'))
        self.assertEqual(work_check.check({path: 'ledger'}), [])
        ledger = LEDGER.replace('  - Status line.', f'  - Waiting on: staging-lock since {future}\n  - Waiting on: User')
        ledger = ledger.replace('- (P2) Someday - id: someday', '- (P2) Someday - id: someday\n  - Waiting on: User since 2026-12-01 09:00')
        self.write('team/ledger.txt', ledger)
        findings = work_check.check({path: 'ledger'})
        self.assertEqual(rules(findings), ['WAITING', 'WAITING', 'WAITING'])
        self.assertIn('must not be in the future', findings[0])
        self.assertIn('must be "<who> since', findings[1])
        self.assertIn('only under In Progress', findings[2])

    def test_sync_refuses_to_overwrite_an_edit_arriving_during_sync(self):
        path = self.root / 'work.txt'
        self.write('work.txt', WORK.replace('  - Milestone reached; waiting on review.', '  - active'))
        original = path.read_bytes()
        self.track('ship-thing')
        with patch.object(Path, 'read_bytes', side_effect=[original, original + b'concurrent edit']), \
                redirect_stdout(io.StringIO()):
            findings = work_check.sync({path: 'work'})
        self.assertIn('changed during sync; not written', findings[0])
        self.assertEqual(path.read_bytes(), original)
        self.assertCountEqual(self.root.iterdir(), [path, self.root / 'wip', self.root / 'old-thing.md', self.root / 'team'])

    def promote(self, entry_id, closed, *, impact='12 fewer retries', area='Build'):
        self.write(f'{entry_id}.md', '# A promoted effort\n\n## Work tracking\n\n'
                   '- Priority: P1\n- Owner: Zeta\n- State: closed\n'
                   f'- Impact: {impact}\n- Area: {area}\n\n## Closeout\n\n'
                   f'- Closed: {closed}\n- Outcome: Reduced retries on the build.\n\n'
                   '## Evidence\n\nThe evidence stays here.\n')

    def test_a_closed_record_needs_only_state_impact_and_an_owner_or_area(self):
        path = self.root / 'work.txt'
        self.promote('archived-item', date.today(), area='Pump')
        document = self.root / 'archived-item.md'
        document.write_text(document.read_text(encoding='utf-8').replace('- Priority: P1\n- Owner: Zeta\n', ''),
                            encoding='utf-8')
        self.assertEqual(work_check.check({path: 'work'}), [])
        record = work_check._closeout(document.read_text(encoding='utf-8'))
        self.assertEqual(work_check._review_area(record, {}), 'Pump')
        document.write_text(document.read_text(encoding='utf-8').replace('- Area: Pump\n', ''), encoding='utf-8')
        findings = work_check.check({path: 'work'})
        self.assertEqual(rules(findings), ['CLOSEOUT'])
        self.assertIn('Work tracking lacks Owner', findings[0])
        self.promote('archived-item', date.today())
        for state in ('active', 'waiting'):
            with self.subTest(state=state):
                self.track('ship-thing', priority=None, state=state)
                findings = work_check.check({path: 'work'})
                self.assertEqual(rules(findings), ['HEADER'])
                self.assertIn('Work tracking lacks Priority', findings[0])

    def test_sync_renders_a_legacy_done_line_from_its_closeout_record(self):
        path = self.root / 'work.txt'
        self.promote('old-thing', date(2026, 10, 1), impact='3 fewer retries')
        with redirect_stdout(io.StringIO()):
            self.assertFalse([line for line in work_check.sync({path: 'work'}) if 'old-thing' in line])
            once = path.read_bytes()
            work_check.sync({path: 'work'})
        self.assertEqual(path.read_bytes(), once)
        text = path.read_text(encoding='utf-8')
        self.assertNotIn('Shipped the old thing.', text)
        self.assertTrue(text.endswith(
            '2026-10-01 Reduced retries on the build. Impact: 3 fewer retries - id: old-thing\n'), text[-120:])

    def test_closed_generated_entries_and_backlog_rows_project_while_hand_notes_stay(self):
        path = self.root / 'work.txt'
        for wip in ('ship-thing', 'later-idea'):
            (self.root / 'wip' / f'wip-{wip}.md').unlink()
        self.promote('ship-thing', date.today())
        self.promote('later-idea', date.today())
        generated = WORK.replace('  - Milestone reached; waiting on review.',
                                 '  - Milestone reached.\n  - shipped; closeout pending')
        self.write('work.txt', generated.replace('  - Later idea - id: later-idea',
                                                 '  - Later idea - id: later-idea\n    - A moved milestone'))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(work_check.sync({path: 'work'}, generated=True), [])
        text = path.read_text(encoding='utf-8')
        self.assertNotIn('Milestone reached', text)
        self.assertNotIn('A moved milestone', text)
        self.assertEqual(text.count('Reduced retries on the build.'), 2)
        self.assertIn('(2) Backlog\n  - Untracked idea with no id\n', text)
        # A hand-written body (no generated status line) and, outside the generated view, a Backlog row with notes
        # are kept for their owner.
        self.write('work.txt', WORK.replace('  - Later idea - id: later-idea',
                                            '  - Later idea - id: later-idea\n    - Hand note'))
        findings = work_check.check({path: 'work'}, generated=True)
        self.assertEqual(rules(findings), ['RETAINED'])
        self.assertIn('ship-thing has active notes', findings[0])
        findings = work_check.check({path: 'work'})
        self.assertEqual(sorted(line.split(': ', 1)[1] for line in findings),
                         ['RETAINED later-idea has Backlog notes; closeout not projected',
                          'RETAINED ship-thing has active notes; closeout not projected'])

    def test_check_reports_every_closeout_sync_would_reject(self):
        path = self.root / 'work.txt'
        self.promote('archived-item', date.today())
        document = self.root / 'archived-item.md'
        for label, bad in (('url', 'Outcome: See https://example.test/run.'), ('long number', 'Outcome: Run 1234567 passed.'),
                           ('extra field', 'Outcome: Done.\n- Owner: someone')):
            with self.subTest(case=label):
                document.write_text(document.read_text(encoding='utf-8').split('- Outcome:')[0] + f'- {bad}\n',
                                    encoding='utf-8')
                with redirect_stdout(io.StringIO()):
                    synced = [line for line in work_check.sync({path: 'work'}) if ': CLOSEOUT ' in line]
                checked = [line for line in work_check.check({path: 'work'}) if ': CLOSEOUT ' in line]
                self.assertTrue(synced)
                self.assertEqual(checked, synced)

    def test_sync_projects_dated_closeout_once_without_rewriting_legacy_done(self):
        path = self.root / 'work.txt'
        connect = date.today() - timedelta(days=1)
        work = WORK.replace('Last Connect 11-30', f'Last Connect {connect}')
        work = work.replace('  - Milestone reached; waiting on review.', '  - shipped')
        self.write('work.txt', work)
        (self.root / 'wip' / 'wip-ship-thing.md').unlink()
        self.promote('ship-thing', date.today())
        self.promote('archived-item', connect)
        (self.root / 'work').mkdir()
        self.write(f'work/work_{connect:%Y_%m_%d}.txt', work + 'Prior row. Impact: unproven - id: archived-item\n')
        with redirect_stdout(io.StringIO()):
            self.assertEqual(work_check.sync({path: 'work'}), [])
            first = path.read_text(encoding='utf-8')
            self.assertEqual(work_check.sync({path: 'work'}), [])
        self.assertEqual(path.read_text(encoding='utf-8'), first)
        self.assertNotIn('owner: Zeta', first)
        self.assertNotIn('archived-item', first)
        self.assertIn('Shipped the old thing. Impact: unproven - id: old-thing\n', first)
        self.assertEqual(first.count('id: ship-thing'), 1)
        self.assertIn(f'{date.today()} Reduced retries on the build. Impact: 12 fewer retries - id: ship-thing', first)
        self.assertEqual(work_check.check({path: 'work'}), [])

    def test_sync_will_not_drop_legacy_milestones_or_move_an_unpromoted_wip(self):
        path = self.root / 'work.txt'
        before = path.read_bytes()
        self.track('ship-thing', state='closed')
        self.promote('ship-thing', date.today())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(rules(work_check.sync({path: 'work'})), ['CLOSEOUT', 'RETAINED'])
        (self.root / 'wip' / 'wip-ship-thing.md').unlink()
        with redirect_stdout(io.StringIO()):
            self.assertIn('active notes; closeout not projected', work_check.sync({path: 'work'})[0])
        self.assertEqual(path.read_bytes(), before)

    def test_done_impact_and_live_age_checks_distinguish_unavailable_and_unmerged_prs(self):
        path = self.root / 'work.txt'
        self.write('work.txt', WORK.replace('Impact: unproven', 'Impact: not measured'))
        self.track('ship-thing', title='Ship the thing', priority='P1', owner='Zeta', state='shipped')
        document = self.root / 'wip' / 'wip-ship-thing.md'
        text = document.read_text(encoding='utf-8')
        document.write_text(text + '\n#### Work items and PRs\n\n- [PR 11][pr]\n'
                            '- [PR 12](https://contoso.visualstudio.com/Platform/_git/repo/pullrequest/12)\n'
                            '\n#### Flow\n\n- [Prior art](https://dev.azure.com/contoso/Platform/_git/repo/pullrequest/99)\n'
                            '\n[pr]: https://dev.azure.com/contoso/Platform/_git/repo/pullrequest/11\n',
                            encoding='utf-8')
        self.assertIn('IMPACT', rules(work_check.check({path: 'work'})))
        recent = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
        for label, second, diagnostic in (
                ('both old', {'pullRequestId': 12, 'status': 'completed', 'closedDate': old}, 'merged over seven days'),
                ('abandoned predecessor', {'pullRequestId': 12, 'status': 'abandoned'}, 'merged over seven days'),
                ('recent', {'pullRequestId': 12, 'status': 'completed', 'closedDate': recent}, ''),
                ('still open', {'pullRequestId': 12, 'status': 'active'}, ''),
                ('unavailable', None, 'could not verify PR 12')):
            with self.subTest(label=label):
                fetch = Mock(side_effect=[{'pullRequestId': 11, 'status': 'completed', 'closedDate': old}, second])
                lines = work_check.check({path: 'work'}, fetch_pr=fetch)
                self.assertEqual([call.args[-1] for call in fetch.call_args_list], [11, 12])
                closeout = [line for line in lines if ': CLOSEOUT ' in line]
                if diagnostic:
                    self.assertEqual(len(closeout), 1)
                    self.assertIn(diagnostic, closeout[0])
                else:
                    self.assertEqual(closeout, [])

    def test_unproven_impact_can_explain_why_without_an_invented_metric(self):
        path = self.root / 'work.txt'
        self.write('work.txt', WORK.replace('Impact: unproven', 'Impact: unproven; no verified read route'))
        self.assertEqual(work_check.check({path: 'work'}), [])

    def test_live_reads_are_opt_in(self):
        import dev  # pylint: disable=import-outside-toplevel
        self.track('ship-thing', state='shipped')
        document = self.root / 'wip' / 'wip-ship-thing.md'
        text = document.read_text(encoding='utf-8')
        document.write_text(text + '\n#### Work items and PRs\n\n'
                            '- https://dev.azure.com/contoso/Platform/_git/repo/pullrequest/11\n', encoding='utf-8')
        options = {'workLists': {str(self.root / 'work.txt'): 'work'}}
        with patch('dev.trust_claude_workspace'), patch('dev_cli.core.dev_config.load_config', return_value=options), \
                patch('dev_cli.dev.pr.fetch_pr', return_value={'pullRequestId': 11, 'status': 'active'}) as fetch, \
                patch('dev_cli.dev.work.join.check') as join, redirect_stdout(io.StringIO()), \
                patch('sys.stderr', new_callable=io.StringIO) as errors:
            with patch('sys.argv', ['dev', 'work', 'check']):
                dev.main()
            fetch.assert_not_called()
            with patch('sys.argv', ['dev', 'work', 'check', '--live']):
                self.assertEqual(dev.main(), 1)
            self.assertIn('Live checks need workBoard', errors.getvalue())
            fetch.assert_not_called()
            options['workBoard'] = 'contoso/Platform'
            with patch('sys.argv', ['dev', 'work', 'check', '--live']):
                dev.main()
            fetch.assert_called_once_with('contoso', 'Platform', 'repo', 11)
            self.assertEqual(join.call_args.args[2:4], ('contoso', 'Platform'))

    def test_review_groups_dated_deduplicated_rows_by_area_and_marks_legacy_uncertain(self):
        today = date.today()
        since = today - timedelta(days=14)
        path = self.root / 'work.txt'
        self.promote('ship-thing', today, area='Build')
        self.promote('pump-item', today - timedelta(days=3))
        self.promote('outside', since - timedelta(days=1))
        pump = (self.root / 'pump-item.md').read_text(encoding='utf-8')
        self.write('pump-item.md', pump.replace('- Area: Build\n', '').replace('- Owner: Zeta', '- Owner: Casey')
                   .replace('Reduced retries on the build.', 'Reduced Pump retries.')
                   + '\n[PR]: https://dev.azure.com/contoso/Platform/_git/repo/pullrequest/11\n'
                   + '\n'.join(f'[Evidence-{i}]: https://example.test/evidence/{i}' for i in range(2, 6)) + '\n')
        self.write('work.txt', WORK + f'{today} Stale outcome. Impact: unproven - id: ship-thing\n'
                   f'{today} Outside window. Impact: unproven - id: outside\n')
        (self.root / 'work').mkdir()
        recent = today - timedelta(days=1)
        self.write(f'work/work_{recent:%Y_%m_%d}.txt', WORK + 'Duplicated outcome - id: ship-thing\n'
                   'Pump outcome - id: pump-item\nLegacy outcome\n')
        excluded = since - timedelta(days=1)
        self.write(f'work/work_{excluded:%Y_%m_%d}.txt', WORK + 'Unrelated old snapshot\n')
        work_bytes = path.read_bytes()
        draft = work_check.review({path: 'work'}, since, {'zeta': {'area': 'Team'}, 'casey': {'area': 'Pump'}})
        text = draft.read_text(encoding='utf-8')
        self.assertEqual(draft, self.root / 'reviews' / f'{since}-to-{today}.md')
        self.assertRegex(text, r'## Build\n\n- \d{4}-\d\d-\d\d Reduced retries on the build\. Impact: 12 fewer retries')
        self.assertRegex(text, r'## Pump\n\n- \d{4}-\d\d-\d\d Reduced Pump retries\. Impact: 12 fewer retries')
        self.assertIn('[Evidence 1](https://dev.azure.com/contoso/Platform/_git/repo/pullrequest/11)', text)
        self.assertIn('[Evidence 3](https://example.test/evidence/3)', text)
        self.assertNotIn('https://example.test/evidence/4', text)
        self.assertIn('## Closeout date or area unverified', text)
        self.assertIn('Legacy outcome Impact: unproven', text)
        for stale in ('Stale outcome', 'Duplicated outcome', 'Outside window', 'Unrelated old snapshot'):
            self.assertNotIn(stale, text)
        self.assertEqual(path.read_bytes(), work_bytes)
        with self.assertRaises(FileExistsError):
            work_check.review({path: 'work'}, since, {})
        self.assertEqual(draft.read_text(encoding='utf-8'), text)

    def test_review_cli_uses_private_area_without_network_or_mutating_work_list(self):
        import dev  # pylint: disable=import-outside-toplevel
        today = date.today()
        path = self.root / 'work.txt'
        self.promote('old-thing', today)
        record = (self.root / 'old-thing.md').read_text(encoding='utf-8')
        self.write('old-thing.md', record.replace('- Area: Build\n', ''))
        config = {'workLists': {str(path): 'work'},
                  'ai': {'team': {'zeta': {'contextTier': 'default', 'kickoff': 'Start', 'area': 'Build'}}}}
        before = path.read_bytes()
        with patch('sys.argv', ['dev', 'work', 'review', '--since', today.isoformat()]), \
                patch('dev.trust_claude_workspace'), patch('dev_cli.core.dev_config.load_config', return_value=config), \
                patch('dev_cli.dev.pr.fetch_pr') as fetch, redirect_stdout(io.StringIO()):
            self.assertEqual(dev.main(), 0)
        fetch.assert_not_called()
        self.assertEqual(path.read_bytes(), before)
        self.assertIn('\n## Build\n', next((self.root / 'reviews').glob('*.md')).read_text(encoding='utf-8'))

    def test_a_first_name_wins_over_a_colliding_roster_id_for_the_review_area(self):
        roster = {'ada': {'area': 'Infra', 'name': 'Bea'}, 'bea': {'area': 'Build', 'name': 'Ada'},
                  'zeta': {'area': 'Team'}}
        areas = work_check._areas(roster)  # pylint: disable=protected-access
        self.assertEqual((areas['ada'], areas['bea'], areas['zeta']), ('Build', 'Infra', 'Team'))

    def test_main_reads_configured_lists_and_exits_1_on_findings(self):
        options = {'$WORK_ROOT/work.txt': 'work', '$WORK_ROOT/missing.txt': 'ledger'}
        expand = lambda path: path.replace('$WORK_ROOT', str(self.root))
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(work_check.main(options, ['check'], expand), 1)
        self.assertEqual(out.getvalue().splitlines(),
                         [f"{self.root / 'missing.txt'}: MISSING work list not found", '1 finding'])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(work_check.main({'$WORK_ROOT/work.txt': 'work'}, ['check'], expand), 0)
        for options in ({}, {'a.txt': 'notes'}, ['a.txt']):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, 'workLists must map'):
                work_check.main(options, ['check'], expand)

    def test_dev_work_check_reads_work_lists_from_config(self):
        import dev  # pylint: disable=import-outside-toplevel
        for config, status, output in (({'workLists': {str(self.root / 'work.txt'): 'work'}}, 0, '0 findings\n'),
                                       ({}, 1, '')):
            with self.subTest(config=config), patch('sys.argv', ['dev', 'work', 'check']), \
                    patch('dev.trust_claude_workspace'), patch('dev_cli.core.dev_config.load_config', return_value=config), \
                    redirect_stdout(io.StringIO()) as out:
                self.assertEqual(dev.main(), status)
            self.assertEqual(out.getvalue(), output)


if __name__ == '__main__':
    unittest.main()

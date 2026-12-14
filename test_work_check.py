"""Tests for `dev work check`: work.txt, team ledger, and WIP rules on temporary folders."""

from contextlib import redirect_stdout
import io
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

import work_check

WIP = '# x\n\n## Design and goals\n\n**Problem statement:** p\n\n**Brief description:** d\n\n### Invariants\n\n- i\n'
WORK = '''# Work In Progress

(1) Ship the thing - id: ship-thing - owner: Echo
  - Milestone reached; waiting on review.

(2) Backlog
  - Later idea - id: later-idea
  - Untracked idea with no id

# Work Done since > Last Connect 11-30

Shipped the old thing - id: old-thing
'''
LEDGER = '''# Team ledger

Intro text.

# In Progress

- (P1) Build the tool - id: build-tool - owner: Sierra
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

    def test_lists_that_follow_the_rules_have_no_findings(self):
        self.assertEqual(work_check.check({self.root / 'work.txt': 'work',
                                           self.root / 'team' / 'ledger.txt': 'ledger'}), [])

    def test_work_txt_rules(self):
        self.write('work.txt', WORK.replace('(1) Ship the thing - id: ship-thing - owner: Echo',
                                            '(1) Ship the thing - id: ship-thing - owner: Echo\n\n(1) No id here\n'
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
        self.write('team/ledger.txt', LEDGER.replace('- (P1) Build the tool - id: build-tool - owner: Sierra',
                                                     '- Build the tool - id: build-tool\n- Not an entry\n'
                                                     '- Link https://example.com - id: linked - owner: Alpha')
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
        handed = '- Handed to Oscar for her final look.\n'
        for cell, handoff, expected in (('Pending (Mike)', handed, ['COVERAGE']), ('Not stated', handed, ['COVERAGE']),
                                        ('Pending (Mike)', '', []), ('Pass (Mike)', handed, []),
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

    def test_active_owners_reads_work_in_progress_and_owned_ledger_sections(self):
        lists = {self.root / 'work.txt': 'work', self.root / 'team' / 'ledger.txt': 'ledger',
                 self.root / 'missing.txt': 'work'}
        self.assertEqual(work_check.active_owners(lists),
                         ({'echo': ['ship-thing'], 'sierra': ['build-tool']}, [self.root / 'missing.txt']))

    def test_a_blank_ledger_owner_is_a_malformed_entry_and_owns_nothing(self):
        self.write('team/ledger.txt', LEDGER.replace('- owner: Sierra', '- owner:  '))
        ledger = {self.root / 'team' / 'ledger.txt': 'ledger'}
        self.assertEqual(rules(work_check.check(ledger)), ['ENTRY'])
        self.assertEqual(work_check.active_owners(ledger), ({}, []))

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
                    patch('dev.trust_claude_workspace'), patch('dev.load_config', return_value=config), \
                    redirect_stdout(io.StringIO()) as out:
                self.assertEqual(dev.main(), status)
            self.assertEqual(out.getvalue(), output)


if __name__ == '__main__':
    unittest.main()

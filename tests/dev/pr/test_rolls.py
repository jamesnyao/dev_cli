"""pr_rolls: a PR moving a pinned ref lists every PR between the old and new ref."""

import unittest

from dev_cli.dev.pr import rolls as pr_rolls

OLD, NEW = 'a' * 40, 'b' * 40
YAML = """resources:
  repositories:
    - repository: pipelineTemplates
      type: git
      name: Edge/templates
      ref: {}
    - repository: other
      type: git
      name: Other/repo
      ref: {}
"""
ENTRY = {'repository': 'src', 'pins': 'Edge/templates', 'files': ['one.yml', 'two.yml']}


class TestRolls(unittest.TestCase):

    def test_the_pinned_ref_is_the_named_resources_own(self):
        text = YAML.format(OLD, 'c' * 40)
        self.assertEqual(pr_rolls.pinned_ref(text, 'Edge/templates'), OLD)
        self.assertEqual(pr_rolls.pinned_ref(text, 'Other/repo'), 'c' * 40)
        self.assertIsNone(pr_rolls.pinned_ref(text, 'Missing/repo'))
        self.assertIsNone(pr_rolls.pinned_ref(None, 'Edge/templates'))

    def test_a_roll_is_a_moved_pinned_ref_in_a_configured_file_of_its_repository(self):
        self.assertEqual(pr_rolls.configured([ENTRY], 'SRC'), [ENTRY])
        self.assertEqual(pr_rolls.configured([ENTRY], 'other'), [])
        self.assertEqual(pr_rolls.configured(None, 'src'), [])
        with self.assertRaisesRegex(ValueError, 'pr.rolls must be'):
            pr_rolls.configured([{'repository': 'src', 'pins': 'no-project', 'files': ['one.yml']}], 'src')
        files = {('one.yml', 'target'): YAML.format(OLD, OLD), ('one.yml', 'source'): YAML.format(OLD, NEW),
                 ('two.yml', 'target'): YAML.format(OLD, OLD), ('two.yml', 'source'): YAML.format(NEW, OLD)}
        self.assertEqual(pr_rolls.detect([ENTRY], lambda path, side: files.get((path, side))), (ENTRY, OLD, NEW))
        files[('two.yml', 'source')] = YAML.format(OLD, NEW)  # only the other resource moved
        self.assertIsNone(pr_rolls.detect([ENTRY], lambda path, side: files.get((path, side))))

    def test_the_list_names_each_pr_in_merge_order_and_reads_a_true_merges_title(self):
        commits = [('1' * 40, 'Merged PR 101: Fix one\n\nBody'), ('2' * 40, 'Merge pull request 102 from u/b into main'),
                   ('3' * 40, 'Direct push')]
        prs, others = pr_rolls.brought_in(commits, lambda pr_id: {102: 'Fix two'}[pr_id])
        self.assertEqual(prs, [(101, 'Fix one'), (102, 'Fix two')])
        self.assertEqual(pr_rolls.block(prs, others),
                         '```text\n101 - Fix one\n102 - Fix two\n3333333333 - Direct push\n```')
        self.assertEqual(pr_rolls.missing('Rolls in:\n\n```text\n101 - Fix one\n```\n\nAlso 102.', prs), [102])
        self.assertEqual(pr_rolls.missing(pr_rolls.block(prs, others), prs), [])


if __name__ == '__main__':
    unittest.main(verbosity=2, buffer=True)

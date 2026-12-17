"""dev wt stale: each worktree is kept, removed, or left for a person under the cleanup rules."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import tempfile
import unittest

import dev
import worktrees

LATER = datetime.now(timezone.utc) + timedelta(days=2)


class TestStaleWorktrees(unittest.TestCase):

    def git(self, path, *args):
        return subprocess.run(['git', '-C', str(path), *args], capture_output=True, text=True,
                              check=True).stdout.strip()

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        origin, self.main, self.wt = self.root / 'origin.git', self.root / 'main', self.root / 'wt'
        subprocess.run(['git', 'init', '--quiet', '--bare', str(origin)], check=True)
        subprocess.run(['git', 'init', '--quiet', '-b', 'main', str(self.main)], check=True)
        for key, value in (('user.email', 'dev@example.com'), ('user.name', 'Dev')):
            self.git(self.main, 'config', key, value)
        (self.main / '.gitignore').write_text('out/\n', encoding='utf-8')
        self.git(self.main, 'add', '.gitignore')
        self.git(self.main, 'commit', '--quiet', '-m', 'Base')
        self.git(self.main, 'remote', 'add', 'origin', str(origin))
        self.git(self.main, 'push', '--quiet', '-u', 'origin', 'main')
        self.git(self.main, 'remote', 'set-head', 'origin', 'main')
        self.wt.mkdir()
        self.prs, self.commits = {}, {}

    def add(self, name, commit=True, push=True):
        path = self.wt / name
        self.git(self.main, 'worktree', 'add', '--quiet', '-b', name, str(path), 'main')
        if commit:
            (path / f'{name}.txt').write_text(name, encoding='utf-8')
            self.git(path, 'add', '--all')
            self.git(path, 'commit', '--quiet', '-m', name)
        if push:
            self.git(path, 'push', '--quiet', 'origin', name)
        return path

    def find_pr(self, _url, branch):
        return self.prs.get(branch)

    def find_commit(self, _url, sha):
        found = self.commits.get(sha, False)
        if isinstance(found, Exception):
            raise found
        return found

    def survey(self, tracking=(), sessions=(), now=LATER):
        items = worktrees.survey(self.wt, self.find_pr, list(tracking) if tracking is not None else None,
                                 list(sessions) if sessions is not None else None, self.find_commit, now)
        return {item['name']: (item['verdict'], item['why']) for item in items}, items

    def test_each_rule_gives_its_verdict(self):
        self.add('pushed')
        (self.add('dirty') / 'new.txt').write_text('x', encoding='utf-8')
        self.add('named')
        self.add('active')
        self.prs['active'] = {'id': 7, 'status': 'active', 'source': None}
        local = self.add('local', push=False)
        self.add('used')
        (self.wt / 'scratch').mkdir()
        verdicts, _ = self.survey(tracking=[('wip-x', 'continue in named today')], sessions=[self.wt / 'used'])
        self.assertEqual(verdicts['pushed'], ('remove', 'no PR; clean, and HEAD is published'))
        self.assertEqual(verdicts['dirty'], ('ask', 'local changes: 0 tracked, 1 untracked'))
        self.assertEqual(verdicts['named'], ('keep', 'tracked work names it (wip-x)'))
        self.assertEqual(verdicts['active'], ('keep', 'its PR is active'))
        self.assertEqual(verdicts['local'], ('ask', 'no PR, and HEAD is not published anywhere we can see'))
        self.assertEqual(verdicts['used'], ('keep', 'an app session uses it'))
        self.assertEqual(verdicts['scratch'], ('ask', 'not a Git worktree'))
        self.commits[self.git(local, 'rev-parse', 'HEAD')] = True  # the server has it, as for a PR's commit
        self.assertEqual(self.survey()[0]['local'][0], 'remove')
        self.commits[self.git(local, 'rev-parse', 'HEAD')] = OSError('timed out')
        self.assertEqual(self.survey()[0]['local'], ('ask', "couldn't read whether HEAD is published"))
        self.assertEqual(self.survey(tracking=None)[0]['pushed'], ('ask', "couldn't read tracked work"))
        self.assertEqual(self.survey(sessions=None)[0]['pushed'], ('ask', "couldn't read app sessions"))

    def test_a_worktree_changed_today_or_whose_pr_tracked_work_names_is_kept(self):
        self.add('fresh')
        self.assertEqual(self.survey(now=None)[0]['fresh'], ('keep', 'it changed in the last 24 hours'))
        done = self.add('companion')
        self.prs['companion'] = {'id': 17082598, 'status': 'completed', 'source': self.git(done, 'rev-parse', 'HEAD')}
        verdicts, _ = self.survey(tracking=[('wip-android-candidate-channels', 'Its companion !17082598 shipped.')])
        self.assertEqual(verdicts['companion'], ('keep', 'tracked work names it (wip-android-candidate-channels)'))

    def test_open_wips_include_backlog_and_leave_out_closed_ones_and_review_records(self):
        work = self.root / 'docs' / 'work.txt'
        (work.parent / 'wip').mkdir(parents=True)
        header = '# T\n\n## Work tracking\n\n- Priority: P2\n- Owner: Zeta\n- State: {}\n- Impact: unproven\n'
        for name, state in (('later', 'backlog'), ('done', 'closed'), ('live', 'active')):
            (work.parent / 'wip' / f'wip-{name}.md').write_text(header.format(state), encoding='utf-8')
        (work.parent / 'wip' / 'wip-live-review-1.md').write_text('# Review\n', encoding='utf-8')
        self.assertEqual([source for source, _ in dev._open_wips(work)], ['wip-later', 'wip-live'])

    def test_a_rebased_publish_counts_as_published_by_content(self):
        path = self.add('rebased', push=False)
        self.git(self.main, 'cherry-pick', '--quiet', self.git(path, 'rev-parse', 'HEAD'))
        self.git(self.main, 'push', '--quiet', 'origin', 'main')
        self.assertEqual(self.survey()[0]['rebased'], ('remove', 'no PR; clean, and HEAD is published'))

    def test_remove_takes_only_removable_ones_forcing_ignored_files_and_deleting_matched_completed_branches(self):
        done = self.add('done', push=False)
        self.prs['done'] = {'id': 9, 'status': 'completed', 'source': self.git(done, 'rev-parse', 'HEAD')}
        (done / 'out').mkdir()
        (done / 'out' / 'build.log').write_text('ignored', encoding='utf-8')
        kept = self.add('kept')
        self.prs['kept'] = {'id': 8, 'status': 'completed', 'source': '0' * 40}
        self.add('pushed')
        dirty = self.add('dirty')
        (dirty / 'new.txt').write_text('x', encoding='utf-8')
        _, items = self.survey()
        results = {item['name']: worktrees.remove(item) for item in items if item['verdict'] == 'remove'}
        self.assertEqual(results, {'done': 'removed; branch done deleted', 'kept': 'removed', 'pushed': 'removed'})
        self.assertFalse(done.exists())
        self.assertTrue(dirty.exists())
        branches = self.git(self.main, 'branch', '--format=%(refname:short)').split()
        self.assertNotIn('done', branches)
        self.assertIn('kept', branches)  # its tip isn't the completed PR's last source commit

    def test_remove_reads_the_worktree_again_and_leaves_anything_changed_since_the_survey(self):
        edited, moved = self.add('edited'), self.add('moved')
        (edited / 'out').mkdir()
        (edited / 'out' / 'build.log').write_text('ignored', encoding='utf-8')
        _, items = self.survey()
        (edited / 'late.txt').write_text('new work', encoding='utf-8')
        (moved / 'more.txt').write_text('x', encoding='utf-8')
        self.git(moved, 'add', '--all')
        self.git(moved, 'commit', '--quiet', '-m', 'more')
        results = {item['name']: worktrees.remove(item) for item in items if item['verdict'] == 'remove'}
        self.assertEqual(results, {'edited': 'not removed: it has local changes since the survey; ask',
                                   'moved': 'not removed: its HEAD changed since the survey; ask'})
        self.assertTrue((edited / 'late.txt').exists())


if __name__ == '__main__':
    unittest.main(verbosity=2, buffer=True)

"""dev wt stale: each worktree is kept, removed, or left for a person under the cleanup rules."""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest

from dev_cli.dev import wt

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
        items = wt.survey(self.wt, self.find_pr, list(tracking) if tracking is not None else None,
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
        (self.wt / 'notes').mkdir()
        (self.wt / 'notes' / 'plan.txt').write_text('x', encoding='utf-8')
        verdicts, _ = self.survey(tracking=[('wip-x', 'continue in named today')], sessions=[self.wt / 'used'])
        self.assertEqual(verdicts['pushed'], ('remove', 'no PR; clean, and HEAD is published'))
        self.assertEqual(verdicts['dirty'], ('archive', 'local changes: 0 tracked, 1 untracked'))
        self.assertEqual(verdicts['named'], ('keep', 'tracked work names it (wip-x)'))
        self.assertEqual(verdicts['active'], ('keep', 'its PR is active'))
        self.assertEqual(verdicts['local'], ('archive', 'no PR, and HEAD is not published anywhere we can see'))
        self.assertEqual(verdicts['used'], ('keep', 'an app session uses it'))
        self.assertEqual(verdicts['scratch'], ('remove', 'an empty folder'))
        self.assertEqual(verdicts['notes'], ('archive', 'a plain folder, not Git'))
        self.assertEqual(self.survey(now=None)[0]['notes'], ('keep', 'it changed in the last 24 hours'))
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
        self.assertEqual([source for source, _ in wt._open_wips(work)], ['wip-later', 'wip-live'])
        # A milestone kept in its parent's folder is tracked work too, and alone keeps the worktree it names.
        (work.parent / 'wip' / 'live').mkdir()
        (work.parent / 'wip' / 'live' / 'wip-milestone.md').write_text('# M\n\nContinue in deferral.\n',
                                                                       encoding='utf-8')
        self.assertEqual([source for source, _ in wt._open_wips(work)],
                         ['live/wip-milestone', 'wip-later', 'wip-live'])
        self.add('deferral')
        self.assertEqual(self.survey(tracking=wt._open_wips(work))[0]['deferral'],
                         ('keep', 'tracked work names it (live/wip-milestone)'))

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
        (self.wt / 'leftover').mkdir()
        _, items = self.survey()
        results = {item['name']: wt.remove(item) for item in items if item['verdict'] == 'remove'}
        self.assertEqual(results, {'done': 'removed; branch done deleted', 'kept': 'removed', 'pushed': 'removed',
                                   'leftover': 'removed'})
        self.assertFalse(done.exists() or (self.wt / 'leftover').exists())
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
        results = {item['name']: wt.remove(item) for item in items if item['verdict'] == 'remove'}
        self.assertEqual(results, {'edited': 'not removed: it has local changes since the survey; ask',
                                   'moved': 'not removed: its HEAD changed since the survey; ask'})
        self.assertTrue((edited / 'late.txt').exists())

    def test_archive_moves_what_it_keeps_and_records_it_with_a_claim_by_date(self):
        dirty = self.add('dirty', push=False)
        (dirty / 'new.txt').write_text('keep me', encoding='utf-8')
        moved = self.add('moved', push=False)
        orphan = self.add('orphan', push=False)
        shutil.rmtree(self.main / '.git' / 'worktrees' / 'orphan')
        _, items = self.survey()
        self.assertEqual({item['name']: item['verdict'] for item in items},
                         {'dirty': 'archive', 'moved': 'archive', 'orphan': 'archive'})
        (moved / 'late.txt').write_text('x', encoding='utf-8')
        self.git(moved, 'add', '--all')
        self.git(moved, 'commit', '--quiet', '-m', 'late')
        folder = self.root / '_archive' / '2026-12-17'
        results = {item['name']: wt.archive(item, folder) for item in items}
        self.assertEqual(results, {'dirty': 'archived', 'orphan': 'archived',
                                   'moved': 'not archived: its HEAD changed since the survey; ask'})
        self.assertEqual((folder / 'dirty' / 'new.txt').read_text(encoding='utf-8'), 'keep me')
        self.assertEqual(self.git(folder / 'dirty', 'status', '--porcelain'), '?? new.txt')
        self.assertTrue((folder / 'orphan' / 'orphan.txt').exists())
        self.assertFalse(dirty.exists() or orphan.exists())
        self.assertTrue(moved.exists())
        now = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
        dirty_row = ('dirty', 'dirty', 'local changes: 0 tracked, 1 untracked', 'git worktree move')
        wt.record(folder, [dirty_row], now)
        wt.record(folder, [('temp/x', 'none', 'unchanged for 9 days, and nothing names it', 'plain move')], now)
        text = (folder / 'README.md').read_text(encoding='utf-8')
        self.assertIn('Claim an item by 2027-01-16', text)
        self.assertEqual(text.count(wt.ROW), 1)
        self.assertTrue(text.endswith(
            '| `dirty` | dirty | local changes: 0 tracked, 1 untracked | git worktree move |\n'
            '| `temp/x` | none | unchanged for 9 days, and nothing names it | plain move |\n'))

    def test_temp_entries_are_judged_by_reference_and_age_and_deleted_only_when_still_old(self):
        temp, now = self.root / 'temp', datetime.now(timezone.utc)
        for name, days in (('fresh.log', 1), ('old-handover', 40), ('review-old', 10), ('validation', 40),
                           ('changed.txt', 40)):
            path = temp / name
            if '.' in name:
                path.parent.mkdir(exist_ok=True)
                path.write_text('x', encoding='utf-8')
            else:
                (path / 'deep').mkdir(parents=True)
                (path / 'deep' / 'locked.txt').write_text('x', encoding='utf-8')
                os.chmod(path / 'deep' / 'locked.txt', stat.S_IREAD)
            stamp = (now - timedelta(days=days)).timestamp()
            for inner in [path, *path.rglob('*')]:
                os.utime(inner, (stamp, stamp))
        tracking = [('ledger.txt', r'moved to D:\work\temp\old-handover until it retires')]
        judged = {item['name']: (item['verdict'], item['why']) for item in wt.temp_survey(temp, tracking, now)}
        self.assertEqual(judged, {'fresh.log': ('keep', 'it changed in the last 7 days'),
                                  'old-handover': ('keep', 'tracked work names it (ledger.txt)'),
                                  'review-old': ('archive', 'unchanged for 10 days, and nothing names it'),
                                  'validation': ('delete', 'unchanged for 40 days, and nothing names it'),
                                  'changed.txt': ('delete', 'unchanged for 40 days, and nothing names it')})
        self.assertEqual(wt.temp_survey(temp, None, now)[0]['why'], "couldn't read tracked work")
        (temp / 'changed.txt').write_text('new', encoding='utf-8')
        entries = {item['name']: item for item in wt.temp_survey(temp, tracking, now)}
        self.assertEqual(wt.delete_temp(entries['validation'], now), 'deleted')
        self.assertFalse((temp / 'validation').exists())
        self.assertTrue(wt.delete_temp({'path': str(temp / 'changed.txt')}, now).startswith('not deleted'))
        self.assertTrue((temp / 'changed.txt').exists())


if __name__ == '__main__':
    unittest.main(verbosity=2, buffer=True)

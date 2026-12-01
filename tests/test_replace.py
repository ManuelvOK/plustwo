# SPDX-License-Identifier: Zlib
"""Checks of stacks that bring back submitted changes: uploaded again after
a review elsewhere, they replace their old commits on the base branch, and
a submit writes them in place and replays the later base commits.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_stacks import ENVIRONMENT, ROOT, Repository

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))
from plustwo.git.repository import Repository as GitRepository
from plustwo.review.changes import find_change, related_changes, submitted_from
from plustwo.review.patch_sets import patch_sets_of
from plustwo.review.stacks import replacement


class ReplaceTest(unittest.TestCase):

    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix='plustwo-replace-')
        self.repo = Repository(self.directory)

    def tearDown(self):
        shutil.rmtree(self.directory)

    def change_id(self, revision):
        return self.repo.git('log', '-1', '--format=%(trailers:key=Change-Id,valueonly)',
                             revision)

    def subjects(self, revision='main'):
        return self.repo.git('log', '--format=%s', revision).split('\n')

    def base(self):
        """main = Base a b c x1 x2, plain commits with Change-Ids."""
        repo = self.repo
        for name in ('a', 'b', 'c', 'x1', 'x2'):
            repo.commit(f'{name}.txt', f'{name}\n', f'Add {name}')

    def reopen(self, names=('a', 'b', 'c'), branch='again', below='main~5'):
        """Brings back the commits of some subjects on a branch from below,
        the first one amended."""
        repo = self.repo
        repo.git('switch', '--quiet', '-c', branch, below)
        for index, name in enumerate(names):
            repo.git('cherry-pick', repo.git('log', '-1', '--format=%H',
                                             f'--grep=^Add {name}$', 'main'))
            if 0 == index:
                repo.write(f'{name}.txt', f'{name} fixed\n')
                repo.git('commit', '--quiet', '--amend', '--no-edit', '-a')

    def approve_all(self, count):
        for number in range(1, count + 1):
            self.repo.approve(str(number))

    def test_stale_submitted_lookup(self):
        # A watch that read the stacks while an upload wrote the reopened
        # change's patch set but not yet the stack ref saw it submitted.
        # Getting the lock after the upload, it must not add the base
        # commit as a patch set: the change is in the stack again
        repo = self.repo
        self.base()
        self.reopen()
        repo.change('upload', '--topic', 'again')
        repo.write('c.txt', 'c fixed\n')
        repo.git('commit', '--quiet', '--amend', '--no-edit', '-a')
        repo.change('upload')
        change_id = self.change_id('main~2')
        git_repository = GitRepository(self.directory)
        before = patch_sets_of(git_repository, change_id)
        submitted_from(git_repository, change_id, repo.git('rev-parse', 'main~2'), 'main')
        self.assertEqual(before, patch_sets_of(git_repository, change_id))
        self.assertNotIn('Recently submitted (1)', repo.change('list'))

    def test_whole_in_place(self):
        repo = self.repo
        self.base()
        old_main = repo.git('rev-parse', 'main')
        self.reopen()
        stack = repo.git('rev-parse', 'HEAD')
        repo.change('upload', '--topic', 'again')
        listing = repo.change('list')
        self.assertIn('replaces 3 changes on main', listing)
        self.approve_all(3)
        output = repo.change('submit', '3')
        self.assertIn('main rewritten: replaced 3, replayed 2', output)
        self.assertEqual(['Add x2', 'Add x1', 'Add c', 'Add b', 'Add a', 'Base'],
                         self.subjects())
        self.assertEqual(stack, repo.git('rev-parse', 'main~2'))
        self.assertEqual('a fixed', repo.git('show', 'main:a.txt'))
        self.assertEqual('x2', repo.git('show', 'main:x2.txt'))
        self.assertFalse(repo.stack('again'))
        # git reset can undo it
        self.assertIn('plustwo: submit again in place, replaces 3, replays 2',
                      repo.git('reflog', '-1', 'main'))
        self.assertEqual(old_main, repo.git('rev-parse', 'main@{1}'))
        self.assertIn('(Submitted)', repo.change('show', self.change_id('main~2')[:8]))

    def test_partial_in_place_and_relation_chain(self):
        repo = self.repo
        self.base()
        self.reopen()
        repo.change('upload', '--topic', 'again')
        ids = [self.change_id(f'HEAD~{index}') for index in (2, 1, 0)]
        self.approve_all(3)
        self.assertIn('Submitted: ' + ids[0][:8], repo.change('submit', '1'))
        self.assertEqual(['Add x2', 'Add x1', 'Add c', 'Add b', 'Add a', 'Base'],
                         self.subjects())
        self.assertEqual(repo.git('rev-parse', 'again~2'), repo.git('rev-parse', 'main~4'))
        self.assertEqual('a fixed', repo.git('show', 'main:a.txt'))
        # The rest replaces the copies of b and c, which are in review and
        # get no patch sets from the base.
        self.assertIn('replaces 2 changes on main', repo.change('list'))
        for change_id in ids[1:]:
            self.assertEqual(1, len(repo.git('for-each-ref',
                                             f'refs/plustwo/patchsets/{change_id}/').split('\n')))
        environment = dict(os.environ)
        os.environ.update(ENVIRONMENT)
        try:
            repository = GitRepository(self.directory)
            for change_id in ids:
                stack = related_changes(find_change(repository, change_id[:8]))
                self.assertEqual(ids, [other.change_id for other in stack])
                self.assertEqual([True, False, False], [other.is_submitted for other in stack])
        finally:
            os.environ.clear()
            os.environ.update(environment)
        self.assertIn('Submitted', repo.change('submit', ids[2][:8]))
        self.assertEqual(['Add x2', 'Add x1', 'Add c', 'Add b', 'Add a', 'Base'],
                         self.subjects())
        self.assertEqual(repo.git('rev-parse', 'again'), repo.git('rev-parse', 'main~2'))

    def test_missing_commit_in_between(self):
        repo = self.repo
        repo.commit('a.txt', 'a\n', 'Add a')
        repo.commit('y.txt', 'y\n', 'Add y')
        repo.commit('b.txt', 'b\n', 'Add b')
        repo.commit('x1.txt', 'x1\n', 'Add x1')
        main = repo.git('rev-parse', 'main')
        self.reopen(('a', 'b'), below='main~4')
        repo.change('upload', '--topic', 'again')
        self.approve_all(2)
        output = repo.change('submit', '2', check=False)
        self.assertIn('Add y has to be in the stack', output)
        self.assertEqual(main, repo.git('rev-parse', 'main'))

    def test_conflict_changes_nothing(self):
        repo = self.repo
        repo.commit('a.txt', 'a\n', 'Add a')
        repo.commit('a.txt', 'a\nmore\n', 'Extend a')
        main = repo.git('rev-parse', 'main')
        self.reopen(('a',), below='main~2')
        stack = repo.git('rev-parse', 'HEAD')
        repo.change('upload', '--topic', 'again')
        self.approve_all(1)
        output = repo.change('submit', '1', check=False)
        self.assertIn('Extend a on main conflicts with the stack again', output)
        self.assertEqual(main, repo.git('rev-parse', 'main'))
        self.assertEqual(stack, repo.stack('again'))
        inbox = repo.change('inbox')
        self.assertIn('Extend a on main conflicts, take it into the stack', inbox)
        # Taken in, the stack replaces both and the request is gone
        repo.git('cherry-pick', '--strategy-option=theirs', main)
        repo.change('upload')
        self.assertNotIn('conflicts', repo.change('inbox'))
        self.assertIn('replaces 2 changes on main', repo.change('list'))

    def test_conflict_with_own_old_version(self):
        # Submitting the lower change alone replays the old version of the
        # higher one, which conflicts: it is in the stack already, so the
        # author gets no request, the reviewer is told to submit both
        repo = self.repo
        repo.commit('a.txt', 'a\n', 'Add a')
        repo.commit('a.txt', 'a\nmore\n', 'Extend a')
        main = repo.git('rev-parse', 'main')
        repo.git('switch', '--quiet', '-c', 'again', 'main~2')
        repo.git('cherry-pick', 'main~1')
        repo.write('a.txt', 'a fixed\n')
        repo.git('commit', '--quiet', '--amend', '--no-edit', '-a')
        repo.git('cherry-pick', '--strategy-option=theirs', 'main')
        repo.write('a.txt', 'a fixed\nmore\n')
        repo.git('commit', '--quiet', '--amend', '--no-edit', '-a')
        repo.change('upload', '--topic', 'again')
        self.assertIn('replaces 2 changes on main', repo.change('list'))
        self.approve_all(2)
        output = repo.change('submit', '1', check=False)
        self.assertIn(f'the old version of {self.change_id("main")[:8]} in this stack', output)
        self.assertIn('Submit them together', output)
        self.assertEqual(main, repo.git('rev-parse', 'main'))
        self.assertNotIn('conflicts', repo.change('inbox'))
        self.assertIn('replaced 2', repo.change('submit', '2'))
        self.assertEqual('a fixed\nmore', repo.git('show', 'main:a.txt'))

    def test_base_checked_out_here(self):
        repo = self.repo
        self.base()
        self.reopen()
        repo.change('upload', '--topic', 'again')
        self.approve_all(3)
        repo.git('switch', '--quiet', 'main')
        # A local change the rewrite would lose: refused, nothing changes
        main = repo.git('rev-parse', 'main')
        repo.write('a.txt', 'local\n')
        self.assertIn('local changes', repo.change('submit', '3', check=False))
        self.assertEqual(main, repo.git('rev-parse', 'main'))
        repo.git('checkout', '--quiet', '--', 'a.txt')
        # One it keeps
        repo.write('base.txt', 'local\n')
        self.assertIn('Submitted', repo.change('submit', '3'))
        self.assertEqual('main', repo.git('symbolic-ref', '--short', 'HEAD'))
        self.assertEqual(repo.git('rev-parse', 'again'), repo.git('rev-parse', 'main~2'))
        self.assertEqual('a fixed\n', (repo.path / 'a.txt').read_text())
        self.assertEqual('local\n', (repo.path / 'base.txt').read_text())
        self.assertIn('plustwo: submit again in place', repo.git('reflog', '-1', 'main'))

    def test_stack_on_top_moves_along(self):
        repo = self.repo
        self.base()
        repo.git('switch', '--quiet', '-c', 'later', 'main')
        repo.commit('s.txt', 's\n', 'Add s')
        repo.change('upload')
        self.reopen()
        repo.change('upload', '--topic', 'again')
        # Numbers: again first (sorted topics), then later
        self.approve_all(3)
        output = repo.change('submit', '3')
        self.assertIn('later: moved onto the rewritten main', output)
        self.assertEqual(repo.git('rev-parse', 'main'),
                         repo.git('rev-parse', 'refs/plustwo/stacks/later~1'))
        show = repo.change('show', '1')
        self.assertIn('Add s', show)
        self.assertEqual(2, len(repo.git('for-each-ref', 'refs/plustwo/patchsets/'
                                         + self.change_id('later') + '/').split('\n')))

    def test_listing_safety_net(self):
        # A rewrite of the base by hand leaves the old submitted commits
        # below a stack, which never become part of it.
        repo = self.repo
        repo.git('switch', '--quiet', '-c', 'feature')
        repo.commit('a.txt', 'a\n', 'Add a')
        repo.commit('b.txt', 'b\n', 'Add b')
        repo.change('upload')
        self.approve_all(2)
        repo.change('submit', '2')
        repo.git('switch', '--quiet', '-c', 'later', 'main')
        repo.commit('s.txt', 's\n', 'Add s')
        repo.change('upload')
        self.reopen(('a', 'b'), branch='rewrite', below='main~2')
        repo.git('branch', '--force', 'main', 'rewrite')
        listing = repo.change('list')
        self.assertIn('Add s', listing)
        in_review = listing.split('Recently submitted')[0]
        self.assertNotIn('Add a', in_review)
        self.assertNotIn('Add b', in_review)
        self.assertIn('(Submitted)', repo.change('show', self.change_id('main')[:8]))
        # The rebase takes only its own commit.
        self.assertIn('rebased, 1 new', repo.change('rebase', '--topic', 'later'))
        self.assertEqual(repo.git('rev-parse', 'main'),
                         repo.git('rev-parse', 'refs/plustwo/stacks/later~1'))

    def test_no_rebase(self):
        # A replacing stack needs no rebase and refuses one, the submit
        # replays the base onto it
        repo = self.repo
        self.base()
        self.reopen()
        repo.change('upload', '--topic', 'again')
        stack = repo.stack('again')
        self.assertNotIn('rebase', repo.change('list'))
        output = repo.change('rebase', '--topic', 'again', check=False)
        self.assertIn('again replaces 3 changes on main, a submit replays main onto it', output)
        self.assertEqual(stack, repo.stack('again'))
        rewrite = replacement(GitRepository(repo.path), 'again')
        self.assertEqual('replaces 3 on main', rewrite.label(is_short=True))

    def test_replay_error(self):
        # git can't write the replayed commits without a committer: an
        # error, no traceback, the base stays
        repo = self.repo
        self.base()
        self.reopen()
        repo.change('upload', '--topic', 'again')
        self.approve_all(3)
        main = repo.git('rev-parse', 'main')
        repo.git('config', 'user.useConfigOnly', 'true')
        environment = {key: value for key, value in ENVIRONMENT.items()
                       if not key.startswith(('GIT_COMMITTER_', 'EMAIL'))}
        result = subprocess.run([str(ROOT / 'plustwo'), 'submit', '3'], cwd=repo.path,
                                env=environment, capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertNotIn('Traceback', result.stderr)
        self.assertIn('Committer identity unknown', result.stderr)
        self.assertEqual(main, repo.git('rev-parse', 'main'))

    def test_topic_on_reopen(self):
        repo = self.repo
        repo.git('switch', '--quiet', '-c', 'feature')
        repo.commit('a.txt', 'a\n', 'Add a')
        repo.commit('b.txt', 'b\n', 'Add b')
        repo.change('upload')
        self.approve_all(2)
        repo.change('submit', '2')
        repo.git('switch', '--quiet', 'main')
        repo.commit('x.txt', 'x\n', 'Add x')
        self.reopen(('a', 'b'), branch='fix', below='main~3')
        repo.change('upload')
        self.assertTrue(repo.stack('feature'))
        self.assertFalse(repo.stack('fix'))
        self.approve_all(2)
        self.assertIn('main rewritten: replaced 2, replayed 1', repo.change('submit', '2'))
        self.assertEqual(['Add x', 'Add b', 'Add a', 'Base'], self.subjects())


if __name__ == '__main__':
    unittest.main()

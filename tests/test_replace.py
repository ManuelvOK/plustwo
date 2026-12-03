# SPDX-License-Identifier: Zlib
"""Checks of stacks that reopen submitted changes: uploaded again after a
review elsewhere, they take everything above them on the base branch back
into review and replace those commits. A submit writes them in place, the
commits above the submitted change leave the base and stay in review.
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
from plustwo.review.changes import changes_in_stack
from plustwo.review.stacks import replacement
from plustwo.review.submit import ON_BASE_MARK, stack_marks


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

    def in_environment(self, function):
        """Runs a function with the test's git environment."""
        environment = dict(os.environ)
        os.environ.update(ENVIRONMENT)
        try:
            return function(GitRepository(self.directory))
        finally:
            os.environ.clear()
            os.environ.update(environment)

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

    def test_reopen_takes_the_rest_along(self):
        # Reopening a takes everything above it on the base into review:
        # b and c from the upload, x1 and x2 replayed on top
        repo = self.repo
        self.base()
        main = repo.git('rev-parse', 'main')
        self.reopen()
        output = repo.change('upload', '--topic', 'again')
        self.assertEqual(5, output.count(': patch set 1'))
        self.assertEqual(main, repo.git('rev-parse', 'main'))
        self.assertEqual(['Add x2', 'Add x1', 'Add c', 'Add b', 'Add a', 'Base'],
                         self.subjects('refs/plustwo/stacks/again'))
        # The branch takes the replayed commits, it holds what is in review
        self.assertIn('moved up by the 2 reopened commit(s)', output)
        self.assertEqual(repo.git('rev-parse', 'HEAD'),
                         repo.git('rev-parse', 'refs/plustwo/stacks/again'))
        self.assertIn('replaces 5 changes on main', repo.change('list'))
        # Changes whose old commit is on the base get the grey S
        marks = self.in_environment(lambda repository: stack_marks(changes_in_stack(repository)))
        self.assertEqual({ON_BASE_MARK}, set(marks.values()))
        self.assertEqual(5, len(marks))

    def test_whole_in_place(self):
        repo = self.repo
        self.base()
        old_main = repo.git('rev-parse', 'main')
        self.reopen()
        repo.change('upload', '--topic', 'again')
        stack = repo.stack('again')
        self.approve_all(5)
        output = repo.change('submit', '5')
        self.assertIn('main rewritten: replaced 5', output)
        self.assertNotIn('Left main', output)
        self.assertEqual(['Add x2', 'Add x1', 'Add c', 'Add b', 'Add a', 'Base'],
                         self.subjects())
        self.assertEqual(stack, repo.git('rev-parse', 'main'))
        self.assertEqual('a fixed', repo.git('show', 'main:a.txt'))
        self.assertEqual('x2', repo.git('show', 'main:x2.txt'))
        self.assertFalse(repo.stack('again'))
        # git reset can undo it
        self.assertIn('plustwo: submit again in place, replaces 5',
                      repo.git('reflog', '-1', 'main'))
        self.assertEqual(old_main, repo.git('rev-parse', 'main@{1}'))
        self.assertIn('(Submitted)', repo.change('show', self.change_id('main~2')[:8]))

    def test_cut_back(self):
        # Submitting the lowest change cuts the base back to it, the rest
        # leaves the base and stays in review, plainly on top of it
        repo = self.repo
        self.base()
        self.reopen()
        repo.change('upload', '--topic', 'again')
        ids = [self.change_id(f'refs/plustwo/stacks/again~{index}') for index in range(4, -1, -1)]
        self.approve_all(5)
        output = repo.change('submit', '1')
        self.assertIn('Submitted: ' + ids[0][:8], output)
        self.assertIn('Left main, still in review: '
                      + ', '.join(change_id[:8] for change_id in ids[1:]), output)
        self.assertEqual(['Add a', 'Base'], self.subjects())
        self.assertEqual('a fixed', repo.git('show', 'main:a.txt'))
        listing = repo.change('list')
        self.assertNotIn('replaces', listing)
        self.assertNotIn('Recently submitted (2)', listing)
        # The old commits that left get no patch sets from the base
        for change_id in ids[1:]:
            self.assertEqual(1, len(repo.git('for-each-ref',
                                             f'refs/plustwo/patchsets/{change_id}/').split('\n')))

        def stack_of(repository):
            return [(other.change_id, other.is_submitted)
                    for other in related_changes(find_change(repository, ids[2][:8]))]
        self.assertEqual([(ids[0], True)] + [(change_id, False) for change_id in ids[1:]],
                         self.in_environment(stack_of))
        # Their votes are still there: the rest goes in with one submit
        self.assertIn('Submitted', repo.change('submit', ids[4][:8]))
        self.assertEqual(['Add x2', 'Add x1', 'Add c', 'Add b', 'Add a', 'Base'],
                         self.subjects())
        self.assertEqual(repo.git('rev-parse', 'refs/plustwo/patchsets/' + ids[4] + '/1'),
                         repo.git('rev-parse', 'main'))

    def test_missing_commit_below(self):
        # A base commit between reopened ones has to be in the upload
        repo = self.repo
        repo.commit('a.txt', 'a\n', 'Add a')
        repo.commit('y.txt', 'y\n', 'Add y')
        repo.commit('b.txt', 'b\n', 'Add b')
        repo.commit('x1.txt', 'x1\n', 'Add x1')
        self.reopen(('a', 'b'), below='main~4')
        output = repo.change('upload', '--topic', 'again', check=False)
        self.assertIn('Add y on main is below a reopened change, the upload has to contain it',
                      output)
        self.assertFalse(repo.stack('again'))

    def test_rest_that_does_not_fit(self):
        # The commit above doesn't apply onto the reopened one: the upload
        # refuses, the author takes it in by hand
        repo = self.repo
        repo.commit('a.txt', 'a\n', 'Add a')
        repo.commit('a.txt', 'a\nmore\n', 'Extend a')
        main = repo.git('rev-parse', 'main')
        self.reopen(('a',), below='main~2')
        output = repo.change('upload', '--topic', 'again', check=False)
        self.assertIn('Extend a goes back into review with the reopened changes, but it does '
                      'not apply on top of them', output)
        self.assertFalse(repo.stack('again'))
        repo.git('cherry-pick', '--strategy-option=theirs', main)
        repo.change('upload', '--topic', 'again')
        self.assertIn('replaces 2 changes on main', repo.change('list'))

    def test_reopen_below_an_open_stack(self):
        # c reopened, then b: b goes in below, c keeps its new version
        repo = self.repo
        self.base()
        self.reopen(('c',), below='main~3')
        repo.change('upload', '--topic', 'again')
        self.reopen(('b',), branch='lower', below='main~4')
        output = repo.change('upload', check=False)
        self.assertIn('again', output)
        self.assertFalse(repo.stack('lower'))
        self.assertEqual(['Add x2', 'Add x1', 'Add c', 'Add b', 'Base'],
                         self.subjects('refs/plustwo/stacks/again')[:4] + ['Base'])
        self.assertEqual('b fixed', repo.git('show', 'refs/plustwo/stacks/again:b.txt'))
        self.assertEqual('c fixed', repo.git('show', 'refs/plustwo/stacks/again:c.txt'))
        self.assertIn('replaces 4 changes on main', repo.change('list'))

    def test_base_checked_out_here(self):
        repo = self.repo
        self.base()
        self.reopen()
        repo.change('upload', '--topic', 'again')
        self.approve_all(5)
        repo.git('switch', '--quiet', 'main')
        # A local change the rewrite would lose: refused, nothing changes
        main = repo.git('rev-parse', 'main')
        repo.write('a.txt', 'local\n')
        self.assertIn('local changes', repo.change('submit', '5', check=False))
        self.assertEqual(main, repo.git('rev-parse', 'main'))
        repo.git('checkout', '--quiet', '--', 'a.txt')
        # One it keeps
        repo.write('base.txt', 'local\n')
        self.assertIn('Submitted', repo.change('submit', '5'))
        self.assertEqual('main', repo.git('symbolic-ref', '--short', 'HEAD'))
        self.assertEqual(repo.git('rev-parse', 'again'), repo.git('rev-parse', 'main'))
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
        self.approve_all(5)
        output = repo.change('submit', '5')
        self.assertIn('later: moved onto the rewritten main', output)
        self.assertEqual(repo.git('rev-parse', 'main'),
                         repo.git('rev-parse', 'refs/plustwo/stacks/later~1'))
        show = repo.change('show', '1')
        self.assertIn('Add s', show)
        self.assertEqual(2, len(repo.git('for-each-ref', 'refs/plustwo/patchsets/'
                                         + self.change_id('later') + '/').split('\n')))

    def test_stack_on_top_of_a_cut(self):
        # The commit below the stack left the base: the stack keeps only
        # its own commit, the author is asked to rebase, the reviewer's
        # rebase refuses
        repo = self.repo
        self.base()
        repo.git('switch', '--quiet', '-c', 'later', 'main')
        repo.commit('s.txt', 's\n', 'Add s')
        repo.change('upload')
        self.reopen()
        repo.change('upload', '--topic', 'again')
        self.approve_all(5)
        output = repo.change('submit', '1')
        self.assertIn('later: does not fit onto the rewritten main', output)
        stack = repo.stack('later')
        listing = repo.change('list')
        self.assertIn('Outgoing (5)', listing)
        self.assertEqual(1, listing.count('Add x2'))
        self.assertIn('rebase', repo.change('inbox'))
        output = repo.change('rebase', '--topic', 'later', check=False)
        self.assertIn('the author has to rebase it', output)
        self.assertEqual(stack, repo.stack('later'))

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
        # writes it in place
        repo = self.repo
        self.base()
        self.reopen()
        repo.change('upload', '--topic', 'again')
        stack = repo.stack('again')
        self.assertNotIn('rebase', repo.change('list'))
        output = repo.change('rebase', '--topic', 'again', check=False)
        self.assertIn('again replaces 5 changes on main, a submit writes it in place', output)
        self.assertEqual(stack, repo.stack('again'))
        rewrite = replacement(GitRepository(repo.path), 'again')
        self.assertEqual('replaces 5 on main', rewrite.label(is_short=True))

    def test_replay_error(self):
        # git can't write the commits taken along without a committer: an
        # error, no traceback, no stack
        repo = self.repo
        self.base()
        self.reopen()
        repo.git('config', 'user.useConfigOnly', 'true')
        environment = {key: value for key, value in ENVIRONMENT.items()
                       if not key.startswith(('GIT_COMMITTER_', 'EMAIL'))}
        result = subprocess.run([str(ROOT / 'plustwo'), 'upload', '--topic', 'again'],
                                cwd=repo.path, env=environment, capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertNotIn('Traceback', result.stderr)
        self.assertIn('Committer identity unknown', result.stderr)
        self.assertFalse(repo.stack('again'))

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
        self.approve_all(3)
        self.assertIn('main rewritten: replaced 3', repo.change('submit', '3'))
        self.assertEqual(['Add x', 'Add b', 'Add a', 'Base'], self.subjects())


if __name__ == '__main__':
    unittest.main()

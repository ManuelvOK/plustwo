# SPDX-License-Identifier: Zlib
"""Checks of the base branches of stacks: an upload keeps a stack's base,
--base and move-stack move it, and a base branch moved back doesn't give
its submitted commits to the stacks on top.
"""

import shutil
import tempfile
import unittest

from test_stacks import Repository


class BaseTest(unittest.TestCase):

    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix='plustwo-bases-')
        self.repo = Repository(self.directory)

    def tearDown(self):
        shutil.rmtree(self.directory)

    def branch_with(self, branch, start, name):
        """A branch from start with one commit adding a file."""
        self.repo.git('switch', '--quiet', '-c', branch, start)
        self.repo.commit(f'{name}.txt', f'{name}\n', f'Add {name}')

    def base(self, topic):
        return self.repo.git('symbolic-ref', f'refs/plustwo/bases/{topic}')

    def test_upload_keeps_the_base(self):
        # Stacks on two bases: the setting only decides for new stacks
        repo = self.repo
        self.branch_with('one', 'main', 'one')
        self.branch_with('two', 'main', 'two')
        self.branch_with('s1', 'one', 's1')
        repo.change('config', 'review.base', 'one')
        repo.change('upload')
        self.branch_with('s2', 'two', 's2')
        repo.change('config', 'review.base', 'two')
        repo.change('upload')
        repo.git('switch', '--quiet', 's1')
        repo.commit('s1.txt', 's1 again\n', 'More s1')
        output = repo.change('upload')
        self.assertNotIn('moved', output)
        self.assertEqual('refs/heads/one', self.base('s1'))
        # A branch on top of s1 grows it, on its base
        self.branch_with('s1-more', 's1', 's1b')
        self.assertIn('added to stack s1', repo.change('upload'))
        self.assertEqual('refs/heads/one', self.base('s1'))
        # --base moves it
        self.assertIn('s1: moved from one to main', repo.change('upload', '--base', 'main'))
        self.assertEqual('refs/heads/main', self.base('s1'))
        self.assertIn('there is no branch nope',
                      repo.change('upload', '--base', 'nope', check=False))

    def test_move_stack(self):
        repo = self.repo
        self.branch_with('one', 'main', 'one')
        self.branch_with('feature', 'one', 'f')
        repo.change('config', 'review.base', 'one')
        repo.change('upload')
        # main lacks the commit of one below the stack, it would join it
        output = repo.change('move-stack', 'feature', 'main', check=False)
        self.assertIn('main lacks commits of one below the stack feature', output)
        self.assertEqual('refs/heads/one', self.base('feature'))
        # A branch that has it takes the stack as it is
        repo.git('branch', 'next', 'one')
        self.assertIn('feature: moved from one to next',
                      repo.change('move-stack', 'feature', 'next'))
        self.assertEqual('refs/heads/next', self.base('feature'))
        self.assertIn('on next already', repo.change('move-stack', 'feature', 'next',
                                                     check=False))

    def test_base_moved_back(self):
        # Submitted commits above a base moved back stay out of the stacks,
        # and moving it forward again submits nothing
        repo = self.repo
        repo.git('switch', '--quiet', '-c', 'early')
        repo.commit('a.txt', 'a\n', 'Add a')
        repo.commit('b.txt', 'b\n', 'Add b')
        repo.change('upload')
        repo.approve('2')
        repo.approve('1')
        repo.change('submit', '2')
        submitted = repo.git('rev-parse', 'main')
        self.branch_with('later', 'main', 'c')
        repo.change('upload')
        repo.git('branch', '--force', 'main', 'main~2')
        listing = repo.change('list')
        self.assertIn('Outgoing (1)', listing)
        self.assertIn('Add c', listing)
        self.assertNotIn('Add a', listing)
        # An upload leaves them out too: no new patch sets, no reopen
        repo.commit('c.txt', 'c again\n', 'More c')
        output = repo.change('upload')
        self.assertIn('patch set 1', output)
        self.assertNotIn('patch set 2', output)
        self.assertEqual('refs/heads/main', self.base('later'))
        self.assertTrue(repo.stack('later'))
        repo.git('branch', '--force', 'main', submitted)
        listing = repo.change('list')
        self.assertIn('Outgoing (2)', listing)
        self.assertIn('Recently submitted (2)', listing)


if __name__ == '__main__':
    unittest.main()

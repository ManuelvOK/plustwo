# SPDX-License-Identifier: Zlib
"""Checks of submitted changes: found by their Change-Id on the base branch
after it was rebased or amended, written on after the submit, listed as
recently submitted.
"""

import shutil
import tempfile
import unittest

from test_stacks import Repository


class SubmittedTest(unittest.TestCase):

    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix='plustwo-submitted-')
        self.repo = Repository(self.directory)

    def tearDown(self):
        shutil.rmtree(self.directory)

    def submitted_stack(self):
        """Uploads two changes, comments on the second, submits both.
        Returns the second's Change-Id."""
        repo = self.repo
        repo.git('switch', '--quiet', '-c', 'feature')
        repo.commit('a.txt', 'a\n', 'Add a')
        repo.commit('b.txt', 'b\n', 'Add b')
        repo.change('upload')
        repo.change('comment', '2', 'b.txt:1', 'Fine for now', '--resolved')
        repo.approve('1')
        repo.approve('2')
        self.assertIn('Submitted', repo.change('submit', '2'))
        repo.git('switch', '--quiet', 'main')
        return repo.git('log', '-1', '--format=%(trailers:key=Change-Id,valueonly)', 'main')

    def patch_sets(self, change_id):
        output = self.repo.git('for-each-ref', '--format=%(objectname)',
                               f'refs/plustwo/patchsets/{change_id}/')
        return output.split('\n')

    def test_base_rebased_after_submit(self):
        repo = self.repo
        change_id = self.submitted_stack()
        old = repo.git('rev-parse', 'main')
        # Something slips in below the submitted changes
        repo.git('switch', '--quiet', '-c', 'below', 'main~2')
        repo.commit('x.txt', 'x\n', 'Add x')
        repo.git('rebase', '--quiet', 'below', 'main')
        new = repo.git('rev-parse', 'main')
        self.assertNotEqual(old, new)
        show = repo.change('show', change_id[:8])
        self.assertIn('(Submitted)', show)
        self.assertIn('Fine for now', show)
        self.assertEqual(self.patch_sets(change_id), [old, new])
        # A trivial rebase keeps Code-Review
        self.assertIn('copied from PS1', show)
        # Found once, the next look adds nothing
        repo.change('show', change_id[:8])
        self.assertEqual(len(self.patch_sets(change_id)), 2)

    def test_amended_on_base(self):
        repo = self.repo
        change_id = self.submitted_stack()
        repo.write('b.txt', 'b fixed\n')
        repo.git('commit', '--quiet', '--amend', '--no-edit', '-a')
        show = repo.change('show', change_id[:8])
        self.assertIn('(Submitted)', show)
        self.assertIn('Fine for now', show)
        self.assertEqual(self.patch_sets(change_id)[-1], repo.git('rev-parse', 'main'))
        # Rework drops Code-Review+2 from the new patch set
        self.assertIn('(older patch set)', show)
        self.assertNotIn('copied from PS1', show)


if __name__ == '__main__':
    unittest.main()

# SPDX-License-Identifier: Zlib
"""Checks of submitted changes: found by their Change-Id on the base branch
after it was rebased or amended, written on after the submit, listed as
recently submitted.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_stacks import ENVIRONMENT, FUTURE, ROOT, Repository

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))
from plustwo.git.repository import Repository as GitRepository
from plustwo.web.server import make_server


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
        self.rebase_base()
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

    def rebase_base(self):
        """Slips a commit in below the submitted changes."""
        repo = self.repo
        repo.git('switch', '--quiet', '-c', 'below', 'main~2')
        repo.commit('x.txt', 'x\n', 'Add x')
        repo.git('rebase', '--quiet', 'below', 'main')

    def test_write_on_submitted(self):
        repo = self.repo
        change_id = self.submitted_stack()
        self.rebase_base()
        repo.change('comment', change_id[:8], 'b.txt:1', 'Gerrit says: say why')
        self.assertIn('takes no votes', repo.change('vote', change_id[:8], 'Code-Review', '1',
                                                    check=False))
        self.assertIn('is not in review', repo.change('submit', change_id[:8], check=False))
        inbox = repo.change('inbox')
        self.assertIn('Gerrit says: say why', inbox)
        # Resolved before the submit: nothing to answer
        self.assertNotIn('Fine for now', inbox)
        number = next(line for line in inbox.split('\n') if 'b.txt:1' in line).split()[2]
        answer = subprocess.run([str(ROOT / 'plustwo'), 'answer'], cwd=repo.path,
                                env=ENVIRONMENT, input=f'{change_id[:8]} {number}: Because.\n',
                                capture_output=True, text=True)
        self.assertEqual(0, answer.returncode, answer.stderr)
        self.assertNotIn('say why', repo.change('inbox'))
        show = repo.change('show', change_id[:8])
        self.assertIn('Because.', show)
        self.assertIn('(Submitted)', show)

    def test_watch_on_submitted(self):
        # A rebase of the base gives a new patch set, which says nothing,
        # a comment after it is reported.
        repo = self.repo
        change_id = self.submitted_stack()
        watch = subprocess.Popen([str(ROOT / 'plustwo'), 'watch', '.', '--since', FUTURE],
                                 cwd=repo.path, env=ENVIRONMENT, stdout=subprocess.PIPE,
                                 text=True)
        try:
            time.sleep(1.5)
            self.rebase_base()
            repo.change('show', change_id[:8])
            self.assertEqual(2, len(self.patch_sets(change_id)))
            time.sleep(1.5)
            repo.change('comment', change_id[:8], 'b.txt:1', 'Gerrit says: say why')
            time.sleep(1.5)
        finally:
            watch.terminate()
        lines = [line for line in watch.communicate()[0].split('\n') if line]
        self.assertEqual([f'review {repo.path.name} {change_id[:8]}: 1 new'], lines)

    def test_web_on_submitted(self):
        repo = self.repo
        change_id = self.submitted_stack()
        environment = dict(os.environ)
        os.environ.update(ENVIRONMENT)
        server = make_server([GitRepository(self.directory)], port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def request(path, body=None):
            request = urllib.request.Request(
                f'http://127.0.0.1:{server.plustwo.port}{path}',
                data=None if body is None else json.dumps(body).encode(),
                headers={'X-Plustwo-Token': server.plustwo.token,
                         **({'Content-Type': 'application/json'} if body else {})})
            try:
                with urllib.request.urlopen(request) as response:
                    return response.status, json.loads(response.read())
            except urllib.error.HTTPError as error:
                with error:
                    return error.code, json.loads(error.read())

        try:
            status, change = request(f'/api/change?id={change_id}')
            self.assertEqual(200, status, change)
            self.assertTrue(change['submitted'])
            self.assertEqual([], change['problems'])
            body = {'repo': 0, 'id': change_id}
            status, data = request('/api/action', {**body, 'action': 'comment',
                                                   'place': 'b.txt:1', 'text': 'Why?'})
            self.assertEqual(200, status, data)
            status, data = request('/api/action', {**body, 'action': 'send',
                                                   'message': 'From Gerrit'})
            self.assertEqual((200, 1), (status, data.get('sent')), data)
            self.assertEqual(400, request('/api/action', {**body, 'action': 'vote',
                                                          'value': 1})[0])
            self.assertEqual(400, request('/api/action', {**body, 'action': 'approve'})[0])
        finally:
            server.shutdown()
            server.server_close()
            os.environ.clear()
            os.environ.update(environment)
        show = repo.change('show', change_id[:8])
        self.assertIn('Why?', show)
        self.assertIn('From Gerrit', show)


if __name__ == '__main__':
    unittest.main()

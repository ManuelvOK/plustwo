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
from plustwo.review.changes import find_change, related_changes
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
        time.sleep(1.1)  # times are seconds, the submit is later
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

    def test_submit_records_migrated_once(self):
        # Changes submitted by older versions have no submit record. The
        # first use writes one, once per repository.
        repo = self.repo
        change_id = self.submitted_stack()
        latest = self.patch_sets(change_id)[-1]

        def without_record():
            note = json.loads(repo.git('notes', '--ref=refs/notes/review', 'show', latest))
            note.pop('submit', None)
            repo.git('notes', '--ref=refs/notes/review', 'add', '-f', '-m', json.dumps(note),
                     latest)

        def record():
            note = json.loads(repo.git('notes', '--ref=refs/notes/review', 'show', latest))
            return note.get('submit')

        without_record()
        state = repo.path / '.git' / 'plustwo' / 'state'
        repo.git('config', '--file', str(state), '--unset', 'layout.version')
        repo.change('list')
        self.assertEqual({'time': int(repo.git('log', '-1', '--format=%ct', 'main')),
                          'topic': '', 'base': 'main'}, record())
        self.assertEqual('2', repo.git('config', '--file', str(state), 'layout.version'))
        without_record()
        repo.change('list')
        self.assertIsNone(record())

    def test_found_patch_set_keeps_owner(self):
        # The lookup by another user records the base commit's committer as
        # the uploader, the owner stays who uploaded the first patch set.
        repo = self.repo
        ENVIRONMENT['PLUSTWO_USER'] = 'agent'
        try:
            change_id = self.submitted_stack()
            self.rebase_base()
            ENVIRONMENT['PLUSTWO_USER'] = 'reviewer'
            repo.change('show', change_id[:8])
        finally:
            del ENVIRONMENT['PLUSTWO_USER']
        environment = dict(os.environ)
        os.environ.update(ENVIRONMENT)
        try:
            change = find_change(GitRepository(self.directory), change_id[:8])
        finally:
            os.environ.clear()
            os.environ.update(environment)
        self.assertEqual({1: 'agent', 2: 'Author'}, change.uploaders)
        self.assertEqual('agent', change.owner())
        self.assertEqual('Author', change.uploader())

    def test_found_patch_set_is_no_upload(self):
        # A patch set the lookup adds after a rebase of the base is not the
        # author's action, so an earlier fyi line stays.
        repo = self.repo
        change_id = self.submitted_stack()
        time.sleep(1.1)
        repo.change('comment', change_id[:8], 'b.txt:1', 'Gerrit says: nice', '--resolved')
        time.sleep(1.1)
        self.rebase_base()
        repo.change('show', change_id[:8])
        self.assertEqual(2, len(self.patch_sets(change_id)))
        self.assertIn('Gerrit says: nice', repo.change('inbox'))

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
            _, dashboard = request('/api/dashboard')
            section = next(section for section in dashboard['sections']
                           if 'submitted' == section['name'])
            self.assertEqual('Recently submitted', section['title'])
            self.assertEqual([(None, change_id)] * 1,
                             [(row['number'], row['id']) for row in section['changes']
                              if row['id'] == change_id])
            status, change = request(f'/api/change?id={change_id}')
            self.assertEqual(200, status, change)
            self.assertTrue(change['submitted'])
            self.assertEqual([], change['problems'])
            # The relation chain: the change submitted along, oldest first
            self.assertEqual(['Add a', 'Add b'], [other['subject'] for other in change['stack']])
            self.assertTrue(all(other['submitted'] for other in change['stack']))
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

    def test_recently_submitted(self):
        repo = self.repo
        repo.git('switch', '--quiet', '-c', 'feature')
        repo.commit('a.txt', 'a\n', 'Add a')
        repo.commit('b.txt', 'b\n', 'Add b')
        repo.change('upload')
        repo.approve('1')
        repo.change('submit', '1')
        submitted_id, open_id = [
            repo.git('log', '-1', '--format=%(trailers:key=Change-Id,valueonly)', commit)[:8]
            for commit in ('HEAD~1', 'HEAD')]
        listing = repo.change('list').split('\n')
        section = listing.index(next(line for line in listing
                                     if line.startswith('Recently submitted')))
        self.assertEqual('Recently submitted (1)', listing[section])
        row = listing[section + 1]
        self.assertIn(submitted_id, row)
        self.assertIn('Add a', row)
        # Numbers count the changes in review only
        self.assertTrue(row.startswith('      '), row)
        self.assertIn(open_id, repo.change('show', '1'))
        # Out of the window: not listed, still found by its Change-Id
        repo.change('config', 'review.submitted-days', '0')
        time.sleep(1.1)
        listing = repo.change('list')
        self.assertIn('Recently submitted (0)', listing)
        self.assertNotIn(submitted_id, listing)
        self.assertIn('(Submitted)', repo.change('show', submitted_id))
        # A whole number only
        repo.change('config', 'review.submitted-days', 'many')
        self.assertIn(submitted_id, repo.change('list'))

    def test_former_stack(self):
        # Rebased base: the stack is found again by the topic of the submit
        # records and the order of the base, another stack's change ends it.
        repo = self.repo
        self.submitted_stack()
        self.rebase_base()
        repo.git('switch', '--quiet', '-c', 'other', 'main')
        repo.commit('c.txt', 'c\n', 'Add c')
        repo.change('upload')
        repo.approve('1')
        repo.change('submit', '1')
        environment = dict(os.environ)
        os.environ.update(ENVIRONMENT)
        try:
            repository = GitRepository(self.directory)
            for subject in ('Add a', 'Add b'):
                change_id = repo.git('log', '-1', '--format=%(trailers:key=Change-Id,valueonly)',
                                     f':/^{subject}')
                change = find_change(repository, change_id[:8])
                stack = related_changes(change)
                self.assertEqual(['Add a', 'Add b'], [other.subject for other in stack])
                self.assertTrue(all(other.is_submitted for other in stack))
                # Each of them got the rebased commit as a patch set
                self.assertEqual([repo.git('rev-parse', 'main~2'), repo.git('rev-parse', 'main~1')],
                                 [other.patch_sets[other.latest_patch_set()] for other in stack])
            change_id = repo.git('log', '-1', '--format=%(trailers:key=Change-Id,valueonly)',
                                 'main')
            self.assertEqual(['Add c'], [other.subject for other in related_changes(
                find_change(repository, change_id[:8]))])
        finally:
            os.environ.clear()
            os.environ.update(environment)


    def test_reopen_keeps_open_stack_of_its_topic(self):
        # The submitted changes' topic belongs to an open stack again: a
        # reopening upload must not replace it, a given topic wins.
        repo = self.repo
        self.submitted_stack()
        repo.git('switch', '--quiet', '-c', 'more', 'main')
        repo.commit('c.txt', 'c\n', 'Add c')
        repo.change('upload', '--topic', 'feature')
        open_stack = repo.stack('feature')
        repo.git('switch', '--quiet', '-c', 'fix', 'main~2')
        repo.git('cherry-pick', repo.git('log', '-1', '--format=%H', '--grep=^Add a$', 'main'))
        repo.write('a.txt', 'a fixed\n')
        repo.git('commit', '--quiet', '--amend', '--no-edit', '-a')
        self.assertIn('--topic', repo.change('upload', check=False))
        self.assertEqual(open_stack, repo.stack('feature'))
        repo.change('upload', '--topic', 'fix-a')
        # b above it on main comes along, onto the branch too
        self.assertEqual(repo.git('rev-parse', 'fix'),
                         repo.git('rev-parse', 'refs/plustwo/stacks/fix-a'))
        self.assertEqual(repo.git('rev-parse', 'fix~1'),
                         repo.git('rev-parse', 'refs/plustwo/stacks/fix-a~1'))
        # A change of the open stack under another topic is refused, not
        # put into the open stack.
        repo.git('switch', '--quiet', '-c', 'on-more', 'more')
        repo.commit('d.txt', 'd\n', 'Add d')
        self.assertIn('already', repo.change('upload', '--topic', 'other', check=False))
        self.assertEqual(open_stack, repo.stack('feature'))

    def change_id(self, revision):
        """The Change-Id of a commit."""
        return self.repo.git('log', '-1', '--format=%(trailers:key=Change-Id,valueonly)',
                             revision)

    def submit_onto(self, branch, topic, files):
        """Uploads a commit per file onto a base branch, approves and
        submits them. Returns their Change-Ids."""
        repo = self.repo
        repo.git('switch', '--quiet', '-c', f'{topic}-{branch}', branch)
        for name in files:
            repo.commit(name, f'{name}\n', f'Add {name}')
        repo.change('upload', '--topic', topic, '--base', branch)
        change_ids = [self.change_id(f'HEAD~{index}') for index in range(len(files) - 1, -1, -1)]
        for change_id in change_ids:
            repo.approve(change_id)
        self.assertIn('Submitted', repo.change('submit', change_ids[-1]))
        return change_ids

    def test_topic_on_second_base_keeps_submitted(self):
        # A topic used again on another base: the changes submitted onto the
        # first are still found there.
        repo = self.repo
        repo.git('branch', 'spec')
        repo.git('branch', 'feat')
        [first] = self.submit_onto('spec', 'T', ['s.txt'])
        self.submit_onto('feat', 'T', ['f.txt', 'g.txt'])
        self.assertIn('(Submitted): Add s.txt', repo.change('show', first[:9]))

    def test_reopen_goes_to_submitted_base(self):
        # A reopen takes the base and topic of the submit record, the commit
        # above comes along, onto the branch too.
        repo = self.repo
        repo.git('branch', 'feat')
        self.submit_onto('feat', 'T', ['f.txt', 'g.txt'])
        repo.git('switch', '--quiet', '-c', 'fix', 'feat~2')
        repo.git('cherry-pick', 'feat~1')
        repo.write('f.txt', 'f fixed\n')
        repo.git('commit', '--quiet', '--amend', '--no-edit', '-a')
        output = repo.change('upload')
        self.assertIn('moved up by the 1 reopened commit(s)', output)
        self.assertEqual('refs/heads/feat',
                         repo.git('symbolic-ref', 'refs/plustwo/bases/T'))
        self.assertEqual(['Add g.txt', 'Add f.txt'],
                         repo.git('log', '--format=%s', 'feat..fix').split('\n'))
        self.assertEqual(repo.git('rev-parse', 'fix'), repo.stack('T'))

    def test_pull_after_submit_in_place(self):
        # A submit in place rewrites the base, other stacks move onto it.
        # pull leaves the old base commits below the branch out, also one
        # that is no patch set, amended on the base by hand.
        repo = self.repo
        self.submit_onto('main', 'T', ['a.txt', 'b.txt'])
        repo.git('switch', '--quiet', 'main')
        repo.write('b.txt', 'b amended\n')
        repo.git('commit', '--quiet', '--amend', '--no-edit', '-a')
        repo.git('switch', '--quiet', '-c', 'other', 'main')
        repo.commit('c.txt', 'c\n', 'Add c')
        repo.change('upload')
        repo.git('switch', '--quiet', '-c', 'again', 'main~2')
        for revision in ('main~1', 'main'):
            repo.git('cherry-pick', revision)
            subject = repo.git('log', '-1', '--format=%s')
            repo.git('commit', '--quiet', '--amend', '-m',
                     f'{subject}!\n\nChange-Id: {self.change_id("HEAD")}')
        repo.change('upload')
        for revision in ('again~1', 'again'):
            repo.approve(self.change_id(revision))
        self.assertIn('Submitted', repo.change('submit', self.change_id('again')))
        repo.git('switch', '--quiet', 'other')
        self.assertIn('moved to the reviewed stack', repo.change('pull'))
        self.assertEqual(repo.stack('other'), repo.git('rev-parse', 'HEAD'))
        self.assertEqual(['Add c', 'Add b.txt!', 'Add a.txt!'],
                         repo.git('log', '--format=%s', '-3').split('\n'))

    def test_rebase_after_upload_keeps_note(self):
        # An upload in the middle of an interactive rebase, then --continue:
        # the copy of the old patch set's note doesn't replace the review.
        repo = self.repo
        repo.git('switch', '--quiet', '-c', 'notes')
        repo.commit('a.txt', 'a\n', 'Add a')
        repo.commit('b.txt', 'b\n', 'Add b')
        repo.change('upload')
        first = self.change_id('HEAD~1')
        repo.change('comment', first[:9], 'a.txt:1', 'Fix this')
        repo.git('-c', 'sequence.editor=sed -i 1s/^pick/edit/', 'rebase', '--quiet', '-i',
                 'HEAD~2')
        repo.git('commit', '--quiet', '--amend', '-m', f'Add a, better\n\nChange-Id: {first}')
        repo.change('upload', '--topic', 'notes')
        repo.git('rebase', '--continue')
        self.assertIn('Fix this', repo.change('show', first[:9]))
        note = repo.git('notes', '--ref=refs/notes/review', 'show', 'HEAD~1')
        self.assertEqual(1, note.split('\n').count('{'))


if __name__ == '__main__':
    unittest.main()

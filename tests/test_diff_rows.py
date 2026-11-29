# SPDX-License-Identifier: Zlib
"""Checks of the side by side diff rows that plustwo renders itself.

The diff itself comes from git. These tests make sure the layout loses or
misplaces nothing:

- every line of both versions shows up once, in order, with its number
- the changed rows are exactly git's edits
- the line numbers per row equal those delta shows for the same diff

They run over fixtures with edge cases and over the history of real
repositories: this one, and those in TEST_REPOS (separated by colons).
TEST_COMMITS limits how many commits per repository are checked.
"""

import os
import re
import shutil
import subprocess
import tempfile
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))
from plustwo.diff.contrast import MIN_CONTRAST, contrast, readable, readable_colours
from plustwo.diff.edits import edits_of
from plustwo.diff.intraline import intraline_edits
from plustwo.diff.moved import moved_lines
from plustwo.diff.pairing import paired_lines
from plustwo.diff.reflow import reflowed
from plustwo.diff.rows import ADDED, CONTEXT, REMOVED, side_by_side_rows
from plustwo.git.files import file_lines
from plustwo.git.repository import Repository

COMMITS_PER_REPOSITORY = int(os.environ.get('TEST_COMMITS', '200'))
ANSI = re.compile(r'\x1b\[[0-9;]*m')
DELTA_NUMBERS = re.compile(r'^│\s*(\d*)\s*│.*?│\s*(\d*)\s*│')


def run(repository, *arguments, input_bytes=None):
    """Runs git in a repository, returns its output as bytes."""
    return subprocess.run(['git', '-C', str(repository), *arguments], input=input_bytes,
                          capture_output=True, check=True).stdout


def changed_files(repository, commit):
    """Paths a commit changes, renames counted as delete and add."""
    output = run(repository, 'diff-tree', '--no-commit-id', '--name-only', '-r', '--root',
                 '--no-renames', '-z', commit).decode('utf-8', 'replace')
    return [path for path in output.split('\0') if path]


def parent_of(repository, commit):
    """The first parent, or the empty tree for a root commit."""
    result = subprocess.run(['git', '-C', str(repository), 'rev-parse', '--verify', '--quiet',
                             f'{commit}^'], capture_output=True, text=True)
    if result.stdout.strip():
        return result.stdout.strip()
    return run(repository, 'hash-object', '-t', 'tree', '--stdin', input_bytes=b'').decode().strip()


def file_pairs(repository, limit=COMMITS_PER_REPOSITORY):
    """(old version, new version, path) for the files of recent commits."""
    commits = run(repository, 'rev-list', '--no-merges', f'--max-count={limit}',
                  'HEAD').decode().split()
    for commit in commits:
        parent = parent_of(repository, commit)
        for path in changed_files(repository, commit):
            yield parent, commit, path


def test_repositories():
    """This repository and the ones TEST_REPOS names."""
    names = [str(ROOT)] + [name for name in os.environ.get('TEST_REPOS', '').split(':') if name]
    return [Path(name) for name in names if (Path(name) / '.git').exists()]


class Checks:
    """The checks of one file's rows, shared by the test cases."""

    def check_whole_file(self, old_lines, new_lines, edits, rows, label):
        """Both versions come back complete and in order, and the changed
        rows are git's edits.
        """
        old_back = [row.old for row in rows if row.old.number]
        new_back = [row.new for row in rows if row.new.number]
        self.assertEqual([half.number for half in old_back], list(range(1, len(old_lines) + 1)),
                         label)
        self.assertEqual([half.number for half in new_back], list(range(1, len(new_lines) + 1)),
                         label)
        self.assertEqual([half.text for half in old_back], old_lines, label)
        self.assertEqual([half.text for half in new_back], new_lines, label)
        self.assertFalse(any(row.n_skipped for row in rows), label)
        removed = {half.number for half in old_back if REMOVED == half.type}
        added = {half.number for half in new_back if ADDED == half.type}
        self.assertEqual(removed, {line for edit in edits for line in range(edit[0], edit[1])},
                         label)
        self.assertEqual(added, {line for edit in edits for line in range(edit[2], edit[3])},
                         label)
        for row in rows:
            for half in (row.old, row.new):
                for begin, end in half.edits:
                    self.assertTrue(0 <= begin < end <= len(half.text), label)

    def check_context(self, old_lines, new_lines, edits, context, label):
        """With context, gaps account for exactly the lines left out, and
        every changed line is still there.
        """
        rows = side_by_side_rows(old_lines, new_lines, edits, context)
        old_seen = new_seen = 0
        for row in rows:
            if row.n_skipped:
                self.assertEqual(row.old.number, old_seen + 1, label)
                self.assertEqual(row.new.number, new_seen + 1, label)
                old_seen += row.n_skipped
                new_seen += row.n_skipped
                continue
            if row.old.number:
                self.assertEqual(row.old.number, old_seen + 1, label)
                old_seen += 1
            if row.new.number:
                self.assertEqual(row.new.number, new_seen + 1, label)
                new_seen += 1
        self.assertEqual((old_seen, new_seen), (len(old_lines), len(new_lines)), label)
        whole = side_by_side_rows(old_lines, new_lines, edits)
        changed = [row for row in whole if CONTEXT_KINDS != (row.old.type, row.new.type)]
        shown = [row for row in rows if CONTEXT_KINDS != (row.old.type, row.new.type)
                 and not row.n_skipped]
        self.assertEqual([(row.old.number, row.new.number) for row in changed],
                         [(row.old.number, row.new.number) for row in shown], label)

    def check_version_pair(self, repository, old, new, path):
        """All checks of one file between two versions."""
        old_lines = file_lines(Repository(repository), old, path)
        new_lines = file_lines(Repository(repository), new, path)
        if old_lines is None or new_lines is None:
            return False
        label = f'{repository.name} {new[:8]} {path}'
        edits = edits_of(Repository(repository), old, new, path)
        rows = side_by_side_rows(old_lines, new_lines, edits)
        self.check_whole_file(old_lines, new_lines, edits, rows, label)
        for context in (0, 3, 10):
            self.check_context(old_lines, new_lines, edits, context, label)
        return True


CONTEXT_KINDS = (CONTEXT, CONTEXT)


class FixtureTest(Checks, unittest.TestCase):
    """Edge cases, each a commit in a scratch repository."""

    CASES = {
        'no-final-newline.txt': (b'a\nb\nc', b'a\nB\nc'),
        'gains-final-newline.txt': (b'a\nb', b'a\nb\n'),
        'empty-to-text.txt': (b'', b'one\ntwo\n'),
        'text-to-empty.txt': (b'one\ntwo\n', b''),
        'added.txt': (None, b'new\nfile\n'),
        'deleted.txt': (b'old\nfile\n', None),
        'crlf.txt': (b'a\r\nb\r\nc\r\n', b'a\r\nX\r\nc\r\n'),
        'tabs.txt': (b'\tif x:\n\t\treturn 1\n', b'\tif x:\n\t\treturn 2\n'),
        'unicode.txt': ('äöü 漢字\nemoji 🎉\n'.encode(), 'äöü 漢字!\nemoji 🎉\n'.encode()),
        'not-utf8.txt': (b'caf\xe9\n', b'caf\xe9!\n'),
        'long-line.txt': (b'x' * 5000 + b'\n', b'x' * 4000 + b'y' * 1000 + b'\n'),
        'many-hunks.txt': (b''.join(b'%d\n' % n for n in range(200)),
                           b''.join(b'%d\n' % (n if n % 37 else -n) for n in range(200))),
        'insert-only.txt': (b'a\nb\n', b'a\nnew 1\nnew 2\nb\n'),
        'unequal-pairs.txt': (b'1\n2\n3\n4\n', b'1\nx\n4\n5\n6\n'),
        'binary.bin': (b'\0\1\2', b'\0\1\3'),
    }

    @classmethod
    def setUpClass(cls):
        cls.directory = Path(tempfile.mkdtemp(prefix='git-change-test-'))
        run(cls.directory, 'init', '--quiet')
        for commit, side in enumerate((0, 1)):
            for name, versions in cls.CASES.items():
                path = cls.directory / name
                if versions[side] is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_bytes(versions[side])
            run(cls.directory, 'add', '-A')
            run(cls.directory, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '--quiet',
                '--allow-empty', '-m', f'version {commit}')

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.directory)

    def test_cases(self):
        for name in self.CASES:
            with self.subTest(name):
                checked = self.check_version_pair(self.directory, 'HEAD^', 'HEAD', name)
                self.assertEqual(checked, not name.endswith('.bin'))

    def test_pairs_lines_in_order(self):
        rows = side_by_side_rows(['1', '2', '3', '4'], ['1', 'x', '4', '5', '6'],
                                      [(2, 4, 2, 3), (5, 5, 4, 6)])
        self.assertEqual([(row.old.number, row.new.number) for row in rows],
                         [(1, 1), (2, None), (3, None), (None, 2), (4, 3), (None, 4),
                          (None, 5)])

    def test_pairs_by_similarity(self):
        # A rewritten block: the similar lines pair, the others stand alone
        pairs = paired_lines(['first = 1', 'second = 2', 'third = 3'],
                                  ['completely new', 'second = 22', 'third = 33'])
        self.assertEqual(pairs, [(0, None), (None, 0), (1, 1), (2, 2)])
        self.assertEqual(paired_lines(['a = 1'], ['b = 2', 'a = 10']),
                         [(None, 0), (0, 1)])
        self.assertEqual(paired_lines(['x'], []), [(0, None)])

    def test_moved_lines(self):
        block = ['def helper(value):', '    return value * 2']
        old_lines = ['import os'] + block + ['', 'def main():', '    pass']
        new_lines = ['import os', '', 'def main():', '    pass'] + block
        edits = [(2, 4, 2, 2), (7, 7, 5, 7)]
        self.assertEqual(moved_lines(old_lines, new_lines, edits), ({2, 3}, {5, 6}))
        rows = side_by_side_rows(old_lines, new_lines, edits)
        self.assertEqual([half.number for row in rows for half in (row.old, row.new)
                          if half.is_moved], [2, 3, 5, 6])
        # Too few letters and digits to count as moved, like in git
        self.assertEqual(moved_lines(['}', 'a', '}'], ['a', '}', '}'],
                                          [(1, 2, 1, 1), (4, 4, 3, 4)]), (set(), set()))

    def test_reflowed(self):
        # Rewrapped prose: only the changed word is an edit, the lines pair
        reflow = reflowed(['The quick brown fox jumps over', 'the lazy dog and runs away.'],
                          ['The quick brown fox leaps over the', 'lazy dog and runs away.'])
        self.assertEqual((reflow.pairs, reflow.old_edits, reflow.new_edits),
                         ([(0, 0), (1, 1)], [[(20, 25)], []], [[(20, 25)], []]))
        # Comment markers on every line and rebroken argument lists
        reflow = reflowed(['    # A long comment that was', '    # wrapped at a narrow width.'],
                          ['    # A long comment that was wrapped', '    # at a narrow width.'])
        self.assertEqual((reflow.old_edits, reflow.new_edits), ([[], []], [[], []]))
        # The words that went to another line, the comment markers stay
        self.assertEqual((reflow.old_moved, reflow.new_moved), ([[], [(6, 13)]], [[(30, 37)], []]))
        reflow = reflowed(['result = compute(alpha, beta,', '                 gamma)'],
                          ['result = compute(', '    alpha, beta, gamma)'])
        self.assertEqual((reflow.old_edits, reflow.new_edits), ([[], []], [[], []]))
        # Words put in front: line starts stay side by side, though most
        # of the first line's words went to the second
        reflow = reflowed(['- What is due on a night d, computed from the plan and the key log:',
                           '    - hand-out: the person has an assignment on night d, and',
                           '      their key for the room is not out'],
                          ['- Keys are handed out on a day. What is due on a day',
                           '  d is computed from the plan and the key log:',
                           '    - hand-out: the person has an assignment on the night',
                           '      starting on d, and their key for the room is not out'])
        self.assertEqual(reflow.pairs, [(0, 0), (None, 1), (1, 2), (2, 3)])
        # A line start that went to the end of the line above
        reflow = reflowed(['a b', 'c d e f g'], ['a b c', 'd e f g'])
        self.assertEqual(reflow.pairs, [(0, 0), (1, 1)])
        self.assertEqual((reflow.old_moved, reflow.new_moved), ([[], [(0, 1)]], [[(4, 5)], []]))
        # A line without a partner: all its words moved
        reflow = reflowed(['one two three four', 'five'], ['one two', 'three four', 'five'])
        self.assertEqual((reflow.pairs, reflow.old_moved, reflow.new_moved),
                         ([(0, 0), (None, 1), (1, 2)], [[(8, 18)], []], [[], [(0, 10)], []]))
        # Edits line by line, rewrites and single lines are no reflow
        self.assertIsNone(reflowed(['x = 1', 'y = 2'], ['x = 10', 'y = 20']))
        self.assertIsNone(reflowed(['completely', 'other text'], ['nothing alike', 'at all']))
        self.assertIsNone(reflowed(['one line'], ['one  line']))

    def test_reflowed_rows(self):
        # A reflowed paragraph next to a rewritten one is found on its own
        old_lines = ['Some words that are', 'wrapped here and there.', '',
                     'first = 1', 'second = 2']
        new_lines = ['Some words that are wrapped', 'here and there.', '',
                     'totally different', 'stuff']
        edits = [(1, 6, 1, 6)]
        rows = side_by_side_rows(old_lines, new_lines, edits)
        self.check_whole_file(old_lines, new_lines, edits, rows, 'reflowed rows')
        reflowed_numbers = [(half.type, half.number) for row in rows
                            for half in (row.old, row.new) if half.is_reflowed]
        self.assertEqual(reflowed_numbers, [(REMOVED, 1), (ADDED, 1), (REMOVED, 2), (ADDED, 2)])
        # Their edits are the word that went to the other line
        self.assertEqual([(row.old.edits, row.new.edits) for row in rows[:2]],
                         [([], [(20, 27)]), ([(0, 7)], [])])
        # In a reflowed block, lines with changed words are ordinary ones
        rows = side_by_side_rows(['The quick brown fox jumps over', 'the lazy dog and runs away.'],
                                 ['The quick brown fox leaps over the', 'lazy dog and runs away.'],
                                 [(1, 3, 1, 3)])
        self.assertEqual([(half.number, half.is_reflowed, half.edits) for row in rows
                          for half in (row.old, row.new)],
                         [(1, False, [(20, 25)]), (1, False, [(20, 25)]),
                          (2, True, [(0, 3)]), (2, True, [])])

    def test_intraline_slid(self):
        # An inserted or deleted run that could sit at several places is
        # put between words, not into the name before it
        old, new = "{HOSTELS_PATH, PEOPLE_PATH}", "{HOSTELS_PATH, KEYS_PATH, PEOPLE_PATH}"
        self.assertEqual(intraline_edits(old, new), ([], [(15, 26)]))
        self.assertEqual(intraline_edits(new, old), ([(15, 26)], []))
        self.assertEqual(intraline_edits('x = foo(bar)', 'x = foo(bar, baz)'), ([], [(11, 16)]))

    def test_intraline_whitespace(self):
        # What the whitespace mode ignores isn't marked
        self.assertEqual(intraline_edits('a = b  ', 'a = c'), ([(4, 7)], [(4, 5)]))
        self.assertEqual(intraline_edits('a = b  ', 'a = c', 'trailing'), ([(4, 5)], [(4, 5)]))
        self.assertEqual(intraline_edits('if  (x) y', 'if (x) z', 'changed'),
                         ([(8, 9)], [(7, 8)]))
        self.assertEqual(intraline_edits('f(a,b) + 1', 'f(a, b) + 2', 'all'),
                         ([(9, 10)], [(10, 11)]))

    def test_whole_lines(self):
        # Lines without a partner, or too different from it, are new text all over.
        rows = side_by_side_rows(['x = 1', 'zzzz'], ['x = 2', 'completely other', 'new'],
                                      [(1, 3, 1, 4)])
        whole = [(half.number, half.is_whole) for row in rows for half in (row.old, row.new)
                 if half.number]
        self.assertEqual(whole, [(1, False), (1, False), (2, True), (2, True), (3, True)])

    def test_thread_lines_stay_visible(self):
        # A thread far from the edit keeps its line and context, the gap splits.
        old_lines = [f'line {number}' for number in range(1, 51)]
        new_lines = ['line one'] + old_lines[1:]
        rows = side_by_side_rows(old_lines, new_lines, [(1, 2, 1, 2)], 3,
                                      shown=((), {30}))
        layout = [(row.n_skipped, row.new.number) if row.n_skipped else row.new.number
                  for row in rows]
        self.assertEqual(layout, [1, 2, 3, 4, (22, 5), 27, 28, 29, 30, 31, 32, 33, (17, 34)])
        self.check_context(old_lines, new_lines, [(1, 2, 1, 2)], 3, 'shown lines')

    def test_intraline(self):
        self.assertEqual(intraline_edits('return 1', 'return 2'), ([(7, 8)], [(7, 8)]))
        self.assertEqual(intraline_edits('abc', 'xyz'), ([], []))
        # Whole words, not scattered letters
        self.assertEqual(intraline_edits('total = count + 1', 'total = counter + 1'),
                         ([], [(8, 15)]))
        self.assertEqual(intraline_edits('value = compute(alpha)', 'value = compete(alpha)'),
                         ([(8, 15)], [(8, 15)]))
        # Edits a few characters apart become one, like in Gerrit
        self.assertEqual(intraline_edits('f(a, b, c)', 'f(x, b, y)'),
                         ([(2, 9)], [(2, 9)]))


class ContrastTest(unittest.TestCase):
    """Syntax colours on the diff's shades, see core.readable()."""

    def test_comment_on_added_lines(self):
        # Monokai Extended's comments on the added shade: 2.2 to 1 before
        comment, added = (0x7c, 0x78, 0x65), (0x1f, 0x4d, 0x2a)
        self.assertLess(contrast(comment, added), 3)
        lifted = readable(comment, added)
        self.assertGreaterEqual(contrast(lifted, added), MIN_CONTRAST)
        self.assertTrue(all(new >= old for new, old in zip(lifted, comment)))
        # Readable colours stay, on light shades they get darker
        self.assertEqual(readable((255, 255, 255), added), (255, 255, 255))
        dark = readable((0xaa, 0xaa, 0xaa), (0xe6, 0xff, 0xec))
        self.assertGreaterEqual(contrast(dark, (0xe6, 0xff, 0xec)), MIN_CONTRAST)
        self.assertLess(dark[0], 0xaa)

    def test_web_map(self):
        lifted = readable_colours({'#7c7865', '#ffffff'}, {'added': '#1f4d2a'})
        self.assertEqual(list(lifted['added']), ['#7c7865'])


class HistoryTest(Checks, unittest.TestCase):
    """The checks over the history of real repositories."""

    def test_history(self):
        count = 0
        for repository in test_repositories():
            for old, new, path in file_pairs(repository):
                with self.subTest(f'{repository.name} {new[:8]} {path}'):
                    count += self.check_version_pair(repository, old, new, path)
        self.assertGreater(count, 0)


@unittest.skipUnless(shutil.which('delta'), 'delta is not installed')
class DeltaTest(unittest.TestCase):
    """Our rows carry the same line numbers as delta's rows of the same
    diff, delta being the established tool to compare with.
    """

    def delta_numbers(self, repository, old, new, path):
        """(old, new) line numbers of delta's rows, wrapped rows left out."""
        diff = run(repository, 'diff', '--no-color', '--no-ext-diff', '--no-textconv',
                   '--no-renames', '--histogram', '--unified=1000000', old, new, '--', path)
        rendered = subprocess.run(['delta', '--no-gitconfig', '--side-by-side', '--line-numbers',
                                   '--width=400', '--wrap-max-lines=0', '--paging=never'],
                                  input=diff, capture_output=True, check=True).stdout
        numbers = []
        for line in rendered.decode('utf-8', 'replace').split('\n'):
            match = DELTA_NUMBERS.match(ANSI.sub('', line))
            if match and any(match.groups()):
                numbers.append(tuple(int(value) if value else None for value in match.groups()))
        return numbers

    def test_same_numbers_as_delta(self):
        # delta and we pair removed and added lines by similarity, maybe
        # not the same ones. So the rows themselves may differ, but each
        # side must show the same lines in the same order.
        count = 0
        for repository in test_repositories():
            for old, new, path in file_pairs(repository, limit=min(COMMITS_PER_REPOSITORY, 60)):
                old_lines = file_lines(Repository(repository), old, path)
                new_lines = file_lines(Repository(repository), new, path)
                if old_lines is None or new_lines is None:
                    continue
                # delta shows a submodule as a header without line numbers
                if any(lines[:1] and lines[0].startswith('Subproject commit ')
                       for lines in (old_lines, new_lines)):
                    continue
                rows = side_by_side_rows(old_lines, new_lines,
                                              edits_of(Repository(repository), old, new, path))
                theirs = self.delta_numbers(repository, old, new, path)
                with self.subTest(f'{repository.name} {new[:8]} {path}'):
                    for side in (0, 1):
                        ours = [(row.old, row.new)[side].number for row in rows]
                        self.assertEqual([number for number in ours if number],
                                         [numbers[side] for numbers in theirs if numbers[side]])
                    count += 1
        self.assertGreater(count, 0)

if __name__ == '__main__':
    unittest.main()

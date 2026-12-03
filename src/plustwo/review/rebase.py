# SPDX-License-Identifier: Zlib
"""Rebasing a stack onto its base branch."""

import os
import subprocess

from plustwo.git.commits import change_id_of, commit_author_and_message
from plustwo.git.errors import ChangeError
from plustwo.git.lock import review_lock
from plustwo.git.notes import read_note, write_note
from plustwo.git.refs import is_ancestor
from plustwo.git.repository import Repository
from plustwo.model.change import Change
from plustwo.review.changes import change_from, changes_in_stack, note_of
from plustwo.review.patch_sets import add_patch_set
from plustwo.review.stacks import replacement, stack_base, stack_commits, stack_ref
from plustwo.source import OUTDATED_TEXT, is_outdated


def replay(repository: Repository, commits: list[str], parent: str
           ) -> tuple[list[tuple[str, str]], str | None]:
    """Replays commits onto a new parent without a worktree: each one is
    merged onto the one before with git merge-tree and written with its
    author and message.

    Args:
        repository: the repository.
        commits: the commits, oldest first.
        parent: the new parent of the first.

    Returns:
        ((old, new) per commit, None), or ([], the commit that conflicts).

    Raises:
        ChangeError: git can't write a commit, as without a committer.
    """
    replayed = []
    for commit in commits:
        merge = subprocess.run([*repository.git_command(),
                                'merge-tree', '--write-tree', f'--merge-base={commit}^',
                                parent, commit], capture_output=True, text=True)
        if 0 != merge.returncode:
            return [], commit
        (name, email, date), message = commit_author_and_message(repository, commit)
        environment = dict(os.environ, GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email,
                           GIT_AUTHOR_DATE=date)
        written = subprocess.run(
            [*repository.git_command(), 'commit-tree',
             merge.stdout.split('\n')[0], '-p', parent, '-F', '-'],
            input=message, capture_output=True, text=True, env=environment)
        if 0 != written.returncode:
            raise ChangeError(written.stderr.strip() or 'git commit-tree failed')
        parent = written.stdout.strip()
        replayed.append((commit, parent))
    return replayed, None


def request_rebase(repository: Repository, top: str) -> None:
    """Asks the author to rebase a stack, on its top change.

    Args:
        repository: the repository.
        top: the stack's top commit.
    """
    note = read_note(repository, top)
    note['rebase_requested'] = True
    write_note(repository, top, note)


def new_patch_sets(repository: Repository, topic: str, rebased: list[tuple[str, str]]
                   ) -> list[tuple[Change, int, str | None]]:
    """Gives the rebased commits of a stack new patch sets with their review
    and moves the stack to the last one.

    Args:
        repository: the repository.
        topic: the stack's topic.
        rebased: (old, new) per commit of the stack, oldest first.

    Returns:
        (change, patch set number, patch set type) per new patch set, see
        add_patch_set().
    """
    uploaded = []
    for old, new in rebased:
        change = change_from(repository, new, topic, read_note(repository, old))
        change.rebase_is_requested = False
        number, patch_set_type_name = add_patch_set(change)
        change.rebased_patch_set = number
        write_note(repository, new, note_of(change))
        uploaded.append((change, number, patch_set_type_name))
    top = repository.git('rev-parse', stack_ref(topic))
    repository.git('update-ref', stack_ref(topic), rebased[-1][1], top)
    return uploaded


def rebase_stack(repository: Repository, topic: str
                 ) -> list[tuple[Change, int, str | None]] | None:
    """Rebases a stack onto its base branch for the reviewer, like Gerrit's
    Rebase button. It needs no worktree, see replay(). Every change gets a
    new patch set with its review, and the stack moves. The local branches
    stay, the author's plustwo pull brings the new commits. On a conflict
    nothing changes. The top change gets a rebase request instead, for the
    author to rebase locally and upload.

    Args:
        repository: the repository.
        topic: the stack's topic.

    Returns:
        (change, patch set number, patch set type) per new patch set, see
        add_patch_set(). None after a conflict.

    Raises:
        ChangeError: there is no such stack, it is on its base already, it
            replaces submitted changes (see replacement()), or it is on an
            old commit of a change in review, which a submit cut off the
            base, or plustwo was updated since the process started (see
            is_outdated()), its rules may have changed.
    """
    if is_outdated():
        raise ChangeError(OUTDATED_TEXT)
    with review_lock(repository):
        base = stack_base(repository, topic)
        top = repository.git('rev-parse', '--verify', '--quiet', stack_ref(topic), check=False)
        if not top:
            raise ChangeError(f'no stack called {topic}')
        if is_ancestor(repository, base, top):
            raise ChangeError(f'{topic} is on {base} already')
        replaced = replacement(repository, topic)
        if replaced is not None:
            raise ChangeError(f'{topic} {replaced.label()}, a submit writes it in place')
        commits = stack_commits(repository, topic)
        if not commits:
            raise ChangeError(f'{topic} has no commits of its own')
        fork_id = change_id_of(repository, repository.git('rev-parse', f'{commits[0]}^'))
        if fork_id and any(fork_id == change.change_id for change in changes_in_stack(repository)):
            # A rebase onto the base would drop the change below
            raise ChangeError(f'{topic} is on an old version of {fork_id[:8]}, which is in '
                              'review: the author has to rebase it')
        rebased, conflict = replay(repository, commits,
                                   repository.git('rev-parse', base))
        if conflict is not None:
            request_rebase(repository, top)
            return None
        return new_patch_sets(repository, topic, rebased)

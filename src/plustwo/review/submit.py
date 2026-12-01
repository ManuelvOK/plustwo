# SPDX-License-Identifier: Zlib
"""Submitting changes."""

import os
import subprocess
import time
from dataclasses import dataclass, field

from plustwo.git.commits import change_id_of
from plustwo.git.errors import ChangeError
from plustwo.git.lock import review_lock
from plustwo.git.notes import read_note, write_note
from plustwo.git.refs import current_branch, is_ancestor
from plustwo.git.repository import Repository
from plustwo.model.change import Change
from plustwo.model.vote import CODE_REVIEW
from plustwo.review.changes import changes_in_stack
from plustwo.review.rebase import new_patch_sets, replay, request_rebase
from plustwo.review.stacks import (
    Replacement, replacement, stack_base, stack_commits, stack_ref, topics, worktrees_with)


def changes_submitted_with(change: Change) -> list[Change]:
    """Finds the changes a submit of a change submits.

    Args:
        change: the change.

    Returns:
        The change and all changes below it in its stack, oldest first.

    Raises:
        ChangeError: the change is in no open stack, as a submitted one.
    """
    stack = [other for other in changes_in_stack(change.repository)
             if other.topic == change.topic]
    ids = [other.change_id for other in stack]
    if change.change_id not in ids:
        raise ChangeError(f'{change.short_id()} is not in review'
                          + (', it is submitted' if change.is_submitted else ''))
    return stack[:ids.index(change.change_id) + 1]


def submittable_in(stack: list[Change]) -> set[str]:
    """Finds the changes of a stack that submit() would submit now without
    forcing: they and the changes below them have their votes and nothing
    unresolved, and the base branch didn't move, or the stack replaces
    submitted changes and has every commit it needs, see replacement().

    Args:
        stack: the stack's changes, oldest first.

    Returns:
        The Change-Ids of those changes.
    """
    if not stack:
        return set()
    base = stack[0].base
    result = set()
    for change in stack:
        if change.submit_problems() or change.unfinished_comments():
            break
        if is_ancestor(change.repository, base, change.commit):
            result.add(change.change_id)
            continue
        # A stack that brings back submitted changes, see replacement()
        rewrite = replacement(change.repository, change.topic, change.commit)
        if rewrite is not None and not _rewrite_problems(change.repository, rewrite):
            result.add(change.change_id)
    return result


# The marks of a stack's changes, see stack_marks()
_SUBMITTABLE_MARK = '✓'
_APPROVED_MARK = '+2'
_SUBMITTED_MARK = 'S'


def _is_review_finished(change: Change) -> bool:
    """Tells whether the reviewer is done with a change.

    Args:
        change: the change.

    Returns:
        True with the highest Code-Review on its latest patch set, no -2,
        and no thread unresolved.
    """
    return change.is_approved(CODE_REVIEW) and not change.unfinished_comments()


def stack_marks(stack: list[Change]) -> dict[str, str]:
    """Marks the changes of a stack for display.

    Args:
        stack: the stack's changes, oldest first.

    Returns:
        Each marked change's Change-Id, mapped to _SUBMITTABLE_MARK for
        those submit would take now, or _APPROVED_MARK for those whose
        review is finished but which can't be submitted yet, as when a
        change below isn't ready, Verified is missing or the stack needs a
        rebase. Changes without a mark are left out. Submitted changes,
        as of a former stack (see former_stack()) or below an open one,
        get _SUBMITTED_MARK.
    """
    submitted = {change.change_id: _SUBMITTED_MARK for change in stack if change.is_submitted}
    stack = [change for change in stack if not change.is_submitted]
    submittable = submittable_in(stack)
    return {**submitted, **{change.change_id: _SUBMITTABLE_MARK
                            if change.change_id in submittable else _APPROVED_MARK
                            for change in stack
                            if change.change_id in submittable or _is_review_finished(change)}}


@dataclass
class Submitted:
    """What a submit did.

    Attributes:
        changes: the submitted changes, oldest first.
        replacement: what the stack replaced on the base branch, None for a
            fast-forward, see replacement().
        moved: the topics of other stacks moved onto the rewritten base.
        conflicted: the topics of other stacks that conflicted on that
            move, whose authors are asked to rebase.
    """
    changes: list[Change]
    replacement: Replacement | None = None
    moved: list[str] = field(default_factory=list)
    conflicted: list[str] = field(default_factory=list)


def rewrite_of(change: Change) -> Replacement | None:
    """Finds what submitting a change would replace on its base branch: the
    base commits of the changes submitted with it, see replacement().

    Args:
        change: the change, in an open stack.

    Returns:
        The replacement, None for a fast-forward or a stack that needs a
        rebase.
    """
    if change.is_submitted or is_ancestor(change.repository, change.base, change.commit):
        return None
    return replacement(change.repository, change.topic, change.commit)


def published_upstream(repository: Repository, rewrite: Replacement) -> str | None:
    """Finds whether a rewrite of the base branch rewrites published history:
    commits it replaces are on the base branch's upstream.

    Args:
        repository: the repository.
        rewrite: the replacement, see rewrite_of().

    Returns:
        The upstream's name, like origin/main, None if it has none of them.
    """
    upstream = repository.git('rev-parse', '--abbrev-ref', '--symbolic-full-name',
                              f'{rewrite.base}@{{upstream}}', check=False)
    if upstream and rewrite.replaced and is_ancestor(repository, rewrite.replaced[0], upstream):
        return upstream
    return None


def _rewrite_problems(repository: Repository, rewrite: Replacement) -> list[str]:
    """Finds what keeps a rewrite of the base branch from being written.

    Args:
        repository: the repository.
        rewrite: the replacement.

    Returns:
        A message per problem.
    """
    def name(commit: str) -> str:
        """Names a commit for a message.

        Args:
            commit: the commit.

        Returns:
            Like "1a2b3c4d Add a".
        """
        return repository.git('log', '-1', '--format=%h %s', '--abbrev=8', commit)

    return ([f'{name(commit)} has to be in the stack' for commit in rewrite.missing]
            + [f'{name(commit)} is a merge, which a submit in place cannot replay'
               for commit in rewrite.merges])


def submit(repository: Repository, change_id: str, do_force: bool = False) -> Submitted:
    """Moves the base branch forward to a change, which submits it and every
    change below it in its stack, like Gerrit does with a chain. A stack
    with nothing left is removed. Local branches stay as they are, the
    author's plustwo pull catches up.

    A stack that brings back submitted changes (see replacement()) is
    submitted in place: its changes take the place of their old commits on
    the base branch, and the base commits after them are replayed on top,
    without a worktree. Other stacks that forked from the rewritten part
    move onto the new commits, with new patch sets. A conflict in the
    replay changes nothing and asks the author to take the conflicting
    commit into the stack. The old version of a change higher up in the
    stack only asks to submit up to it.

    Args:
        repository: the repository.
        change_id: the full Change-Id.
        do_force: whether to submit while threads are unresolved. The
            interface forces after listing those threads and asking.

    Returns:
        What the submit did.

    Raises:
        ChangeError: a change lacks the votes it needs (Code-Review+2,
            Verified+1 if required), the base branch moved on and the stack
            needs a rebase first, the base branch is checked out in another
            worktree or has local changes a rewrite would lose, a rewrite
            misses a commit or conflicts, or, without forcing, threads are
            unresolved, so no point gets lost.
    """
    with review_lock(repository):
        change = next((change for change in changes_in_stack(repository)
                       if change_id == change.change_id), None)
        if change is None:
            raise ChangeError(f'the change {change_id[:8]} is not in review')
        submitted = changes_submitted_with(change)
        problems = [problem for other in submitted for problem in other.submit_problems()]
        if problems:
            raise ChangeError('; '.join(problems))
        unfinished = [f'{other.short_id()} #{comment.number}' for other in submitted
                      for comment in other.unfinished_comments()]
        if unfinished and not do_force:
            raise ChangeError(f'unresolved threads: {", ".join(unfinished)}')

        base = change.base
        rewrite = None
        if not is_ancestor(repository, base, change.commit):
            rewrite = replacement(repository, change.topic, change.commit)
            if rewrite is None:
                raise ChangeError(f'{base} moved on, rebase the stack {change.topic} onto it '
                                  'first')
            problems = _rewrite_problems(repository, rewrite)
            if problems:
                raise ChangeError('; '.join(problems))

        # The base branch is moved like a fast-forward merge. If it is checked
        # out here, merge keeps the working copy right, update-ref would not.
        # Checked out in another worktree, only that one can move it.
        here = str(repository.path)
        elsewhere = [path for path in worktrees_with(repository, base) if path != here]
        if elsewhere:
            raise ChangeError(f'{base} is checked out in {elsewhere[0]}, switch away from it '
                              'there first')
        result = Submitted(submitted, rewrite)
        if rewrite is None:
            if base == current_branch(repository):
                repository.git('merge', '--ff-only', '--quiet', change.commit)
            else:
                repository.git('update-ref', f'refs/heads/{base}', change.commit)
        else:
            moves = _rewrite_base(repository, change, rewrite)
            for topic, rebased in moves.items():
                if rebased:
                    new_patch_sets(repository, topic, rebased)
                    result.moved.append(topic)
                else:
                    request_rebase(repository, repository.git('rev-parse', stack_ref(topic)))
                    result.conflicted.append(topic)

        # When and from which stack, for a watch started later, see
        # submitted_since()
        moment = int(time.time())
        for other in submitted:
            note = read_note(repository, other.commit)
            note['submit'] = {'time': moment, 'topic': other.topic, 'base': base}
            write_note(repository, other.commit, note)
        top = repository.git('rev-parse', stack_ref(change.topic))
        if top == change.commit:
            # The stack's base ref stays, so show still finds the
            # submitted changes on that branch.
            repository.git('update-ref', '-d', stack_ref(change.topic), top)
        return result


def _rewrite_base(repository: Repository, change: Change, rewrite: Replacement
                  ) -> dict[str, list[tuple[str, str]]]:
    """Writes a submit in place: replays the base commits after the replaced
    ones onto the change and moves the base branch there, see submit().
    Other stacks of the base that forked from a rewritten commit are
    replayed onto its new counterpart, but not moved yet.

    Args:
        repository: the repository.
        change: the top change submitted.
        rewrite: what it replaces.

    Returns:
        The other stacks' topics, mapped to (old, new) per commit, empty
        for a stack that conflicted.

    Raises:
        ChangeError: a base commit conflicts (the stack's top change gets a
            rebase request naming it), or the base is checked out here and
            its local changes would be lost.
    """
    base = rewrite.base
    replayed, conflict = replay(repository, rewrite.replayed, change.commit)
    if conflict is not None:
        name = repository.git('log', '-1', '--format=%h %s', '--abbrev=8', conflict)
        conflict_id = change_id_of(repository, conflict)
        if conflict_id and any(conflict_id == change_id_of(repository, commit)
                               for commit in stack_commits(repository, change.topic)):
            # The old version of a change higher up in this stack: it is
            # in the stack already, only its new version fits on top
            raise ChangeError(f'{name} on {base}, the old version of {conflict_id[:8]} in '
                              f'this stack, conflicts with {change.short_id()}. Submit them '
                              f'together, up to {conflict_id[:8]}.')
        request_rebase(repository, repository.git('rev-parse', stack_ref(change.topic)), name)
        raise ChangeError(f'{name} on {base} conflicts with the stack {change.topic}, the '
                          'author is asked to take it into the stack')
    old_tip = repository.git('rev-parse', f'refs/heads/{base}')
    new_tip = replayed[-1][1] if replayed else change.commit
    # Each rewritten base commit, mapped to its new counterpart
    counterparts = dict(replayed)
    for commit in rewrite.replaced:
        change_id = change_id_of(repository, commit) or ''
        counterparts[commit] = rewrite.stack_commits.get(change_id, commit)
    moves = {}
    for topic in topics(repository):
        if topic == change.topic or stack_base(repository, topic) != base:
            continue
        commits = stack_commits(repository, topic)
        fork = repository.git('rev-parse', f'{commits[0]}^', check=False) if commits else ''
        if fork in counterparts:
            moves[topic] = replay(repository, commits, counterparts[fork])[0]

    message = (f'plustwo: submit {change.topic} in place, replaces {len(rewrite.replaced)}, '
               f'replays {len(rewrite.replayed)}')
    if base == current_branch(repository):
        # Like a merge, keeps the working copy right, and refuses to lose
        # local changes
        reset = subprocess.run([*repository.git_command(), 'reset', '--quiet', '--keep', new_tip],
                               capture_output=True, text=True,
                               env=dict(os.environ, GIT_REFLOG_ACTION=message))
        if 0 != reset.returncode:
            raise ChangeError(f'{base} is checked out here with local changes a rewrite would '
                              f'lose: {reset.stderr.strip()}')
    else:
        repository.git('update-ref', '-m', message, f'refs/heads/{base}', new_tip, old_tip)
    return moves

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
from plustwo.source import OUTDATED_TEXT, is_outdated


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
    # A stack that reopens submitted changes, see replacement()
    rewrite = replacement(stack[0].repository, stack[0].topic)
    is_rewrite_fine = rewrite is not None and not _rewrite_problems(stack[0].repository, rewrite)
    result = set()
    for change in stack:
        if change.submit_problems() or change.unfinished_comments():
            break
        if is_rewrite_fine or is_ancestor(change.repository, base, change.commit):
            result.add(change.change_id)
    return result


# The marks of a stack's changes, see stack_marks()
_SUBMITTABLE_MARK = '✓'
_APPROVED_MARK = '+2'
_SUBMITTED_MARK = 'S'
# An older patch set of the change is on the base branch, see stack_marks().
# The interface draws it as a grey S.
ON_BASE_MARK = 's'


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
        get _SUBMITTED_MARK. A change in review whose older patch set is on
        the base branch, as one an upload reopened, gets ON_BASE_MARK
        unless it has one of the others.
    """
    submitted = {change.change_id: _SUBMITTED_MARK for change in stack if change.is_submitted}
    stack = [change for change in stack if not change.is_submitted]
    submittable = submittable_in(stack)
    rewrite = replacement(stack[0].repository, stack[0].topic) if stack else None
    on_base = {change_id_of(stack[0].repository, commit) for commit in rewrite.replaced} \
        if rewrite is not None else set()
    return {**submitted,
            **{change.change_id: ON_BASE_MARK for change in stack if change.change_id in on_base},
            **{change.change_id: _SUBMITTABLE_MARK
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
        left: the changes whose commits left the base branch, they stay in
            review, see leaving_base().
        moved: the topics of other stacks moved onto the rewritten base.
        to_rebase: the topics of other stacks whose authors are asked to
            rebase: their move conflicted, or the commit below them left
            the base branch.
    """
    changes: list[Change]
    replacement: Replacement | None = None
    left: list[Change] = field(default_factory=list)
    moved: list[str] = field(default_factory=list)
    to_rebase: list[str] = field(default_factory=list)


def rewrite_of(change: Change) -> Replacement | None:
    """Finds what submitting a change would replace on its base branch, see
    replacement().

    Args:
        change: the change, in an open stack.

    Returns:
        The replacement, None for a fast-forward or a stack that needs a
        rebase.
    """
    if change.is_submitted or is_ancestor(change.repository, change.base, change.commit):
        return None
    return replacement(change.repository, change.topic)


def leaving_base(change: Change, rewrite: Replacement) -> list[Change]:
    """Finds the changes whose commits leave the base branch when a submit
    writes a stack in place up to a change: those of the replaced commits
    above it in the stack. They stay in review.

    Args:
        change: the change submitted.
        rewrite: what its stack replaces, see rewrite_of().

    Returns:
        The changes, oldest first.
    """
    submitted = {other.change_id for other in changes_submitted_with(change)}
    replaced = {change_id_of(change.repository, commit) for commit in rewrite.replaced}
    return [other for other in changes_in_stack(change.repository)
            if other.topic == change.topic and other.change_id in replaced
            and other.change_id not in submitted]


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
            + [f'{name(commit)} is a merge, which a stack cannot replace'
               for commit in rewrite.merges])


def submit(repository: Repository, change_id: str, do_force: bool = False) -> Submitted:
    """Moves the base branch forward to a change, which submits it and every
    change below it in its stack, like Gerrit does with a chain. A stack
    with nothing left is removed. Local branches stay as they are, the
    author's plustwo pull catches up.

    A stack that reopens submitted changes (see replacement()) is submitted
    in place: the base branch moves to the change, so its changes take the
    place of their old commits. The old commits above it leave the base
    branch, their changes stay in review (see leaving_base()). Other stacks
    that forked from a replaced commit move onto its new counterpart, with
    new patch sets. Those whose commit below left the base branch, or whose
    move conflicts, are asked to rebase.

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
            misses a commit, or, without forcing, threads are unresolved, so
            no point gets lost, or plustwo was updated since the process
            started (see is_outdated()), its rules may have changed.
    """
    if is_outdated():
        raise ChangeError(OUTDATED_TEXT)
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
            rewrite = replacement(repository, change.topic)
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
            result.left = leaving_base(change, rewrite)
            moves = _rewrite_base(repository, change, rewrite, submitted)
            for topic, rebased in moves.items():
                if rebased:
                    new_patch_sets(repository, topic, rebased)
                    result.moved.append(topic)
                else:
                    request_rebase(repository, repository.git('rev-parse', stack_ref(topic)))
                    result.to_rebase.append(topic)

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


def _rewrite_base(repository: Repository, change: Change, rewrite: Replacement,
                  submitted: list[Change]) -> dict[str, list[tuple[str, str]]]:
    """Writes a submit in place: moves the base branch to the change, see
    submit(). Other stacks of the base that forked from a replaced commit
    are replayed onto its new counterpart, but not moved yet.

    Args:
        repository: the repository.
        change: the top change submitted.
        rewrite: what its stack replaces.
        submitted: the changes submitted.

    Returns:
        The other stacks' topics, mapped to (old, new) per commit, empty
        for a stack that conflicted or whose commit below left the base.

    Raises:
        ChangeError: the base is checked out here and its local changes
            would be lost, or the base branch moved meanwhile.
    """
    base = rewrite.base
    old_tip = repository.git('rev-parse', f'refs/heads/{base}')
    new_commits = {other.change_id: other.commit for other in submitted}
    # Each replaced base commit, mapped to its new counterpart, '' for one
    # that leaves the base
    counterparts = {commit: new_commits.get(change_id_of(repository, commit) or '', '')
                    for commit in rewrite.replaced}
    moves = {}
    for topic in topics(repository):
        if topic == change.topic or stack_base(repository, topic) != base:
            continue
        commits = stack_commits(repository, topic)
        fork = repository.git('rev-parse', f'{commits[0]}^', check=False) if commits else ''
        if fork in counterparts:
            moves[topic] = replay(repository, commits, counterparts[fork])[0] \
                if counterparts[fork] else []

    message = f'plustwo: submit {change.topic} in place, replaces {len(rewrite.replaced)}'
    if base == current_branch(repository):
        # Like a merge, keeps the working copy right, and refuses to lose
        # local changes
        reset = subprocess.run([*repository.git_command(), 'reset', '--quiet', '--keep',
                                change.commit],
                               capture_output=True, text=True,
                               env=dict(os.environ, GIT_REFLOG_ACTION=message))
        if 0 != reset.returncode:
            raise ChangeError(f'{base} is checked out here with local changes a rewrite would '
                              f'lose: {reset.stderr.strip()}')
    else:
        # Only from the tip the stack was checked against
        moved = subprocess.run([*repository.git_command(), 'update-ref', '-m', message,
                                f'refs/heads/{base}', change.commit, old_tip],
                               capture_output=True, text=True)
        if 0 != moved.returncode:
            raise ChangeError(f'{base} moved meanwhile, look at the stack again')
    return moves

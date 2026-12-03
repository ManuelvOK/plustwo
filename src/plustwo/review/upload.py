# SPDX-License-Identifier: Zlib
"""Uploading a stack."""

from plustwo.config.settings import base_branch
from plustwo.git.commits import change_id_of
from plustwo.git.errors import ChangeError
from plustwo.git.lock import review_lock
from plustwo.git.notes import read_note, write_note
from plustwo.git.refs import STACK_PREFIX, commits_between, current_branch
from plustwo.git.repository import Repository
from plustwo.model.change import Change
from plustwo.review.changes import change_from, changes_in_stack, note_of, reference_change_id
from plustwo.review.patch_sets import add_patch_set, patch_sets_of
from plustwo.review.rebase import replay
from plustwo.review.setup import ensure_layout
from plustwo.review.stacks import (
    reopen_base, reopened_tail, set_stack_base, stack_base, stack_bases, stack_ref,
    submitted_below, topic_of_branch, worktrees_with)


def upload(repository: Repository, branch: str | None = None, topic: str | None = None,
           is_wip: bool | None = None, from_change: str | None = None,
           base: str | None = None
           ) -> tuple[list[tuple[Change, int, str | None]], str, bool, str | None,
                      str | None]:
    """Uploads the stack of a local branch: its commits that are not on the
    base branch. Like a push to Gerrit's refs/for/, every commit that isn't
    its change's latest patch set yet becomes the next one, and the stack's
    ref points to the branch's top.

    The review of a change lives on its latest patch set, so a new patch
    set gets that note, whatever an amend copied to the local commit. A
    pending rebase request is cleared. A branch on top of another stack
    makes that stack bigger, under its topic, like a longer relation chain
    in Gerrit. The stack's base branch is recorded, like the target branch
    of a Gerrit change: an upload of a stack keeps it, only a given base
    moves the stack. A stack that brings back submitted changes reopens
    them, under the topic and onto the base they were submitted with, and
    takes every commit above them on the base branch along, see
    reopened_tail(). The branch then moves to the stack's new top, so it
    holds what is under review. A reopened
    change below an open stack grows it. Submitted commits at the bottom,
    as above a base branch that was moved back, are left out.

    Args:
        repository: the repository.
        branch: the local branch, None for the checked out one.
        topic: the stack's topic, None for the topic of the submit record
            of a submitted change the stack reopens, else the branch's
            name without a leading review/, or the topic of the stack the
            branch grows. A given topic is never replaced by another.
        is_wip: True or False marks every change of the stack work in
            progress or ready, like Gerrit's %wip and %ready. None leaves
            the marks.
        from_change: a change of the stack, see reference_change_id(). Then
            only it and the changes above it are marked work in progress,
            or it and the changes below it ready. None for all.
        base: the base branch, None for the stack's recorded one, else the
            one of the submitted changes the branch reopens, else the one
            of the stack the branch grows, else the setting review.base,
            see upload_base().

    Returns:
        ((change, patch set number, patch set type) per new patch set, the
        topic, whether an existing stack grew, the base the stack moved
        away from or None, a line about the branch taking the reopened
        commits or None).

    Raises:
        ChangeError: HEAD is detached without a topic, the base branch
            doesn't exist, the branch is the base, has no commits beyond
            it or a commit without Change-Id, a change is in another stack,
            a reopened change's topic is an open stack's with other
            changes, the commits it reopens can't be taken along (see
            reopened_tail(), _take_in()), from_change isn't in the stack,
            or nothing changed.
    """
    with review_lock(repository):
        ensure_layout(repository)
        branch = branch or current_branch(repository)
        if branch is None and topic is None:
            raise ChangeError('HEAD is detached, check out a branch or give a topic')
        tip = repository.git('rev-parse', branch or 'HEAD')
        base = base or upload_base(repository, topic or topic_of_branch(branch or ''), tip)
        if not repository.git('rev-parse', '--verify', '--quiet', f'refs/heads/{base}',
                              check=False):
            raise ChangeError(f'there is no branch {base}, upload with --base <branch>')
        if base == branch:
            raise ChangeError(f'{base} is the base branch, upload from another branch')
        commits = commits_between(repository, base, tip)
        commits = commits[submitted_below(repository, commits):]
        if not commits:
            raise ChangeError(f'{branch or "HEAD"} has no commits beyond {base} and the '
                              'submitted changes')
        change_ids = []
        for commit in commits:
            change_id = change_id_of(repository, commit)
            if change_id is None:
                raise ChangeError(f'{commit[:8]} has no Change-Id. Run plustwo init, then '
                                  'amend it to get one.')
            change_ids.append(change_id)
        open_changes = changes_in_stack(repository)
        in_review = {change.change_id: change.topic for change in open_changes}
        tail = reopened_tail(repository, base, tip, change_ids)
        if tail:
            for old, new in _take_in(repository, tip, change_ids, tail, open_changes):
                commits.append(new)
                change_ids.append(change_id_of(repository, old) or '')
            tip = commits[-1]
        is_topic_given = topic is not None
        topic = topic or _reopened_topic(repository, change_ids, in_review) \
            or topic_of_branch(branch or '')
        has_grown = False
        if not is_topic_given and not repository.git('rev-parse', '--verify', '--quiet',
                                                     stack_ref(topic), check=False):
            others = {in_review[change_id] for change_id in change_ids if change_id in in_review}
            if 1 == len(others):
                topic, has_grown = others.pop(), True
        elsewhere = {change_id: other for change_id, other in in_review.items()
                     if other != topic}
        for change_id in change_ids:
            if change_id in elsewhere:
                raise ChangeError(f'{change_id[:8]} is in review in the stack '
                                  f'{elsewhere[change_id]} already')

        # The work in progress mark of each commit, None to leave it
        marks = [is_wip] * len(commits)
        if is_wip is not None and from_change:
            from_id = reference_change_id(repository, from_change)
            index = next((index for index, change_id in enumerate(change_ids)
                          if change_id.startswith(from_id)), None)
            if index is None:
                raise ChangeError(f'{from_change} is not in the stack of {branch or "HEAD"}')
            # wip goes up the stack from the change, ready down from it
            marks = [is_wip if (position >= index if is_wip else position <= index) else None
                     for position in range(len(commits))]

        # A new patch set per commit that isn't one yet
        uploaded = []
        is_marked = False
        for commit, change_id, mark in zip(commits, change_ids, marks):
            patch_sets = patch_sets_of(repository, change_id)
            latest = max(patch_sets, default=0)
            if latest and patch_sets[latest] == commit:
                note = read_note(repository, commit)
                if note.get('rebase_requested') or (mark is not None
                                                    and mark != note.get('wip', False)):
                    note['rebase_requested'] = False
                    if mark is not None:
                        note['wip'] = mark
                    write_note(repository, commit, note)
                    is_marked = True
                continue
            note = read_note(repository, patch_sets[latest] if latest else commit)
            change = change_from(repository, commit, topic, note)
            change.rebase_is_requested = False
            if mark is not None:
                change.is_wip = mark
            uploaded.append((change, *add_patch_set(change)))
            write_note(repository, commit, note_of(change))
        old_top = repository.git('rev-parse', '--verify', '--quiet', stack_ref(topic), check=False)
        old_base = stack_bases(repository).get(topic)
        if not uploaded and old_top == tip and not is_marked and base == old_base:
            raise ChangeError(f'{topic} is uploaded already, nothing changed')
        repository.git('update-ref', stack_ref(topic), tip)
        set_stack_base(repository, topic, base)
        moved = old_base if old_top and old_base and old_base != base else None
        branch_line = _move_branch(repository, branch, tip) if tail and branch else None
        return uploaded, topic, has_grown, moved, branch_line


def _move_branch(repository: Repository, branch: str, tip: str) -> str:
    """Moves a branch to the top of its stack after an upload took
    reopened commits in. The top is above the branch's own one, so it is a
    fast-forward. Checked out here, reset --keep keeps the working tree's
    changes, checked out in another worktree only that one can move it.

    Args:
        repository: the repository.
        branch: the uploaded branch.
        tip: the stack's new top.

    Returns:
        What happened, as a short line.
    """
    count = repository.git('rev-list', '--count', f'refs/heads/{branch}..{tip}')
    command = f'git reset --keep {tip[:12]}'
    here = str(repository.path)
    if branch == current_branch(repository):
        repository.git('reset', '--quiet', '--keep', tip, check=False)
        if repository.git('rev-parse', 'HEAD') != tip:
            return (f'{branch} stays without the {count} reopened commit(s), the working '
                    f'tree is in the way: {command}')
        return f'{branch}: moved up by the {count} reopened commit(s)'
    elsewhere = [path for path in worktrees_with(repository, branch) if path != here]
    if elsewhere:
        return f'{branch} is checked out in {elsewhere[0]}, move it there: {command}'
    repository.git('update-ref', f'refs/heads/{branch}', tip)
    return f'{branch}: moved up by the {count} reopened commit(s)'


def _take_in(repository: Repository, tip: str, change_ids: list[str], tail: list[str],
             open_changes: list[Change]) -> list[tuple[str, str]]:
    """Takes the base commits above the changes an upload reopens into its
    stack: each in its newest version, the open stack's one for a change
    in review, replayed on top of the upload. An open stack that gets one
    of its changes this way comes along whole, the upload grows it.

    Args:
        repository: the repository.
        tip: the commit uploaded.
        change_ids: the Change-Ids of the uploaded commits.
        tail: the base commits above the last reopened one, oldest first,
            see reopened_tail().
        open_changes: the changes of the open stacks.

    Returns:
        (taken commit, replayed commit) per commit, oldest first.

    Raises:
        ChangeError: a base commit has no Change-Id, or a commit doesn't
            apply on top of the upload.
    """
    newest = {change.change_id: change for change in open_changes}
    included = set(change_ids)
    taken = []
    for commit in tail:
        change_id = change_id_of(repository, commit)
        if change_id is None:
            raise ChangeError(f'{commit[:8]} on the base has no Change-Id, a stack cannot '
                              'reopen it')
        taken.append(newest[change_id].commit if change_id in newest else commit)
        included.add(change_id)
    grown = {newest[change_id].topic for change_id in included if change_id in newest}
    for change in open_changes:
        if change.topic in grown and change.change_id not in included:
            taken.append(change.commit)
            included.add(change.change_id)
    replayed, conflict = replay(repository, taken, tip)
    if conflict is not None:
        name = repository.git('log', '-1', '--format=%h %s', '--abbrev=8', conflict)
        raise ChangeError(f'{name} goes back into review with the reopened changes, but it '
                          'does not apply on top of them: rebase it onto the branch and '
                          'upload again')
    return replayed


def _reopened_topic(repository: Repository, change_ids: list[str],
                    in_review: dict[str, str]) -> str | None:
    """Finds the topic a stack that reopens submitted changes was submitted
    with.

    Args:
        repository: the repository.
        change_ids: the Change-Ids of the stack, oldest first.
        in_review: the Change-Ids of the open stacks, mapped to their
            topics.

    Returns:
        The topic of the submit record on the latest patch set of the
        first change in no open stack that has one, None if none has.

    Raises:
        ChangeError: an open stack with other changes has that topic, the
            upload would replace it.
    """
    for change_id in change_ids:
        if change_id in in_review:
            continue
        patch_sets = patch_sets_of(repository, change_id)
        if patch_sets:
            record = read_note(repository, patch_sets[max(patch_sets)]).get('submit') or {}
            if record.get('topic'):
                topic = str(record['topic'])
                others = sorted(other for other, other_topic in in_review.items()
                                if other_topic == topic and other not in change_ids)
                if others:
                    raise ChangeError(
                        f'{change_id[:8]} was submitted with the topic {topic}, whose open '
                        f'stack has other changes ({", ".join(other[:8] for other in others)}). '
                        'Upload with --topic <name>.')
                return topic
    return None


def upload_base(repository: Repository, topic: str, tip: str) -> str:
    """Finds the base branch of an upload that names none.

    Args:
        repository: the repository.
        topic: the stack's topic, as far as known before the upload.
        tip: the commit uploaded.

    Returns:
        The recorded base of the stack of the topic, else the one of the
        submitted changes the tip reopens (see reopen_base()), else the
        one of the newest stack whose top the tip contains (the branch grows it), else
        the setting review.base.
    """
    if topic and repository.git('rev-parse', '--verify', '--quiet', stack_ref(topic),
                                check=False):
        return stack_base(repository, topic)
    reopened = reopen_base(repository, tip)
    if reopened:
        return reopened
    grown = repository.git('for-each-ref', '--sort=-committerdate', '--count=1',
                           '--format=%(refname)', f'--merged={tip}', STACK_PREFIX, check=False)
    if grown:
        return stack_base(repository, grown[len(STACK_PREFIX):])
    return base_branch(repository)

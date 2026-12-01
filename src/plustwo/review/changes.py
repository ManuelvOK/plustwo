# SPDX-License-Identifier: Zlib
"""Finding changes and reading and writing their review."""

import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from plustwo.config.registry import registered_repositories, review_repositories
from plustwo.config.settings import base_branch, submitted_days
from plustwo.git.commits import CHANGE_ID_PATTERN, change_id_of
from plustwo.git.errors import ChangeError
from plustwo.git.lock import review_lock
from plustwo.git.notes import read_note, read_notes, write_note
from plustwo.git.refs import (
    PATCH_SET_PREFIX, commits_between, current_branch, refs_with_prefix)
from plustwo.git.repository import Repository
from plustwo.model.change import Change
from plustwo.model.comment import OLD_STATUSES, RESOLVED, Comment
from plustwo.model.message import Message
from plustwo.model.move import Move
from plustwo.model.vote import Vote
from plustwo.review.patch_sets import add_patch_set, patch_sets_of
from plustwo.review.setup import ensure_layout
from plustwo.review.stacks import (
    base_branches, change_id_on_branch, first_own_commit, stack_bases, stack_ref, topics)


# What an edit of update_change() returns
T = TypeVar('T')


def change_from(repository: Repository, commit: str, topic: str, note: dict[str, Any],
                change_id: str | None = None, subject: str | None = None,
                patch_sets: dict[int, str] | None = None) -> Change:
    """Builds a Change from a commit of a stack and its note. A note whose
    fields were broken by hand counts as empty, see parse_note().

    Args:
        repository: the repository.
        commit: the change's commit.
        topic: the topic of the change's stack, '' for none.
        note: the commit's review note.
        change_id: the Change-Id, None to read it from the commit.
        subject: the commit message's first line, None to read it.
        patch_sets: each patch set's number, mapped to its commit. None to
            read them from git.

    Returns:
        The change.
    """
    try:
        return _change_from(repository, commit, topic, note, change_id, subject, patch_sets)
    except (TypeError, ValueError, KeyError, AttributeError):
        return _change_from(repository, commit, topic, {}, change_id, subject, patch_sets)


def _change_from(repository: Repository, commit: str, topic: str, note: dict[str, Any],
                 change_id: str | None, subject: str | None,
                 patch_sets: dict[int, str] | None) -> Change:
    """Builds a Change, see change_from(), failing on a broken note.

    Args:
        repository: the repository.
        commit: the change's commit.
        topic: the topic of the change's stack.
        note: the commit's review note.
        change_id: the Change-Id, None to read it.
        subject: the commit message's first line, None to read it.
        patch_sets: the patch sets, None to read them.

    Returns:
        The change.

    Raises:
        TypeError: a field of the note has the wrong form, also KeyError,
            ValueError and AttributeError.
    """
    change_id = change_id or change_id_of(repository, commit) or ''
    comments = []
    for comment in note.get('comments', []):
        # A copy: one note can be read for several copies of a change
        comment = dict(comment)
        messages = [Message(**message) for message in comment.pop('messages', [])]
        # Notes of older versions keep a status per thread instead
        old_status = OLD_STATUSES.get(comment.pop('status', None))
        sent = [message for message in messages if message.sent]
        if RESOLVED == old_status and sent and all(message.unresolved is None
                                                  for message in messages):
            sent[-1].unresolved = False
        comment['moves'] = [Move(**move) for move in comment.get('moves', [])]
        comment.setdefault('id', hashlib.sha1(
            f'{change_id} {comment["number"]} {comment["place"]}'.encode()).hexdigest()[:12])
        comments.append(Comment(**comment, messages=messages))
    return Change(change_id=change_id,
                  commit=commit,
                  subject=subject if subject is not None else repository.git(
                      'log', '-1', '--format=%s', commit),
                  topic=topic,
                  comments=comments,
                  repository=repository,
                  patch_sets=(patch_sets if patch_sets is not None
                              else patch_sets_of(repository, change_id)),
                  votes=[Vote(**vote) for vote in note.get('votes', [])],
                  needs_verified=note.get('verified_required', False),
                  rebase_is_requested=note.get('rebase_requested', False),
                  rebased_patch_set=note.get('rebased_patch_set', 0),
                  rebase_conflict=note.get('rebase_conflict', '') if note.get(
                      'rebase_requested') else '',
                  uploads={int(number): time for number, time in note.get('uploads', {}).items()},
                  reviewed=note.get('reviewed', {}),
                  approved=note.get('approved', {}),
                  uploaders={int(number): name
                             for number, name in note.get('uploaders', {}).items()},
                  found_patch_sets=[int(number) for number in note.get('found', [])],
                  submitted_time=(note.get('submit') or {}).get('time', 0),
                  is_wip=note.get('wip', False))


def note_of(change: Change) -> dict[str, Any]:
    """Writes a change's review as its note.

    Args:
        change: the change.

    Returns:
        The note's JSON object.
    """
    return {'comments': [{'number': comment.number,
                          'id': comment.id,
                          'place': comment.place,
                          'patch_set': comment.patch_set,
                          'side': comment.side,
                          'messages': [vars(message) for message in comment.messages],
                          **({'moves': [vars(move) for move in comment.moves]}
                             if comment.moves else {})}
                         for comment in change.comments],
            'votes': [vars(vote) for vote in change.votes],
            'verified_required': change.needs_verified,
            'rebase_requested': change.rebase_is_requested,
            'rebased_patch_set': change.rebased_patch_set,
            **({'rebase_conflict': change.rebase_conflict}
               if change.rebase_is_requested and change.rebase_conflict else {}),
            'uploads': {str(number): time for number, time in change.uploads.items()},
            'reviewed': change.reviewed,
            'approved': change.approved,
            'uploaders': {str(number): name for number, name in change.uploaders.items()},
            **({'found': change.found_patch_sets} if change.found_patch_sets else {}),
            'wip': change.is_wip}


def changes_in_stack(repository: Repository) -> list[Change]:
    """Reads all changes of the uploaded stacks of a repository.

    Args:
        repository: the repository.

    Returns:
        The changes, stack by stack and oldest first within a stack.
    """
    ensure_layout(repository)
    # A few git calls for all changes, not several per change
    all_patch_sets: dict[str, dict[int, str]] = {}
    output = repository.git('for-each-ref', '--format=%(refname) %(objectname)', PATCH_SET_PREFIX)
    for line in filter(None, output.split('\n')):
        ref, commit = line.split(' ')
        change_id, number = ref[len(PATCH_SET_PREFIX):].rsplit('/', 1)
        all_patch_sets.setdefault(change_id, {})[int(number)] = commit
    default = base_branch(repository)
    bases = stack_bases(repository)
    # (commit, subject, Change-Id or '') per commit, oldest first, per topic
    entries: dict[str, list[tuple[str, str, str]]] = {}
    for topic in topics(repository):
        output = repository.git('log', '--reverse', '--format=%H%x1f%s%x1f%B%x1e',
                                f'{bases.get(topic, default)}..{stack_ref(topic)}', check=False)
        for entry in filter(str.strip, output.split('\x1e')):
            commit, subject, body = entry.strip('\n').split('\x1f', 2)
            match = CHANGE_ID_PATTERN.search(body)
            entries.setdefault(topic, []).append((commit, subject,
                                                  match.group(1) if match else ''))
    notes = read_notes(repository, [commit for commits in entries.values()
                                    for commit, _, _ in commits])
    latest = {change_id: patch_sets[max(patch_sets)]
              for change_id, patch_sets in all_patch_sets.items()}
    stacks = []
    for topic, commits in entries.items():
        # Old base commits below the stack after a rewrite of the base
        start = first_own_commit(repository, bases.get(topic, default),
                                 [(commit, change_id) for commit, _, change_id in commits],
                                 notes, latest)
        stacks += [(topic, commit, subject, change_id)
                   for commit, subject, change_id in commits[start:] if change_id]
    changes = [change_from(repository, commit, topic, notes.get(commit, {}), change_id, subject,
                           all_patch_sets.get(change_id, {}))
               for topic, commit, subject, change_id in stacks]
    for change in changes:
        change.repository_name = repository.path.name
        change.base = bases.get(change.topic, default)
    return changes


def closed_changes(repository: Repository, in_review: set[str]) -> list[Change]:
    """Reads the changes with patch sets that are in no open stack, the
    submitted and the abandoned ones, from the notes of their latest patch
    sets. Cheap, with a few git calls for all, since it doesn't look at the
    base branches. So they are not marked submitted, their submitted_time
    tells the ones submitted with a record, see submit().

    Args:
        repository: the repository.
        in_review: the Change-Ids of the changes in the open stacks.

    Returns:
        The changes, without subjects. Their topic is the one of the submit
        record.
    """
    all_patch_sets: dict[str, dict[int, str]] = {}
    for ref, commit in refs_with_prefix(repository, PATCH_SET_PREFIX).items():
        change_id, number = ref[len(PATCH_SET_PREFIX):].rsplit('/', 1)
        if change_id not in in_review:
            all_patch_sets.setdefault(change_id, {})[int(number)] = commit
    latest = {change_id: patch_sets[max(patch_sets)]
              for change_id, patch_sets in all_patch_sets.items()}
    notes = read_notes(repository, list(latest.values()))
    changes = []
    for change_id, commit in sorted(latest.items()):
        note = notes.get(commit, {})
        change = change_from(repository, commit, (note.get('submit') or {}).get('topic', ''),
                             note, change_id, '', all_patch_sets[change_id])
        change.repository_name = repository.path.name
        changes.append(change)
    return changes


def recently_submitted(repository: Repository, in_review: set[str] | None = None
                       ) -> list[Change]:
    """Reads the changes submitted recently, like Gerrit's Recently closed:
    a commit on a base branch from the last review.submitted-days days
    has their Change-Id, they have patch sets and are in no open stack.
    One git log per base branch. A commit that is no patch set yet
    becomes one, see submitted_from().

    Args:
        repository: the repository.
        in_review: the Change-Ids of the changes in the open stacks, None
            to read them.

    Returns:
        The changes, marked submitted, the newest commit first.
    """
    if in_review is None:
        in_review = {change.change_id for change in changes_in_stack(repository)}
    all_patch_sets: dict[str, dict[int, str]] = {}
    for ref, commit in refs_with_prefix(repository, PATCH_SET_PREFIX).items():
        change_id, number = ref[len(PATCH_SET_PREFIX):].rsplit('/', 1)
        if change_id not in in_review:
            all_patch_sets.setdefault(change_id, {})[int(number)] = commit
    # Each Change-Id, mapped to (time, commit, base branch, subject)
    found: dict[str, tuple[int, str, str, str]] = {}
    for base in base_branches(repository):
        output = repository.git(
            'log', f'--since={submitted_days(repository)}.days.ago',
            '--format=%H%x1f%ct%x1f%s%x1f%(trailers:key=Change-Id,valueonly,separator=%x1f)%x1e',
            f'refs/heads/{base}', '--', check=False)
        for record in filter(str.strip, output.split('\x1e')):
            commit, moment, subject, *change_ids = record.strip('\n').split('\x1f')
            for change_id in change_ids:
                # The newest commit wins, git log lists it first.
                if change_id in all_patch_sets and (change_id not in found
                                                    or int(moment) > found[change_id][0]):
                    found[change_id] = (int(moment), commit, base, subject)
    latest = {change_id: all_patch_sets[change_id][max(all_patch_sets[change_id])]
              for change_id in found}
    notes = read_notes(repository, list(latest.values()))
    changes = []
    for change_id, (_, commit, base, subject) in sorted(found.items(),
                                                        key=lambda item: -item[1][0]):
        if commit not in all_patch_sets[change_id].values():
            changes.append(submitted_from(repository, change_id, commit, base))
            continue
        note = notes.get(latest[change_id], {})
        change = change_from(repository, latest[change_id], '', note, change_id, subject,
                             all_patch_sets[change_id])
        changes.append(_mark_submitted(change, note, base))
    return changes


def former_stack(change: Change) -> list[Change]:
    """Finds the changes a submitted change was submitted with, like
    Gerrit's relation chain by parent order: the run of consecutive
    commits on its base branch (first parents) whose changes have a
    submit record with its topic. Another commit in between ends the run.
    The changes of that topic still open on top of the run follow, as
    after a submit of part of a stack.

    Args:
        change: the submitted change.

    Returns:
        The changes, the submitted ones marked so, oldest first, the change
        among them. Only the change without a topic or a commit on the base.
    """
    repository = change.repository
    on_base = _base_commit(repository, change.change_id)
    if not change.topic or on_base is None:
        return [change]
    commit, base = on_base
    in_stack = changes_in_stack(repository)
    topics_of = _submitted_topics(repository, in_stack)
    older = _submitted_run(repository, topics_of, change.topic, f'{commit}~') \
        if repository.git('rev-parse', '--verify', '--quiet', f'{commit}~', check=False) else []
    newer = _submitted_run(repository, topics_of, change.topic, '--reverse', '--ancestry-path',
                           f'{commit}..refs/heads/{base}')
    run = older[::-1] + [(commit, change.change_id)] + newer
    stack = [change if change_id == change.change_id
             else submitted_from(repository, change_id, other_commit, base)
             for other_commit, change_id in run]
    above = [other for other in in_stack if other.topic == change.topic]
    if above and repository.git('rev-parse', f'{above[0].commit}^', check=False) == run[-1][0]:
        stack += above
    return stack


def _submitted_topics(repository: Repository, in_stack: list[Change]) -> dict[str, str]:
    """Reads the topics of the submit records of the closed changes.

    Args:
        repository: the repository.
        in_stack: the changes of the open stacks.

    Returns:
        Each submitted change's Change-Id, mapped to its record's topic.
    """
    in_review = {other.change_id for other in in_stack}
    return {other.change_id: other.topic for other in closed_changes(repository, in_review)
            if other.submitted_time}


def _submitted_run(repository: Repository, topics_of: dict[str, str], topic: str,
                   *arguments: str) -> list[tuple[str, str]]:
    """Follows base commits while their changes were submitted with a topic.

    Args:
        repository: the repository.
        topics_of: the submit records' topics, see _submitted_topics().
        topic: the topic.
        *arguments: git log's arguments that list the commits, the nearest
            first.

    Returns:
        (commit, Change-Id) per commit of the run, nearest first.
    """
    run = []
    output = repository.git('log', '--first-parent',
                            '--format=%H%x1f%(trailers:key=Change-Id,valueonly,separator=%x1f)%x1e',
                            *arguments, '--', check=False)
    for record in filter(str.strip, output.split('\x1e')):
        commit, *change_ids = record.strip('\n').split('\x1f')
        change_id = next((other for other in change_ids if other), '')
        if topics_of.get(change_id) != topic:
            break
        run.append((commit, change_id))
    return run


def related_changes(change: Change) -> list[Change]:
    """Finds the changes of a change's stack, for the stack pane and the
    relation chain.

    Args:
        change: the change.

    Returns:
        The changes of its open stack, after the ones of its topic
        submitted right below it, as after a submit of part of the stack.
        For a submitted change the ones it was submitted with, see
        former_stack(). Oldest first.
    """
    if change.is_submitted:
        return former_stack(change)
    repository = change.repository
    in_stack = changes_in_stack(repository)
    stack = [other for other in in_stack if other.topic == change.topic]
    fork = repository.git('rev-parse', '--verify', '--quiet', f'{stack[0].commit}^',
                          check=False) if stack else ''
    # Cheap first: only a submitted change below needs the submit records
    fork_id = change_id_of(repository, fork) if fork else None
    if not fork_id or any(fork_id == other.change_id for other in in_stack) \
            or not patch_sets_of(repository, fork_id):
        return stack
    topics_of = _submitted_topics(repository, in_stack)
    below = _submitted_run(repository, topics_of, change.topic, fork)
    return [submitted_from(repository, change_id, commit, change.base)
            for commit, change_id in below[::-1]] + stack


def all_changes(list_name: str | None = None, with_submitted: bool = False) -> list[Change]:
    """Reads the changes of every repository reviews are shown for, see
    review_repositories().

    Args:
        list_name: the list of repositories, None for all.
        with_submitted: whether the recently submitted changes follow, see
            recently_submitted(). They come after all changes in review,
            so the overview numbers of those stay the same.

    Returns:
        The changes, repository by repository. Each change knows its
        repository and its registered name.
    """
    names = {repository: name for name, repository in registered_repositories().items()}
    changes = []
    submitted = []
    for repository in review_repositories(list_name):
        in_review = changes_in_stack(repository)
        if with_submitted:
            submitted += recently_submitted(repository,
                                            {change.change_id for change in in_review})
        changes += in_review
    for change in changes + submitted:
        change.repository_name = names.get(change.repository, change.repository_name)
    return changes + submitted


def find_change(repository: Repository, reference: str) -> Change:
    """Finds the change a reference refers to in one repository.

    Args:
        repository: the repository.
        reference: an overview number or a Change-Id prefix. A prefix no
            change in review has finds a submitted change, see
            submitted_change().

    Returns:
        The change.

    Raises:
        ChangeError: no change or several fit.
    """
    changes = changes_in_stack(repository)
    if _is_in(changes, reference):
        return _find_in(changes, reference)
    return submitted_change(repository, reference)


def find_change_anywhere(reference: str) -> Change:
    """Finds the change a reference refers to in all repositories reviews
    are shown for, see review_repositories(). The change knows its
    repository.

    Args:
        reference: an overview number, a Change-Id prefix or repo:prefix. A
            prefix no change in review has finds a submitted change, see
            submitted_change_anywhere().

    Returns:
        The change.

    Raises:
        ChangeError: no change or several fit, or no such repository.
    """
    changes = all_changes()
    name, colon, rest = reference.rpartition(':')
    if colon:
        changes = [change for change in changes
                   if name in (change.repository_name, change.repository.path.name)]
    if _is_in(changes, rest):
        return _find_in(changes, rest)
    return submitted_change_anywhere(reference)


def submitted_change(repository: Repository, reference: str) -> Change:
    """Finds a submitted change, see submitted_changes_in().

    Args:
        repository: the repository.
        reference: a Change-Id prefix.

    Returns:
        The change, marked submitted.

    Raises:
        ChangeError: no submitted change or several fit.
    """
    return submitted_changes_in([repository], reference)


def submitted_change_anywhere(reference: str) -> Change:
    """Finds a submitted change like submitted_change(), in all
    repositories reviews are shown for.

    Args:
        reference: a Change-Id prefix or repo:prefix.

    Returns:
        The change, marked submitted. It knows its repository.

    Raises:
        ChangeError: no submitted change or several fit.
    """
    name, colon, _ = reference.rpartition(':')
    registered = registered_repositories()
    repositories = [repository for repository in review_repositories()
                    if not colon or name in (repository.path.name, next(
                        (key for key, value in registered.items() if value == repository), None))]
    return submitted_changes_in(repositories, reference)


def submitted_changes_in(repositories: list[Repository], reference: str) -> Change:
    """Finds a submitted change in some repositories: it has patch sets, is
    in no open stack, and a commit with its Change-Id is on a base branch,
    anywhere in its history. So a rebase of the base branch after the
    submit doesn't lose it, see submitted_from().

    Args:
        repositories: the repositories to search.
        reference: a Change-Id prefix or repo:prefix.

    Returns:
        The change, marked submitted.

    Raises:
        ChangeError: no submitted change or several fit.
    """
    prefix = reference.rpartition(':')[2]
    found = []
    for repository in repositories:
        ids = {change_id for change_id in _patch_set_change_ids(repository)
               if change_id.startswith(prefix)}
        if ids:
            ids -= {change.change_id for change in changes_in_stack(repository)}
        for change_id in sorted(ids):
            on_base = _base_commit(repository, change_id)
            if on_base is not None:
                found.append((repository, change_id, *on_base))
    if len(found) > 1:
        raise ChangeError(f'"{reference}" fits several changes, give more of the Change-Id')
    if not found:
        raise ChangeError(f'no change with a Change-Id starting with "{prefix}"')
    return submitted_from(*found[0])


def _patch_set_change_ids(repository: Repository) -> set[str]:
    """Lists the Change-Ids that have patch sets.

    Args:
        repository: the repository.

    Returns:
        The Change-Ids.
    """
    output = repository.git('for-each-ref', '--format=%(refname)', PATCH_SET_PREFIX, check=False)
    return {ref[len(PATCH_SET_PREFIX):].rsplit('/', 1)[0]
            for ref in filter(None, output.split('\n'))}


def _base_commit(repository: Repository, change_id: str) -> tuple[str, str] | None:
    """Finds the newest commit with a Change-Id trailer on a base branch.

    Args:
        repository: the repository.
        change_id: the full Change-Id.

    Returns:
        (commit, base branch), None if no base branch has one.
    """
    newest: tuple[int, str, str] | None = None
    for base in base_branches(repository):
        commit = change_id_on_branch(repository, change_id, base)
        if commit is None:
            continue
        moment = int(repository.git('log', '-1', '--format=%ct', commit))
        if newest is None or moment > newest[0]:
            newest = (moment, commit, base)
    return None if newest is None else (newest[1], newest[2])


def submitted_from(repository: Repository, change_id: str, commit: str, base: str,
                   has_lock: bool = False) -> Change:
    """Reads a submitted change whose commit on the base branch is known.
    Its review is the note of its latest patch set. A commit on the base
    that is no patch set yet, as after an amend or a rebase of the base
    branch, becomes the next one with that note, like Gerrit does when a
    direct push closes a change with a commit it doesn't know.

    Args:
        repository: the repository.
        change_id: the full Change-Id.
        commit: the change's commit on the base branch.
        base: the base branch.
        has_lock: whether the caller holds review_lock() already.

    Returns:
        The change, marked submitted.
    """
    patch_sets = patch_sets_of(repository, change_id)
    if commit not in patch_sets.values():
        if not has_lock:
            with review_lock(repository):
                return submitted_from(repository, change_id, commit, base, True)
    # Decided before the lock: an upload that held it may have put the
    # change into a stack again. Its new patch set isn't yet in the old
    # stack ref, which made it look submitted, see first_own_commit().
    if commit not in patch_sets.values() and all(
            change_id != other.change_id for other in changes_in_stack(repository)):
        latest = patch_sets[max(patch_sets)]
        note = read_note(repository, latest)
        change = change_from(repository, commit, '', note, change_id, patch_sets=patch_sets)
        # Not uploaded by who looked: whoever committed it there
        number, _ = add_patch_set(change, repository.git('log', '-1', '--format=%cn', commit))
        change.found_patch_sets.append(number)
        write_note(repository, commit, submitted_note(change, note))
    else:
        latest = patch_sets[max(patch_sets)]
        note = read_note(repository, latest)
        change = change_from(repository, latest, '', note, change_id, patch_sets=patch_sets)
    return _mark_submitted(change, note, base)


def _mark_submitted(change: Change, note: dict[str, Any], base: str) -> Change:
    """Marks a change submitted, with the topic of its submit record.

    Args:
        change: the change, changed in place.
        note: its note, with the submit record if there is one.
        base: the base branch it is on.

    Returns:
        The change.
    """
    change.is_submitted = True
    change.base = base
    change.topic = (note.get('submit') or {}).get('topic', '') or change.topic
    change.repository_name = change.repository.path.name
    return change


def submitted_note(change: Change, old: dict[str, Any]) -> dict[str, Any]:
    """Writes the note of a submitted change, keeping the submit record of
    its old note, see submit().

    Args:
        change: the change.
        old: the note it was read from.

    Returns:
        The note's JSON object.
    """
    note = note_of(change)
    if 'submit' in old:
        note['submit'] = old['submit']
    return note


def _is_in(changes: list[Change], reference: str) -> bool:
    """Tells whether a reference is for the changes in review, see
    _find_in(): a number, or a prefix one of them has.

    Args:
        changes: the changes in review.
        reference: an overview number or a Change-Id prefix.

    Returns:
        True if _find_in() decides about it.
    """
    return reference.isdigit() or any(change.change_id.startswith(reference)
                                      for change in changes)


def _find_in(changes: list[Change], reference: str) -> Change:
    """Finds the change of a list a reference refers to.

    Args:
        changes: the changes, in overview order.
        reference: an overview number or a Change-Id prefix.

    Returns:
        The change.

    Raises:
        ChangeError: no change or several fit.
    """
    if reference.isdigit():
        index = int(reference)
        if 1 <= index <= len(changes):
            return changes[index - 1]
        raise ChangeError(f'no change number {index}, the stacks have {len(changes)}')
    matches = [change for change in changes if change.change_id.startswith(reference)]
    if 1 == len(matches):
        return matches[0]
    if not matches:
        raise ChangeError(f'no change with a Change-Id starting with "{reference}"')
    raise ChangeError(f'"{reference}" fits several changes, give more of the Change-Id')


def update_change(repository: Repository, change_id: str, edit: Callable[[Change], T]) -> T:
    """Changes a change's review under the lock and stores it. Reads the
    change fresh, because another process may have written since it was
    shown, and because an amend may have given it a new commit.

    Args:
        repository: the repository the change is in review in.
        change_id: the full Change-Id.
        edit: a function that changes the change it is given.

    Returns:
        What edit returned.

    A submitted change is changed too, its note is the one of its latest
    patch set, see submitted_from(). The edit refuses what a submitted
    change doesn't take, like votes.

    Raises:
        ChangeError: the change is neither in review nor submitted.
    """
    with review_lock(repository):
        for change in changes_in_stack(repository):
            if change_id == change.change_id:
                result = edit(change)
                write_note(repository, change.commit, note_of(change))
                return result
        on_base = _base_commit(repository, change_id)
        if on_base is not None and patch_sets_of(repository, change_id):
            change = submitted_from(repository, change_id, *on_base, has_lock=True)
            old = read_note(repository, change.commit)
            result = edit(change)
            write_note(repository, change.commit, submitted_note(change, old))
            return result
    raise ChangeError(f'the change {change_id[:8]} is not in review any more')


def comment_of(change: Change, number: int) -> Comment:
    """Finds a thread of a change by its number.

    Args:
        change: the change.
        number: the thread's number.

    Returns:
        The thread.

    Raises:
        ChangeError: the change has no thread with that number.
    """
    comment = change.comment(number)
    if comment is None:
        raise ChangeError(f'{change.short_id()} has no comment {number}')
    return comment


def reference_change_id(repository: Repository, reference: str) -> str:
    """Finds the Change-Id a reference of an upload refers to.

    Args:
        repository: the repository.
        reference: an overview number of an uploaded change, or a Change-Id
            prefix.

    Returns:
        The full Change-Id for a number, else the reference itself.
    """
    if reference.isdigit():
        return find_change(repository, reference).change_id
    return reference


def branch_with_change(repository: Repository, reference: str) -> str:
    """Finds the local branch holding a change, for an upload naming one.

    Args:
        repository: the repository.
        reference: an overview number or a Change-Id prefix.

    Returns:
        The checked out branch if it has the change, else the only branch
        that has it.

    Raises:
        ChangeError: no branch or several have the change.
    """
    base = base_branch(repository)
    current = current_branch(repository)
    try:
        change_id = reference_change_id(repository, reference)
    except ChangeError:
        # Numbers count uploaded changes only. A new change has none yet,
        # so an old habit like "upload 3" uploads the checked out branch.
        if current and current != base:
            return current
        raise

    def has_change(branch: str) -> bool:
        """Tells whether a branch has the change.

        Args:
            branch: the branch's name.

        Returns:
            True if a commit between the base and the branch has the
            Change-Id.
        """
        return any((change_id_of(repository, commit) or '').startswith(change_id)
                   for commit in commits_between(repository, base, branch))

    if current and current != base and has_change(current):
        return current
    branches = [ref[len('refs/heads/'):] for ref in refs_with_prefix(repository, 'refs/heads/')]
    matches = [branch for branch in branches if branch != base and has_change(branch)]
    if 1 != len(matches):
        raise ChangeError(f'{len(matches)} local branches have the change {reference}, '
                          'check out the one to upload')
    return matches[0]

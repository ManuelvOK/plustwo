# SPDX-License-Identifier: Zlib
"""Stacks: the uploaded commits of a topic and their base branch."""

from dataclasses import dataclass, field
from typing import Any

from plustwo.config.settings import base_branch
from plustwo.config.state import add_repository_state, repository_state_values
from plustwo.git.commits import CHANGE_ID_PATTERN, change_id_of
from plustwo.git.errors import ChangeError
from plustwo.git.notes import read_notes
from plustwo.git.refs import (
    NOTES_REF, PATCH_SET_PREFIX, PLUSTWO_PREFIX, REVIEW_BRANCH_PREFIX, STACK_BASE_PREFIX,
    STACK_PREFIX, commits_between, is_ancestor, refs_with_prefix)
from plustwo.git.repository import Repository

# The state key of every branch a stack was uploaded onto, see base_branches()
USED_BASES_KEY = 'bases.used'


# git log's format for a commit, its parents and its Change-Ids, see
# _log_entries()
_LOG_FORMAT = '--format=%H%x1f%P%x1f%(trailers:key=Change-Id,valueonly,separator=%x1f)%x1e'


@dataclass
class Replacement:
    """What a stack that reopens submitted changes replaces on its base
    branch: it forks below their commits there, like an amend of commits
    Gerrit merged, and holds every change of the base after the fork point,
    see replacement(). A submit writes its changes in place of their old
    commits: the base branch moves to the submitted change, the commits
    above leave it and stay in review, see submit().

    Attributes:
        base: the base branch's short name.
        fork: where the stack forks from the base branch.
        replaced: the base commits after the fork point, oldest first.
        missing: the replaced commits whose Change-Id is not in the stack,
            which the stack has to take in first.
        merges: the replaced commits that are merges, which a stack can't
            hold.
    """
    base: str
    fork: str
    replaced: list[str]
    missing: list[str] = field(default_factory=list)
    merges: list[str] = field(default_factory=list)

    def label(self, is_short: bool = False) -> str:
        """Says what the stack replaces, for display.

        Args:
            is_short: whether to leave out the word changes.

        Returns:
            Like "replaces 3 changes on main", short "replaces 3 on main".
        """
        n_replaced = len(self.replaced)
        noun = '' if is_short else f' change{"" if 1 == n_replaced else "s"}'
        return f'replaces {n_replaced}{noun} on {self.base}'


def topics(repository: Repository) -> list[str]:
    """Lists the topics of the uploaded stacks.

    Args:
        repository: the repository.

    Returns:
        The topics, sorted.
    """
    return sorted(ref[len(STACK_PREFIX):] for ref in refs_with_prefix(repository, STACK_PREFIX))


def stack_ref(topic: str) -> str:
    """Names the ref of an uploaded stack.

    Args:
        topic: the stack's topic.

    Returns:
        The ref's full name.
    """
    return STACK_PREFIX + topic


def stack_bases(repository: Repository) -> dict[str, str]:
    """Reads the recorded base branches of the stacks. Stacks uploaded by
    older versions have none.

    Args:
        repository: the repository.

    Returns:
        Each topic, mapped to its base branch's short name.
    """
    output = repository.git('for-each-ref', '--format=%(refname) %(symref)', STACK_BASE_PREFIX,
                            check=False)
    bases = {}
    for line in filter(None, output.split('\n')):
        ref, _, target = line.partition(' ')
        if target.startswith('refs/heads/'):
            bases[ref[len(STACK_BASE_PREFIX):]] = target[len('refs/heads/'):]
    return bases


def stack_base(repository: Repository, topic: str) -> str:
    """Finds the base branch of a stack.

    Args:
        repository: the repository.
        topic: the stack's topic.

    Returns:
        The branch recorded at its upload, else the setting review.base.
    """
    target = repository.git('symbolic-ref', '--quiet', STACK_BASE_PREFIX + topic, check=False)
    if target.startswith('refs/heads/'):
        return target[len('refs/heads/'):]
    return base_branch(repository)


def set_stack_base(repository: Repository, topic: str, base: str) -> None:
    """Records the base branch of a stack, and that the branch is a base
    branch, see base_branches().

    Args:
        repository: the repository.
        topic: the stack's topic.
        base: the base branch's short name.
    """
    repository.git('symbolic-ref', STACK_BASE_PREFIX + topic, f'refs/heads/{base}')
    add_repository_state(repository, USED_BASES_KEY, base)


def base_branches(repository: Repository) -> list[str]:
    """Lists every base branch in use.

    Args:
        repository: the repository.

    Returns:
        The setting's, the stacks' and every other branch a stack was
        uploaded onto that still exists, sorted. A topic used again on
        another base keeps the earlier base among them, so its submitted
        changes are still found.
    """
    bases = {base_branch(repository), *stack_bases(repository).values()}
    used = set(repository_state_values(repository, USED_BASES_KEY)) - bases
    if used:
        heads = set(repository.git('for-each-ref', '--format=%(refname:short)',
                                   *(f'refs/heads/{base}' for base in sorted(used)),
                                   check=False).split('\n'))
        bases |= used & heads
    return sorted(bases)


def needs_rebase(repository: Repository, topic: str) -> bool:
    """Tells whether a stack's base branch moved on since its last rebase.
    A stack that replaces submitted changes needs none, see replacement().

    Args:
        repository: the repository.
        topic: the stack's topic.

    Returns:
        True if the base branch has commits the stack hasn't.
    """
    return not is_ancestor(repository, stack_base(repository, topic), stack_ref(topic)) \
        and replacement(repository, topic) is None


def _log_entries(repository: Repository, *arguments: str) -> list[tuple[str, list[str], str]]:
    """Lists commits with their parents and Change-Ids.

    Args:
        repository: the repository.
        *arguments: git log's arguments that name the commits.

    Returns:
        (commit, parents, first Change-Id or '') per commit, in git log's
        order.
    """
    entries = []
    output = repository.git('log', _LOG_FORMAT, *arguments, '--', check=False)
    for record in filter(str.strip, output.split('\x1e')):
        commit, parents, *change_ids = record.strip('\n').split('\x1f')
        entries.append((commit, parents.split(), next(filter(None, change_ids), '')))
    return entries


def change_id_on_branch(repository: Repository, change_id: str, branch: str) -> str | None:
    """Finds the newest commit of a branch with a Change-Id trailer.

    Args:
        repository: the repository.
        change_id: the full Change-Id.
        branch: the branch's short name.

    Returns:
        The commit, None if the branch has none.
    """
    if not CHANGE_ID_PATTERN.fullmatch(f'Change-Id: {change_id}'):
        return None
    commit = repository.git('log', '-1', '--format=%H', f'--grep=^Change-Id: {change_id}$',
                            f'refs/heads/{branch}', '--', check=False)
    return commit if commit and change_id_of(repository, commit) == change_id else None


def first_own_commit(repository: Repository, base: str, entries: list[tuple[str, str]],
                     notes: dict[str, dict[str, Any]], latest: dict[str, str]) -> int:
    """Finds where a stack's own commits start among the commits between its
    base branch and its top. After a rewrite of the base branch by hand,
    the old base commits below a stack are no longer on it. They stop the
    stack: the topmost commit without Change-Id, or with one that is on the
    base branch and is not its change's open patch set (an older patch
    set, or one with a submit record). So old submitted commits never
    become part of a stack. A submitted patch set itself stops it wherever
    the base branch is, so a base branch moved back below it doesn't give
    it to the stacks on top, see submitted_below(). A commit of a change
    whose latest patch set is another stops it too, as the old commit a
    submit cut off the base branch below a stack on top of it, see
    submit().

    Args:
        repository: the repository.
        base: the base branch.
        entries: (commit, Change-Id or '') per commit, oldest first.
        notes: the commits' notes, those that have one.
        latest: each Change-Id, mapped to its latest patch set's commit.

    Returns:
        The index of the first own commit, len(entries) for none.
    """
    for index in range(len(entries) - 1, -1, -1):
        commit, change_id = entries[index]
        is_latest = bool(change_id) and latest.get(change_id) == commit
        if change_id in latest and not is_latest:
            return index + 1
        if is_latest and 'submit' not in notes.get(commit, {}):
            continue
        if not change_id or is_latest or change_id_on_branch(repository, change_id, base):
            return index + 1
    return 0


def submitted_below(repository: Repository, commits: list[str]) -> int:
    """Finds how many commits at the bottom of a branch are submitted
    already: up to the topmost one that is its change's latest patch set
    and has a submit record. The same commit means the same history below
    it, so all of those are submitted. They show up above a base branch
    that was moved back, an upload leaves them out.

    Args:
        repository: the repository.
        commits: the commits, oldest first.

    Returns:
        The number of submitted commits at the bottom.
    """
    latest = set(latest_patch_sets(repository).values())
    candidates = [commit for commit in commits if commit in latest]
    if not candidates:
        return 0
    notes = read_notes(repository, candidates)
    return max((index + 1 for index, commit in enumerate(commits)
                if commit in latest and 'submit' in notes.get(commit, {})), default=0)


def latest_patch_sets(repository: Repository) -> dict[str, str]:
    """Reads the latest patch set of every change.

    Args:
        repository: the repository.

    Returns:
        Each Change-Id, mapped to its latest patch set's commit.
    """
    numbers: dict[str, tuple[int, str]] = {}
    for ref, commit in refs_with_prefix(repository, PATCH_SET_PREFIX).items():
        change_id, number = ref[len(PATCH_SET_PREFIX):].rsplit('/', 1)
        if change_id not in numbers or int(number) > numbers[change_id][0]:
            numbers[change_id] = (int(number), commit)
    return {change_id: commit for change_id, (_, commit) in numbers.items()}


def stack_commits(repository: Repository, topic: str, top: str | None = None) -> list[str]:
    """Lists the commits of an uploaded stack that are not on its base
    branch, its own ones, see first_own_commit().

    Args:
        repository: the repository.
        topic: the stack's topic.
        top: the stack's top, None for its ref.

    Returns:
        The commits, oldest first.
    """
    base = stack_base(repository, topic)
    entries = [(commit, change_id) for commit, _, change_id in _log_entries(
        repository, '--reverse', f'refs/heads/{base}..{top or stack_ref(topic)}')]
    if not entries:
        return []
    notes = read_notes(repository, [commit for commit, _ in entries])
    start = first_own_commit(repository, base, entries, notes, latest_patch_sets(repository))
    return [commit for commit, _ in entries[start:]]


def replacement(repository: Repository, topic: str) -> Replacement | None:
    """Finds what a stack replaces on its base branch, if it reopens
    submitted changes: its own commits start at the fork point (the merge
    base with the base branch), which is below the tip, and a base commit
    after it has a Change-Id of the stack. It replaces all base commits
    after the fork point, an upload took them into the stack, see
    reopened_tail().

    Args:
        repository: the repository.
        topic: the stack's topic.

    Returns:
        The replacement, None for a stack that replaces nothing.
    """
    base = stack_base(repository, topic)
    top = stack_ref(topic)
    tip = repository.git('rev-parse', '--verify', '--quiet', f'refs/heads/{base}', check=False)
    fork = repository.git('merge-base', tip, top, check=False) if tip else ''
    if not fork or fork == tip:
        return None
    own = stack_commits(repository, topic)
    if not own or repository.git('rev-parse', f'{own[0]}^', check=False) != fork:
        return None
    stack = {change_id_of(repository, commit) for commit in own}
    on_base = _log_entries(repository, '--reverse', f'{fork}..{tip}')
    if not any(change_id in stack for _, _, change_id in on_base):
        return None
    return Replacement(
        base, fork, [commit for commit, _, _ in on_base],
        [commit for commit, _, change_id in on_base if change_id not in stack],
        [commit for commit, parents, _ in on_base if len(parents) > 1])


def reopened_tail(repository: Repository, base: str, tip: str, change_ids: list[str]
                  ) -> list[str]:
    """Finds what an upload that reopens submitted changes has to take into
    its stack besides its own commits: the commits of the base branch above
    the last one it reopens. A reopened commit takes everything above it on
    the base back into review.

    Args:
        repository: the repository.
        base: the base branch's short name.
        tip: the commit uploaded.
        change_ids: the Change-Ids of the uploaded commits.

    Returns:
        The base commits above the last reopened one, oldest first. Empty
        when the upload reopens nothing: it forks from the base's tip, or
        no base commit after the fork point has one of its Change-Ids.

    Raises:
        ChangeError: a base commit after the fork point, below a reopened
            one, isn't in the upload, or one is a merge.
    """
    base_tip = repository.git('rev-parse', f'refs/heads/{base}')
    fork = repository.git('merge-base', base_tip, tip, check=False)
    if not fork or fork == base_tip:
        return []
    on_base = _log_entries(repository, '--reverse', f'{fork}..{base_tip}')
    uploaded = set(change_ids)
    last = max((index for index, (_, _, change_id) in enumerate(on_base)
                if change_id in uploaded), default=None)
    if last is None:
        return []
    for commit, parents, change_id in on_base:
        if len(parents) > 1:
            raise ChangeError(f'{_name(repository, commit)} on {base} is a merge, a stack '
                              'cannot reopen it')
    below = [commit for commit, _, change_id in on_base[:last] if change_id not in uploaded]
    if below:
        raise ChangeError(f'{_name(repository, below[0])} on {base} is below a reopened '
                          'change, the upload has to contain it')
    return [commit for commit, _, _ in on_base[last + 1:]]


def reopen_base(repository: Repository, tip: str) -> str | None:
    """Finds the base branch a branch reopens submitted changes on: the one
    of the submit record of its oldest commit that is a new version of a
    submitted change, like the upload takes the record's topic. Looks at
    the commits above the setting review.base.

    Args:
        repository: the repository.
        tip: the branch's top.

    Returns:
        The base branch, None if the branch reopens no submitted change or
        the branch of the record is gone.
    """
    latest = latest_patch_sets(repository)
    candidates = [(commit, latest[change_id]) for commit, _, change_id in _log_entries(
        repository, '--reverse', f'refs/heads/{base_branch(repository)}..{tip}')
                  if change_id in latest and latest[change_id] != commit]
    notes = read_notes(repository, [submitted for _, submitted in candidates])
    for _, submitted in candidates:
        base = str((notes.get(submitted, {}).get('submit') or {}).get('base') or '')
        if base and repository.git('rev-parse', '--verify', '--quiet', f'refs/heads/{base}',
                                   check=False):
            return base
    return None


def _name(repository: Repository, commit: str) -> str:
    """Names a commit for a message.

    Args:
        repository: the repository.
        commit: the commit.

    Returns:
        Like "1a2b3c4d Add a".
    """
    return repository.git('log', '-1', '--format=%h %s', '--abbrev=8', commit)


def topic_of_branch(branch: str) -> str:
    """Finds the topic a local branch uploads to.

    Args:
        branch: the branch's short name.

    Returns:
        The branch's name, without a leading review/ (the branch names of
        older versions).
    """
    return branch[len(REVIEW_BRANCH_PREFIX):] if branch.startswith(REVIEW_BRANCH_PREFIX) else branch


def stack_version(repository: Repository) -> str:
    """Reads all refs a review depends on. They change with every upload,
    rebase, submit and note write, so a viewer knows when to reload.

    Args:
        repository: the repository.

    Returns:
        A line per ref, its name and object name.
    """
    # The stacks' base branches are in it too, by their refs in
    # refs/plustwo/bases/.
    return repository.git('for-each-ref', '--format=%(refname) %(objectname)',
                          f'refs/heads/{base_branch(repository)}', NOTES_REF, PLUSTWO_PREFIX,
                          check=False)


def worktrees_with(repository: Repository, branch: str) -> list[str]:
    """Finds the worktrees that have a branch checked out.

    Args:
        repository: the repository.
        branch: the branch's short name.

    Returns:
        The worktrees' paths.
    """
    output = repository.git('worktree', 'list', '--porcelain')
    paths: list[str] = []
    path = ''
    for line in output.split('\n'):
        if line.startswith('worktree '):
            path = line[len('worktree '):]
        elif f'branch refs/heads/{branch}' == line:
            paths.append(path)
    return paths

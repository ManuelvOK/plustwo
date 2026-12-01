# SPDX-License-Identifier: Zlib
"""Moving a stack to another base branch, like Gerrit's Move Change."""

from plustwo.git.errors import ChangeError
from plustwo.git.lock import review_lock
from plustwo.git.repository import Repository
from plustwo.review.stacks import set_stack_base, stack_base, stack_commits, stack_ref


def move_stack(repository: Repository, topic: str, base: str) -> str:
    """Gives a stack another base branch, without an upload, like Gerrit's
    Move Change. The stack keeps its commits, so it may need a rebase
    onto the new base afterwards. Moving every stack off a base branch
    first lets that branch be reset freely.

    Args:
        repository: the repository.
        topic: the stack's topic.
        base: the new base branch's short name.

    Returns:
        The old base branch.

    Raises:
        ChangeError: no such stack or branch, the stack is on that base
            already, or the new base would give the stack other commits:
            it lacks commits of the old base below the stack, which would
            become the stack's own.
    """
    with review_lock(repository):
        if not repository.git('rev-parse', '--verify', '--quiet', stack_ref(topic),
                              check=False):
            raise ChangeError(f'there is no stack {topic}')
        if not repository.git('rev-parse', '--verify', '--quiet', f'refs/heads/{base}',
                              check=False):
            raise ChangeError(f'there is no branch {base}')
        old = stack_base(repository, topic)
        if old == base:
            raise ChangeError(f'{topic} is on {base} already')
        own = stack_commits(repository, topic)
        set_stack_base(repository, topic, base)
        if stack_commits(repository, topic) != own:
            set_stack_base(repository, topic, old)
            raise ChangeError(f'{base} lacks commits of {old} below the stack {topic}, which '
                              f'would become its own. Rebase the branch onto {base} and upload '
                              f'it with --base {base}.')
        return old

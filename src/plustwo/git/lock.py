# SPDX-License-Identifier: Zlib
"""The lock every write of a review note holds."""

import contextlib
import fcntl
import threading
from collections.abc import Iterator

from plustwo.git.repository import Repository


# The locks this thread holds: each lock file's path, mapped to how deep
_held = threading.local()


@contextlib.contextmanager
def review_lock(repository: Repository) -> Iterator[None]:
    """Lets only one process change review notes at a time.

    The terminal user interface and the author's commands both read, change
    and write notes. Without the lock, one of two writes at the same moment
    would get lost. A thread that holds it already gets it again at once,
    as a migration on first use while a write runs, see ensure_layout().

    Args:
        repository: the repository.

    Yields:
        Nothing. The lock is held while the with block runs.
    """
    path = repository.common_path('git-change.lock')
    depths: dict[str, int] = _held.__dict__.setdefault('depths', {})
    if depths.get(str(path)):
        depths[str(path)] += 1
        try:
            yield
        finally:
            depths[str(path)] -= 1
        return
    with open(path, 'w') as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        depths[str(path)] = 1
        try:
            yield
        finally:
            depths[str(path)] = 0
            fcntl.flock(lock_file, fcntl.LOCK_UN)

# SPDX-License-Identifier: Zlib
"""Whether plustwo's own code changed since this process started: a
running interface keeps the code it was started with, an update of the
checkout reaches it only after a restart."""

from pathlib import Path

# The package directory, whose files are plustwo's code and page
_PACKAGE = Path(__file__).parent

# What the interfaces say and the refused actions give as their reason
OUTDATED_TEXT = 'plustwo was updated since this interface started, restart it'


def _stamp() -> tuple[int, int]:
    """Reads the state of the package's files.

    Returns:
        (number of files, newest modification time in nanoseconds). A
        checkout or install of other code changes it.
    """
    count, newest = 0, 0
    for path in _PACKAGE.rglob('*'):
        if path.suffix in ('.py', '.js', '.html', '.css'):
            try:
                newest = max(newest, path.stat().st_mtime_ns)
            except OSError:
                continue
            count += 1
    return count, newest


# The state at the start of the process
_STARTED = _stamp()


def is_outdated() -> bool:
    """Tells whether plustwo's code changed since this process started.

    Returns:
        True if a file of the package was changed, added or removed.
    """
    return _STARTED != _stamp()

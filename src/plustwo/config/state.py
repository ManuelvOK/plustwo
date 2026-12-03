# SPDX-License-Identifier: Zlib
"""State files in git config syntax, below $XDG_STATE_HOME/plustwo.

State is what plustwo remembers, as opposed to what the user configures:
the registered repositories, the dashboard's sections, the diff's
follow-latest switch, when watch last reported.
"""

import os
import re
from pathlib import Path

from plustwo.git.repository import Repository, run_git

from plustwo.config.settings import config_entries, config_values


def state_path(name: str) -> Path:
    """Finds a state file.

    Args:
        name: the file's name, like repos or dashboard.

    Returns:
        The file's path, which need not exist.
    """
    home = os.environ.get('XDG_STATE_HOME') or str(Path.home() / '.local' / 'state')
    return Path(home) / 'plustwo' / name


def state_values(name: str, key: str) -> list[str]:
    """Reads all values of a key in a state file.

    Args:
        name: the file's name, see state_path().
        key: the key.

    Returns:
        The values that aren't empty, in the file's order.
    """
    return [value for value in config_values(state_path(name), key) if value]


def state_entries_matching(name: str, pattern: str) -> list[tuple[str, str]]:
    """Reads the entries of a state file whose keys match a pattern.

    Args:
        name: the file's name, see state_path().
        pattern: a regular expression, searched in each key.

    Returns:
        (key, value) pairs in the file's order.
    """
    return [(key, value) for key, value in config_entries(state_path(name))
            if re.search(pattern, key)]


def set_state(name: str, key: str, value: str | None, do_add: bool = False) -> None:
    """Changes a key of a state file.

    Args:
        name: the file's name, see state_path().
        key: the key.
        value: the new value, None to remove all of the key's values.
        do_add: whether to add the value to the key's values instead of
            replacing them.
    """
    path = state_path(name)
    if value is None:
        if path.exists():
            run_git('config', '--file', str(path), '--unset-all', key, check=False)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    run_git('config', '--file', str(path), *(['--add'] if do_add else []), key, value)


def repository_state(repository: Repository, key: str) -> str | None:
    """Reads a key of a repository's own state file, .git/plustwo/state,
    which holds what plustwo remembers per repository, like the migrations
    that ran, see ensure_layout(). Cheap, the file is read once per change.

    Args:
        repository: the repository.
        key: the key.

    Returns:
        The last value, None if the key has none.
    """
    values = config_values(repository.config_file.with_name('state'), key)
    return values[-1] if values else None


def set_repository_state(repository: Repository, key: str, value: str) -> None:
    """Changes a key of a repository's own state file, see
    repository_state().

    Args:
        repository: the repository.
        key: the key.
        value: the new value.
    """
    path = repository.config_file.with_name('state')
    path.parent.mkdir(parents=True, exist_ok=True)
    run_git('config', '--file', str(path), key, value)


def repository_state_values(repository: Repository, key: str) -> list[str]:
    """Reads every value of a key of a repository's own state file, see
    repository_state().

    Args:
        repository: the repository.
        key: the key.

    Returns:
        The values, in the file's order.
    """
    return config_values(repository.config_file.with_name('state'), key)


def add_repository_state(repository: Repository, key: str, value: str) -> None:
    """Adds a value to a key of a repository's own state file that holds
    several, see repository_state(). A value it has already is not added
    again.

    Args:
        repository: the repository.
        key: the key.
        value: the value.
    """
    if value in repository_state_values(repository, key):
        return
    path = repository.config_file.with_name('state')
    path.parent.mkdir(parents=True, exist_ok=True)
    run_git('config', '--file', str(path), '--add', key, value)

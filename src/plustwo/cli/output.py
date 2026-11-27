# SPDX-License-Identifier: Zlib
"""Printing changes and threads."""

import argparse

from plustwo.author.inbox import patch_set_note, ported_threads
from plustwo.config.view_state import SECTION_TITLES, folded_sections
from plustwo.git.errors import ChangeError
from plustwo.model.vote import CODE_REVIEW, VERIFIED
from plustwo.paths import GUIDE
from plustwo.review.changes import all_changes, find_change_anywhere
from plustwo.review.dashboard import dashboard
from plustwo.review.labels import comment_counts, message_text, vote_label
from plustwo.review.stacks import replacement


def print_overview(arguments: argparse.Namespace) -> None:
    """Prints the dashboard like Gerrit's: the sections with their changes,
    the repository as a column. Empty sections say so.

    Args:
        arguments: the command line, with list.
    """
    changes = all_changes(arguments.list, with_submitted=True)
    folded = folded_sections()
    # What the stacks that bring back submitted changes replace
    replacing = {}
    for stack in {(change.repository, change.topic) for change in changes
                  if not change.is_submitted}:
        rewrite = replacement(*stack)
        if rewrite is not None:
            replacing[stack] = f'  {rewrite.label()}'

    for section, rows in dashboard(changes):
        is_folded = section in folded
        print(f'{SECTION_TITLES[section]} ({len(rows)})' + (' [folded]' if is_folded else ''))
        if is_folded:
            continue
        if not rows:
            print('     (none)')
        for number, change in rows:
            # Numbers count the changes in review, submitted ones go by
            # their Change-Id.
            shown_number = '' if change.is_submitted else number
            print(f'{shown_number:>4}  {change.short_id()}  {change.repository_name:<12.12} '
                  f'{change.topic:<14.14} {"→ " + change.base:<12.12} {change.subject:<40.40}  '
                  f'{vote_label(change, CODE_REVIEW):>2} {vote_label(change, VERIFIED):>2}  '
                  f'{"" if change.is_submitted else change.turn():<11}  '
                  f'{comment_counts(change)}'
                  f'{replacing.get((change.repository, change.topic), "")}')


def print_comments(arguments: argparse.Namespace) -> None:
    """Prints the votes and threads of a change, also of a submitted one.
    A thread of an older patch set says where its line is now. With
    --ported only the threads that aren't at their exact old place, with
    the old and the new lines around them, except for plain moves, which
    get only a head line, see ported_threads().

    Args:
        arguments: the command line, with change and ported.

    Raises:
        ChangeError: no change fits.
    """
    change = find_change_anywhere(arguments.change)
    if arguments.ported:
        print('\n'.join(ported_threads(change)) or 'No thread moved.')
        return
    print(f'{change.short_id()} ({change.state()}): {change.subject}')
    if change.needs_verified:
        print('Needs Verified+1.')
    for vote in change.votes:
        older_note = '' if vote.patch_set == change.latest_patch_set() else ' (older patch set)'
        copied_note = f', copied from PS{vote.copied_from}' if vote.copied_from else ''
        print(f'{vote.label}{vote.value:+d} by {vote.by} on PS{vote.patch_set}'
              f'{copied_note}{older_note}')
        for line in filter(None, vote.message.split('\n')):
            print(f'  {line}')
    if not change.comments:
        print('No comments.')
    for comment in change.comments:
        note = patch_set_note(change, comment).strip() or f'(PS{comment.patch_set})'
        print(f'\n#{comment.number} [{comment.status}] {comment.place_label()} {note}')
        for message in comment.messages:
            draft_note = ' (draft)' if not message.sent else ''
            print(f'  {message.author}{draft_note}: {message_text(message)}')


def guide_text() -> str:
    """Reads the guide for agents working as the author.

    Returns:
        The text of AGENTS.md next to the launcher (links resolved).

    Raises:
        ChangeError: the guide can't be read.
    """
    try:
        return GUIDE.read_text()
    except OSError as error:
        raise ChangeError(f'cannot read the guide: {error}') from error

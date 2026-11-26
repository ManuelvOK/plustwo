# Issues

Issues are GitHub issues of this repository, see "Reporting issues" in
README.md.

## Unordered

### A worktree of a registered repository is listed as a second repository

Run inside a git worktree of a registered repository, `plustwo list` shows
every stack twice: once under the registered name and once under the
worktree directory's name. `plustwo comment <Change-Id> ...` in such a
worktree fails with `"<Change-Id>" fits several changes, give more of
the Change-Id`, also with the full Change-Id. In the main worktree both
work.

Cause: `review_repositories()` in `src/plustwo/config/registry.py` adds
the working directory's repository when it is not among the registered
ones. `Repository.__eq__()` and `__hash__()` in
`src/plustwo/git/repository.py` compare the working directory path, so a
worktree never matches its registered repository. Since settings and
state are shared by all worktrees (60a1c5a), the extra entry shows the
same stacks again, and every Change-Id is found twice.

Seen in claudel4 on 2026-12-01 in the worktrees wt-msgs and wt-perf.

Reproduce:

1. `plustwo init` and `plustwo register` in a repository, then
   `git worktree add ../wt -b topic`.
2. In `../wt`, commit a change and run `plustwo upload`.
3. In `../wt`, run `plustwo list`: the change is listed twice.

### pull after a submit that rewrote the base takes the old base commits as local

After a submit of a stack that reopened submitted changes, the base
branch is rewritten in place and plustwo rebases the other stacks on that
base. `plustwo pull` in the branch of such a stack then tries to move the
old base commits along with the stack's own commits and stops with
`conflict while moving 15 local commit(s) onto spec-splits`, although
the branch has no commit beyond its uploaded stack.

Cause: `pull()` in `src/plustwo/review/pull.py` takes `local` from
`commits_between(base, 'HEAD')`. After the rewrite, the old base commits
below the branch are no longer on the base, so they are in `local`. The
first of them is no patch set, so `uploaded` stays empty and every commit
counts as newer. `first_own_commit()` in `src/plustwo/review/stacks.py`
already skips such old base commits for stacks; `pull()` doesn't use it.

Seen in claudel4 on 2026-12-01: submit of the commit-msgs stack (14
reopened changes on `spec`), then `plustwo pull` in the branch
spec-splits. Setting the branch to the rebased stack ref
(`git reset --keep refs/plustwo/stacks/<topic>`) worked; `git range-diff`
showed the same patches.

Reproduce:

1. Submit changes onto `main`, then reopen them in a stack with new
   commit messages (branch from below them, cherry-pick, amend, upload).
2. Upload a second stack on `main` from another branch.
3. Submit the reopened stack from its top.
4. In the second stack's branch, run `plustwo pull`: it reports a
   conflict instead of moving the branch to the rebased stack.

### A topic used on a second base loses the submitted changes of the first

A topic has one base (`refs/plustwo/bases/<topic>`), but an upload with
`--topic T --base B` accepts a topic that already has submitted changes
on another base. Afterwards the earlier changes are gone: right after
its submit, `plustwo show <Change-Id>` prints `(Submitted): spec
change`. After a second stack with the same topic is submitted onto
another base, it prints `no change with a Change-Id starting with ...`
and `plustwo list` no longer lists it.

Seen in claudel4 on 2026-12-02 in another form: the topic commit-msgs
had 14 changes submitted onto `spec` and 5 onto `bid-perf`. After
reopening one of the `bid-perf` changes, `plustwo list` showed
"replaces 5 changes on bid-perf" on all 14 `spec` rows. That form is not
reproduced here.

Proposal: drop the topic as the identity of a stack. A stack is a chain
of commits on one base branch, like a Gerrit relation chain: its base
and its Change-Ids identify it. A free label can stay for display. If
topics stay, a topic belongs to one base, and an upload refuses to reuse
it on another base.

Reproduce (plustwo 95ec9af; script `repro.sh` below):

1. Submit a change with `--topic T` onto branch `spec`.
2. Submit two changes with `--topic T` onto branch `feat`.
3. `plustwo show` on the `spec` change: no change found.

### A reopen upload doesn't go to the base the change was submitted onto

The upload of a branch that reopens a submitted change takes the topic
of the submit record, but not its base: it uses `review.base`. So it
does not find the change on the base, takes nothing along, and the stack
goes to the wrong base. Only `plustwo upload --base <base>` moves it
and takes the commits above along.

Seen in claudel4 on 2026-12-02: the reopen of a change submitted onto
`bid-perf` went to `spec` (the review base) until `--base bid-perf`.

Proposal: a reopen takes the base of the submit record, like its topic.

Reproduce (script `repro.sh` below):

1. Submit two changes onto branch `feat`.
2. Branch from below them, cherry-pick the first, amend, `plustwo
   upload`: it prints `patch set 2, rework`, the stack is on `main`
   without the second change.
3. `plustwo upload --base feat` prints `T: moved from main to feat` and
   takes the second change along.

### Commits a reopen takes along are not on the uploaded branch

An upload that reopens a change replays the base commits above it on
top of the uploaded branch (`_take_in()` in
`src/plustwo/review/upload.py`), but only into
`refs/plustwo/stacks/<topic>`. The branch keeps its own commits only. A
build or test of the branch tests another tree than the one under
review.

Proposal: the upload moves the branch to the stack tip (`reset --keep`
when it is checked out, else `update-ref`), or prints the command.

Reproduce (script `repro.sh` below): after the upload with `--base
feat`, `git log fix` shows one commit above the base,
`git log refs/plustwo/stacks/T` two.

### Script for the three issues above

```sh
#!/bin/bash
set -euo pipefail
dir=$(mktemp -d); cd "$dir"
git init -q -b main r; cd r
git config user.name t; git config user.email t@t
plustwo init >/dev/null
c() { echo "$2" > "$1"; git add "$1"; git commit -q -m "$3"; }
cid() { git log -1 --format='%(trailers:key=Change-Id,valueonly)' "$1" | tr -d '\n' | cut -c1-8; }
ok() { PLUSTWO_USER=reviewer plustwo vote "$1" Code-Review 2 >/dev/null; }
c a.txt a "base"
git branch spec; git branch feat
# topic T: one change submitted onto spec
git switch -q -c s1 spec; c s.txt s "spec change"
plustwo upload --topic T --base spec >/dev/null
ok "$(cid s1)"; PLUSTWO_USER=reviewer plustwo submit "$(cid s1)"
plustwo show "$(cid s1)" | head -1
# topic T again: two changes submitted onto feat
git switch -q -c f1 feat; c f.txt f1 "feat one"; c g.txt g "feat two"
plustwo upload --topic T --base feat >/dev/null
ok "$(cid f1~1)"; ok "$(cid f1)"; PLUSTWO_USER=reviewer plustwo submit "$(cid f1)"
plustwo show "$(cid s1)" | head -1 || true
# reopen "feat one": branch below it, pick, amend, upload
git switch -q -c fix feat~2
git cherry-pick feat~1 >/dev/null
echo f1b > f.txt; git commit -q -a --amend --no-edit
plustwo upload
plustwo upload --base feat
git log --oneline fix
git log --oneline refs/plustwo/stacks/T
```

It registers the scratch repository as `r`: `plustwo unregister r`
afterwards.

### A note copied by a rebase onto a commit with a note loses the change's data

`plustwo init` sets `notes.rewriteRef=refs/notes/review`
(`src/plustwo/review/setup.py`), with git's default
`notes.rewriteMode=concatenate`. If a rewritten commit already has a
review note, the copy appends a second JSON document to it. plustwo
then reads the note as empty: `plustwo show` prints `No comments.` and
the next write (a vote) stores the empty state. Threads, `uploads` and
`uploaders` of the change are gone from the current note, the old data
stays only in the notes history.

Seen in claudel4 on 2026-12-02: during `git rebase -i` with `edit` on a
change, the amended commit was uploaded before `git rebase --continue`.
`--continue` then copied the old patch set's note onto the uploaded one
(`Notes added by 'git notes copy'`). The reviewer's unresolved thread
disappeared, the next vote wrote the note without it.

Proposal: set `notes.rewriteMode=overwrite` next to `notes.rewriteRef`,
or read concatenated documents and merge them. In any case, refuse to
write over a note that cannot be parsed instead of treating it as empty.

Reproduce:

1. In a repository with `plustwo init`, upload a stack of two commits
   and add a comment on the first change.
2. `git rebase -i` with `edit` on the first commit, `git commit --amend`
   with a new message, `plustwo upload`.
3. `git rebase --continue`.
4. `plustwo show` on the first change: `No comments.`, and
   `git notes --ref review show <commit>` holds two JSON documents.

Not reproduced in a scratch repository, the steps follow the notes
history.

### A running TUI keeps working with the code it was started with

After the plustwo checkout is updated, a TUI that was started before
keeps running the old code. Its actions follow the old rules without any
hint. Seen in claudel4 on 2026-12-02: a TUI started at 14:44 submitted a
reopened stack at 16:32 after the update to 95ec9af at 15:53. The submit
replayed the 4 base commits above it ("submit ... in place, replaces 1,
replays 4" in the base's reflog), which 95ec9af no longer does.

Proposal: the TUI notes the commit (or the mtime of its source files)
at start and shows a hint like "plustwo was updated, restart" when it
changes. It could refuse submits until restarted.

Reproduce:

1. Start `plustwo` (TUI) in a repository.
2. In the plustwo checkout, check out a commit that changes submit or
   upload behaviour.
3. Submit from the running TUI: it acts with the old behaviour and
   shows nothing.

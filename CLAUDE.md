# plustwo

`plustwo` (also `git change`), a Gerrit-like local review tool. See
README.md for what it does, the docstring of `src/plustwo/cli/main.py` for
every command and docs/architecture.md for the layers of the code.

## Files

| File                    | Content                                                        |
|-------------------------|----------------------------------------------------------------|
| `plustwo`               | launcher: finds `src/` through its real path, runs the CLI     |
| `git-change`            | link to `plustwo`, the old name, which older hooks call        |
| `src/plustwo/`          | the package (Python, no dependencies), a sub-package per layer |
| `src/plustwo/web/page/` | the page: index.html, app.js, style.css, no build step         |
| `docs/architecture.md`  | the layers, what each may use, the rules of the layout         |
| `tools/check_layers.py` | checks the imports against the layer table, in `make check`    |
| `tools/check_style.py`  | checks comments, line lengths and docstrings, in `make check`  |
| `AGENTS.md`             | guide for agents as authors, printed by `plustwo guide`        |
| `tests/`                | `make test`: diff rows, flows, settings, web, edits by hand    |
| `TESTING.md`            | manual walkthrough for the user, in a throwaway repository     |
| `LICENSE`               | zlib, SPDX line (`Zlib`) in every source file                  |
| `Makefile`              | `check`, `test`, `install`, `link`, `uninstall`                |

## Design rules

- All review logic lives in plain functions in the layers below the
  interfaces (`review` and down, see docs/architecture.md). The command
  line, the curses interface and the web interface are thin frontends
  that call them. Imports point downwards only. Never put logic into
  argparse handlers, curses code, HTTP handlers or the page's JavaScript.
- There is no global current repository. A function that acts on one
  takes a `Repository` (git/repository.py) as its first parameter, a
  function that takes a `Change` uses `change.repository`. The frontends
  create the objects, see docs/architecture.md.
- The web server binds to 127.0.0.1 and requires its random token on
  every API request and checks Host and Origin, because any page in the
  browser could otherwise send requests to it.
- Gerrit compatibility is a goal: the `Change-Id:` trailer, patch set refs,
  label names and vote rules follow Gerrit, so commits can go to a real
  Gerrit later. Check how Gerrit does something before inventing a variant.
- The state of a change comes from git, not from a flag: New (no patch set),
  In-Review (has one, in an open stack), Submitted (in no open stack, and a
  commit with its `Change-Id:` trailer is on a base branch, then in the
  dashboard's Recently submitted for `review.submitted-days`, default 28).
  Found by the trailer, not by ancestry, so a rebase of the base branch
  after the submit keeps it Submitted. It still takes comments and answers
  (from a later Gerrit review), but no votes and no submit.
- Every write of a review note holds `.git/git-change.lock`, because the
  interface and the author write at the same time.
- A running interface keeps the code it was started with. `source.py`
  notices an update of the package's files: the TUI and the web page say
  so, submit and rebase refuse until a restart.
- The commit-msg hook calls `plustwo` through PATH, else `git-change`, so
  an install location can change without breaking repositories. Hooks
  from before the rename call `git-change`, so that name must stay.

## Data

- `refs/plustwo/stacks/<topic>`: the uploaded stacks, the "server". The
  reviewer's actions change only these refs and the base branch, never a
  local branch or checkout. `plustwo pull` brings them to the author.
  A stack's own commits stop at the topmost commit below it without
  Change-Id, or whose Change-Id is on the base and that is not its
  change's open patch set (`first_own_commit()`), or that is a submitted
  patch set (latest, with a submit record) wherever the base is. So old
  commits left below a stack by a rewrite of the base, or above a base
  moved back, never join it. upload leaves those out too
  (`submitted_below()`).
- Reopening (the work with a real Gerrit: plustwo submits onto a feature
  branch, the user pushes it to Gerrit, its comments come back): an
  upload with a Change-Id that is on the base after the upload's fork
  point reopens that commit and everything above it on the base
  (`reopened_tail()`). The base commits above its last reopened one that
  it doesn't have are replayed on top (`_take_in()` in
  review/upload.py), each in its newest version (an open stack's), an
  open stack that gets a change this way comes along whole (a reopen
  below an open stack grows it downwards). Base commits between the fork
  point and a reopened one must be in the upload, a commit that doesn't
  apply refuses the upload. Trivial rebases keep their votes. Such a
  stack replaces all base commits after its fork point (`replacement()`
  in review/stacks.py), shows "replaces N changes on <base>" and a grey
  S on changes whose old commit is on the base, never "needs rebase",
  `rebase` refuses it. submit writes it in place by moving the base to
  the submitted change: `reset --keep` (checked out here) or
  `update-ref` from the checked tip, with a reflog message. The commits
  above it leave the base and their changes stay in review (cut back,
  the user's choice for simplicity, `leaving_base()`). Other stacks that
  forked from a replaced commit move onto its new counterpart (new patch
  sets), those whose commit below left the base get a rebase request.
  Nothing is replayed at submit. A commit of a change whose latest patch
  set is another stops a stack (`first_own_commit()`). upload of such a
  stack takes the topic of the submit record as its default.
- `refs/plustwo/bases/<topic>`: the base branch of a stack, a symbolic
  ref to `refs/heads/<base>`, like Gerrit's target branch. upload keeps
  a stack's recorded base, a new stack takes `--base`, else the base of
  the stack it grows, else `review.base` (`upload_base()`). Only
  `upload --base` and `move-stack TOPIC BASE` (like Gerrit's Move Change,
  refuses a base that would add commits to the stack) move it.
  Listing, rebase checks, rebase and submit use it, stacks without one
  the setting. It stays after a submit, so `show` finds submitted
  changes on it. Delete it with `git symbolic-ref --delete`, never
  `update-ref -d` (that deletes the branch).
- `refs/plustwo/patchsets/<Change-Id>/<n>`: the patch sets. A submitted
  change whose commit on the base is no patch set (an amend or rebase of
  the base) gets it as the next one with the latest note, like Gerrit
  does for a direct push, when it is looked up.
- Older repositories (`refs/patchsets/`, local `review/*` branches) are
  migrated on first use, `plustwo init` removes the old patch set refs.
  Migrations of the notes run once per repository (`ensure_layout()`),
  `layout.version` in `.git/plustwo/state` (git config syntax, the
  repository's own state, not a setting) says how far: 1 wrote the missing
  `submit` records of changes older versions submitted (time of the base
  commit, topic ''), 2 set `notes.rewriteMode=ignore` and filled
  `bases.used`. `bases.used` in the same file lists every branch a stack
  was uploaded onto (`base_branches()`), so a topic used again on another
  base doesn't hide the changes submitted onto the first.
- `refs/notes/review`: one JSON note per commit with comment threads and
  votes. The latest patch set's note is the review, upload copies it to
  the next one. `rebase_requested` marks a stack the author has to rebase. A message's `unresolved` (true, false or null) sets its thread's
  state, like in Gerrit. Older notes (a `status` per thread, `requests`)
  are converted when read. Threads have a stable `id` and numbers that
  never change. `moves` (patch set, place, side, by, time) are moves by hand:
  from a move's patch set on, the thread is ported from it, older patch
  sets keep the place it was written on (`Comment.anchored()`). A draft
  thread just changes its place. Messages and votes carry a `time`, `uploads` the patch
  sets' upload times: whose turn it is follows from them. `found` lists the
  patch sets made from a commit found on the base (no upload by the author),
  they don't count as the author's action, their uploader is the base
  commit's committer. `uploaders` names each patch set's uploader, the
  first one's is the owner (`Change.owner()`, like Gerrit), which decides
  whose change it is. `reviewed` and `approved` (private
  marks, `approved` also sets `reviewed`) map
  files to a hash of their own diff. `/PATCHSET_LEVEL` threads are
  messages on the whole change. `submit` (time, topic, base) is written
  on the submitted patch sets, so a restarted `watch` finds submits it
  missed. `plustwo init` sets `notes.rewriteRef`, so notes follow amends
  and rebases, and `notes.rewriteMode=ignore`, so a copy never joins a
  commit's own note (concatenate made two JSON objects of it).
- State (not settings): registered repositories and lists
  (`$XDG_STATE_HOME/plustwo/repos`), the dashboard's section order and
  folding (`.../dashboard`), the diff's follow-latest switch
  (`.../view`) and when each user's `watch` last reported something
  (`.../watch`, `watch.<user>[ <topic>].time`), git config syntax. `make test` points
  XDG_STATE_HOME into `.test/`, tests never touch the real state.
- Settings: own files in git config syntax, read with `git config --file`:
  `~/.config/plustwo/config` (user) and `.git/plustwo/config` (repository,
  wins). `review.base` is the base branch of new stacks, default main.
  The old git config `change.base` is still read, `plustwo init` moves
  it. Never put settings into git's own config (the user's wish).

## Checking changes

- `make check` compiles and checks the imports against the layer table
  (`tools/check_layers.py`). pylint crashes on Python 3.14 (astroid on
  `import curses`), and pyflakes/flake8 are not installed.
- `make test` checks the diff rows the interface draws: against git (every
  line once, in order, the changed ones exactly git's edits) and delta (same
  lines per side). `TEST_REPOS=a:b` adds the history of other repositories,
  which are only read.
- Test in a scratch repository in the session scratchpad, never in a real
  one under review.
- The interface is tested without opening windows: run it in a detached
  tmux session (`tmux new-session -d -x 130 -y 24 "... plustwo"`), drive
  it with `send-keys`, read it with `capture-pane -p` (`-e` for colours).
  Replace the editor with a script that writes fixed text (`VISUAL=...`).
- Mouse input: X10 sequences sent with `send-keys -l`, built with Python.
  SGR sequences are not recognised in tmux and arrive as Esc, and zsh's
  `printf %b` mangles octal escapes.

# Handoff to milestone 11

Written 2026-12-12, after milestone 10. Read `CLAUDE.md` first (rules), then this. Replace this file
with the next handoff when milestone 11 ends.

## Where things stand

- Milestones 1–9 are pushed with CI green. Milestone 10: confirm with `git status` and
  `gh run list --limit 1` that it is committed and CI is green on all platforms. It adds child
  processes, locks and process-tree kills that have only run on Windows.
- Works today: `orch queue add` / `/task` / `/phase`, `orch serve` running the queue with slots,
  usage-limit pause and auto-resume, account fallback on your yes. `orch bot` is gone.

## Milestone 11 scope (spec §15)

README (Windows setup: Git Bash, long paths, Defender exclusion, boot task, Telegram bot setup,
account logins), `orch init` templates, examples.

Already there: the README has the accounts, service, Telegram and boot-task sections; check them
against what a new user needs. `orch init` is a stub in `cli.py`.

## Open for the user (don't decide alone)

- Should a run waiting for the push answer keep its slot? It does (spec §11.3 asks to raise
  this): with `push: ask`, the next task of that repo waits until you answer.
- A queued item that can't start (uncommitted changes in the checkout) is removed with a
  message. Keep it waiting instead?
- `retention.keep_finished_runs_days` and `orch cleanup` (spec §12) belong to no milestone.
  Cleaning deletes run folders and worktrees.
- A missing test secret still stops a run before it starts instead of asking (#124).

## Not verified

- The boot task has not been registered: nothing about running at boot, without a login, with
  `gh`/git credentials or the restart trigger is checked on this PC.
- Telegram with `serve`: the queue commands and the fallback question ran against a fake API only.
- A real usage limit: what `claude` reports then, and the pause and resume around it.
- A switch to a second account with the real CLI.
- Two real runs at once.
- Linux and macOS: not run for milestone 10 until CI does.
- Carried over: `gh pr create` against GitHub, ntfy, a terminal prompt at a real console, a real
  run that hits a gate and is answered, documents over the size cap, the GPU lock between two
  processes, a codex reviewer (#93), a named account with `--restricted`, a Node project.

## Known gaps (tell the user before changing)

- Test commands run coder-written code as the user, unconfined, with the test secrets.
- Files the tests leave in the worktree can be read by the coder and the reviewer unless their
  name looks secret.
- A `codex` reviewer named by a repo is not confined on Windows (#93).
- When the coder says it can't fix a failure and changes nothing, orch still uses every attempt.
- The coder can't install packages or edit `.env.example` (#73, #75).
- `orch run` by hand is not held back by the service's slots (#128).

## Things that cost time

- A real call uses the subscription's quota; a 5-hour limit can stop real-CLI checks.
- The test helper `git()` decodes with the Windows code page; read files with non-ASCII text
  through `orch.git_ops.Git`.
- `git status` only re-reads a file whose timestamp changed. A test that expects a content
  difference must move the mtime.
- Tests must redirect the home folder: run worktrees default to `~/orch-worktrees`.
- A user environment variable set after a terminal opened isn't in it; open a new one.
- A real smoke test of `serve`: point `ORCH_CONFIG` and `LOCALAPPDATA` at a temporary folder, so
  your own queue and ledger are untouched. Merge each run's branch before the next if the test
  command needs its files.
- The full check takes about 7 minutes on Windows.

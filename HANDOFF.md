# Handoff to milestone 10

Written 2026-12-12, after milestone 9. Read `CLAUDE.md` first (rules), then this. Replace this file
with the next handoff when milestone 10 ends.

## Where things stand

- Milestones 1–9 are committed; push state: confirm with `git status` and `gh run list --limit 1`
  that CI is green on all platforms before building on it. Milestone 9 adds threads, file locks
  and subprocess fakes that have only run on Windows.
- Works today: a run asks you (terminal and Telegram), resumes, is cancelled, pushes after your
  yes and opens a PR. `orch bot` answers `/status`, `/cancel`, `/push`, `/help`.
- A run waiting for you is a process that stays open. Nothing starts or resumes one by itself.

## Milestone 10 scope (spec §15; details in §5.3 and §11)

`orch serve`, boot start, editable queue (`/task`, `/phase`, `/queue`, `/remove`, `/move` and the
CLI equivalents), slots per Claude account, one run per repo, usage-limit pause and auto-resume
(off per task on request, #46), account-fallback prompt.

## Already there to build on

| Need | Use |
|---|---|
| Start or continue a run | `loop.run_task`, `loop.resume_run` (both take an `asker` and `notifier`) |
| Ask and alert | `gate.make_gate`, `notify.make_notifier`; answers are filed by question id |
| Polling | `notify.telegram.Inbox.pump`; `serve` becomes the process that always polls |
| Commands | `bot.Commands`: add the queue ones here |
| One process per run | `RunStore.lock`, `is_busy`, `request_cancel` |
| All runs of all repos | `registry.known_repos`, `find_run`, `status.overview` |
| Usage limits | state `paused_usage_limit`; `AgentResult.usage_limited`; no reset time is parsed yet |

Decide early: whether `serve` runs each run as a child process (simplest for cancel, crashes and
logs) or as a thread. The gate reads the terminal only when there is one, so a service asks on
Telegram alone.

## Not verified

- Telegram, real: `getMe`, sending a question, and a typed reply worked. A button tap and the
  commands are tested against a fake API only.
- A terminal prompt at a real console (tests use a fake reader).
- `gh pr create` against GitHub: flags read from `gh --help`; tested with a fake `gh` and, once,
  the real `gh` refusing a local remote.
- ntfy against the real service (no topic is set on this PC).
- With the real CLI: one run with all roles Sonnet reached the push gate. No real run has hit a
  gate, been resumed or had `request_changes`.
- Linux and macOS: not run for milestone 9 until CI does.
- Carried over: documents over the size cap, the GPU lock between two processes, a codex
  reviewer (#93), a named account with `--restricted`, a Node project.

## Known gaps (tell the user before changing)

- Test commands run coder-written code as the user, unconfined, with the test secrets.
- Files the tests leave in the worktree can be read by the coder and the reviewer unless their
  name looks secret.
- A `codex` reviewer named by a repo is not confined on Windows (#93).
- When the coder says it can't fix a failure and changes nothing, orch still uses every attempt.
- The coder can't install packages or edit `.env.example` (#73, #75).
- A missing test secret stops a run before it starts instead of asking (#124).

## Things that cost time

- A real call uses the subscription's quota; a 5-hour limit can stop real-CLI checks.
- The test helper `git()` decodes with the Windows code page; read files with non-ASCII text
  through `orch.git_ops.Git`.
- `git status` only re-reads a file whose timestamp changed. A test that expects a content
  difference must move the mtime.
- Tests must redirect the home folder: run worktrees default to `~/orch-worktrees`.
- A user environment variable set after a terminal opened isn't in it; open a new one.
- The full check takes about 6–7 minutes on Windows.

# Handoff to milestone 9

Written 2026-12-12, after milestone 8. Read `CLAUDE.md` first (rules), then this. Replace this file
with the next handoff when milestone 9 ends.

## Where things stand

- Milestones 1–8 are pushed: confirm the latest CI run is green (`gh run list --limit 1`) before
  building on it.
- Works today: `orch config check`, `orch plan new`, `orch plan check`, `orch run` (free text or
  `--plan --phase`, `--doc`, `--plan-only`). A full run plans, codes, tests, reviews, commits and,
  for a plan phase, writes the plan file back. Nothing is pushed.
- A run that needs the user stops in `waiting_decision` (exit code 3). No resume yet.

## Milestone 9 scope (spec §15; details in §8–§10)

Decision gate, notifier channels (console, Telegram, ntfy), bot commands except the queue ones,
`orch resume` / `status`, limits, push gate, PR body.

- **Verify first** (spec §3): `gh` flags and the Telegram Bot API, from the real tool or docs.
- Telegram needs a bot token and the user's numeric id from the user: ask early.

## Already there to build on

| Need | Use |
|---|---|
| The places a run stops | `loop.run_task` `stop(...)`, `context.StopRun` |
| Questions with options and a recommendation | `plan.OpenQuestion` (planner and reviewer, #88) |
| Decision rows in the plan | `planfile.record_phase_done(..., decisions)`; `writeback.write_back` passes none yet |
| Where a run got to | `state.json`: `phase`, `steps`, `fixes`, `plan_file`, `plan_phase` |
| Resuming a coder session | `state.steps[].session_id` |
| Pushing | `Git.push` (guarded, explicit refspec) |
| PR body data | `state.checks`, `state.verdict`, `review.json`, `config.tests.manual` |

Resume must rebuild the brief (`brief.make_brief`) from the plan as committed: if the plan changed
on the base branch since the run started, decide what wins before coding it.

## Not verified

- With the real CLI, one plan was drafted and one phase run end to end (all roles Sonnet, a tiny
  Python repo). Not tried: a real plan of yours, documents over the size cap, a binary document,
  `request_changes` from the reviewer.
- `docs/private/` denial: verified on Windows only.
- The GPU lock between two real `orch` processes.
- A codex reviewer in a full run (future scope, #93).
- `--restricted` with a named account (`CLAUDE_CONFIG_DIR`): no account is configured on this PC.
- A real run on a Node project (lockfiles, `npm.cmd`, long installs in a fresh worktree).

## Known gaps (tell the user before changing)

- Test commands run coder-written code as the user, unconfined, with the test secrets.
- Files the tests leave in the worktree can be read by the coder and the reviewer unless their
  name looks secret.
- A `codex` reviewer named by a repo is not confined on Windows (#93).
- When the coder says it can't fix a failure and changes nothing, orch still uses every attempt.
- The coder can't install packages or edit `.env.example` (#73, #75).
- Open questions are answered by editing the plan (or the task) and starting a new run.

## Things that cost time

- A real call uses the subscription's quota; a 5-hour limit can stop real-CLI checks.
- The test helper `git()` decodes with the Windows code page; read files with non-ASCII text
  through `orch.git_ops.Git`.
- `git status` only re-reads a file whose timestamp changed. A test that expects a content
  difference must move the mtime.
- Tests must redirect the home folder: run worktrees default to `~/orch-worktrees`.
- The full check now takes about 4–5 minutes on Windows.

# Handoff to milestone 8

Written 2026-12-12, after milestone 7. Read `CLAUDE.md` first (rules), then this. Replace this file
with the next handoff when milestone 8 ends.

## Where things stand

- Milestones 1–5 are pushed with green CI. Milestones 6 and 7 are committed, not pushed, and
  have not been run on Linux or macOS (CI will after the push).
- Works today: `orch config check`, `orch run --plan-only`, and `orch run`: plan, code each step,
  `fast` tier, fix, commit on an `orch/` branch, `full` tier, review and review fixes. Nothing is
  pushed.
- A run that needs the user stops in `waiting_decision` (exit code 3). No resume yet.

## Milestone 8 scope (spec §15; details in §7)

Plan files: `--plan <file> --phase <n>`, `orch plan check`, and the write-back commit (decisions,
progress row, handoff drafted by the coder in a short final session).

- **The planner takes any project document as input** (#94): `--doc` and the plan's `Docs` line.
- **`orch plan new`** drafts a plan file from documents, for review before it is committed (#95).

## Doc structure and plan format: agreed (#96)

`claude-kit/doc-structure.md` is what `orch plan new`, `orch plan check` and `--plan --phase`
follow. Still to do: bring `claude-kit/plan-template.md` and `claude-kit/README.md` in line, and
deny agents reads of `docs/private/`: a planner run in the user's checkout (`--plan-only`, and
probably `plan new`) can read gitignored files that aren't named like secrets.

## Already there to build on

| Need | Use |
|---|---|
| Put the phase in the planner's prompt | `roles/planner.build_prompt` |
| Commit on the run branch | `Git.commit_all`; `work.Work._commit` also refuses secrets |
| A short final coder session | `roles/coder.Coder.run`, but it has its own schema: add a handoff schema |
| Where the write-back goes | `loop.run_task`, after `_review` returns (approved) |
| Data for the handoff | `state.checks`, `state.verdict`, `review.json`, `config.tests.manual` |

## Not verified

- `request_changes` with the real CLI: the one real review approved. The loop is covered by
  fakes only.
- The GPU lock between two real `orch` processes (tested with a second lock holder).
- A codex reviewer in a full run (future scope, #93).
- `--restricted` with a named account (`CLAUDE_CONFIG_DIR`): no account is configured on this PC.
- A real run on a Node project (lockfiles, `npm.cmd`, long installs in a fresh worktree).

## Known gaps (tell the user before changing)

- Test commands run coder-written code as the user, unconfined, with the test secrets.
- Files the tests leave in the worktree can be read by the coder and the reviewer unless their
  name looks secret.
- A `codex` reviewer named by a repo is not confined on Windows. Allowed on purpose; testing it
  is future scope (#93).
- When the coder says it can't fix a failure and changes nothing, orch still uses every attempt.
- The coder can't install packages or edit `.env.example` (#73, #75).
- A plan with open questions can only be answered by rewording the task.

## Things that cost time

- A real call uses the subscription's quota; a 5-hour limit can stop real-CLI checks.
- `git status` only re-reads a file whose timestamp changed. A test that expects a content
  difference must move the mtime.
- Tests must redirect the home folder: run worktrees default to `~/orch-worktrees`.
- A check script outside the repo can't import the repo's modules without adding the working
  folder to `sys.path`.
- After a push, confirm CI with `gh run watch`; action versions must be exact tags.

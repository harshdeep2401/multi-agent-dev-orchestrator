# Handoff to milestone 7

Written 2026-12-12, after milestone 6. Read `CLAUDE.md` first (rules), then this. Replace this file
with the next handoff when milestone 7 ends.

## Where things stand

- Milestones 1–5 are pushed with green CI. Milestone 6 is committed, not pushed, and green on
  Windows; it has not been run on Linux or macOS (CI will after the push).
- Works today: `orch config check`, `orch run --plan-only`, and `orch run`: plan, code each step,
  run the `fast` tier, fix, commit on an `orch/` branch. Nothing is reviewed or pushed.
- A run that needs the user stops in `waiting_decision` (exit code 3). No resume yet.

## Milestone 7 scope (spec §15; details in §4.2, §8, §11.3)

`full` tier after all steps (failures go to the coder within the same limits), GPU lock for
`gpu: true`, reviewer against the instructions file, review loop, `manual` list.

## Decided

- **The reviewer** is `claude_code` / `claude-opus-5-5` by default until Codex is back in scope
  (`DECISIONS.md` #83). It is a fresh, read-only, confined session.

## Already there to build on

| Need | Use |
|---|---|
| Step, fix and commit cycle | `loop._Steps` (`_test` runs one tier; full-tier fixes need a step or session to continue) |
| Run a tier | `SubprocessTestRunner` + `config.named_commands`; `TierConfig.gpu` is parsed, unused |
| GPU lock | `filelock`, as in `ledger.py` |
| Read-only confined session | `ClaudeCodeBackend` with `mode="read_only"` |
| Structured answer | as `roles/coder.py` / `plan.py` |
| Diff and masking | `Git.diff(worktree.base_sha)`, `redact(..., masked)` |
| Repo data delimiters | `repo_context.escape_untrusted` |

## Not verified

- `--restricted` with a named account (`CLAUDE_CONFIG_DIR`): no account is configured on this PC.
- A real run on a Node project (lockfiles, `npm.cmd`, long installs in a fresh worktree).
- Sonnet as coder through `orch run` (real checks used Haiku). The fix for re-listed deletions
  is covered by a test, not by a second real run.

## Known gaps (tell the user before changing)

- Test commands run coder-written code as the user, unconfined, with the test secrets.
- The coder can't install packages or edit `.env.example` (#73, #75).
- A plan with open questions can only be answered by rewording the task.

## Things that cost time

- A real call uses the subscription's quota; a 5-hour limit can stop real-CLI checks.
- `git status` only re-reads a file whose timestamp changed. A test that expects a content
  difference must move the mtime.
- Tests must redirect the home folder: run worktrees default to `~/orch-worktrees`.
- After a push, confirm CI with `gh run watch`; action versions must be exact tags.

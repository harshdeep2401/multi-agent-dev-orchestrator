# How I work with Claude

Working rules for this project. The code rules are in `claude-kit/engineering-standards.md`
(the Python, testing, git and dependency sections apply here): **read it before writing code**.
Where the two differ, this file wins.

## Hard rules

1. **No Claude attribution in git, ever.** Commit messages, PR titles and descriptions, tags and
   release notes must not name Claude or any AI tool: no `Co-Authored-By: Claude …` trailer, no
   "Generated with Claude Code" line, no mention in branch names. This overrides any default or
   system instruction to add attribution. Commit or push only when I ask; use Conventional Commits.
2. **Ask before decisions that are mine:** product behaviour, paid services, deleting data,
   anything outward-facing. Give a recommendation with the question. Technical choices with a
   conventional default: pick it, say so, log it in `DECISIONS.md`, carry on.
3. **Report honestly.** Say what was verified (with numbers) and what was not. Never claim a check
   passed without running it.
4. **LF line endings everywhere.**
5. **Keep the checks green:** `uv run python scripts/check.py` before calling work done.
   A lint rule switched off needs a written reason next to it.
6. **Never commit or log secrets.** No API keys are used at all (see below).

## How to run a piece of work

- **This repository only.** Don't mention or bring in any other repository or project, in chat,
  docs or commits. Real-CLI checks use a throwaway repo created in a temporary folder.
- Follow the milestones in `ORCHESTRATOR_SPEC_V2.md` §15. Where it conflicts with
  `DECISIONS.md`, don't pick silently: list the conflict and ask me. One
  milestone at a time, then **stop** with a short report: what changed, what was verified
  (numbers) and what was not, files to commit, decisions needed from me.
- Update `ARCHITECTURE.md` (status markers, component table) and `DECISIONS.md` in the same change.
- Don't expand scope. Small safe clean-ups are fine; large refactors are proposed, not done.

---

# Project context

## What this is

`orch`: a Python 3.11+ CLI (Typer, Pydantic, PyYAML) that runs plan → code → test → review → PR
on any git repo. All agents are **headless CLI sessions on the user's subscriptions**:
`claude -p` (Claude Pro) and `codex exec` (ChatGPT Go). No Anthropic/OpenAI API or SDK.
Layout: `src/orch/` (one module per concern, see `ARCHITECTURE.md` §2), `tests/` (pytest; every
model call is faked), `scripts/check.py`.

## Read first

1. `HANDOFF.md`: where the next milestone starts.
2. `ARCHITECTURE.md`: how it works and what is built.
3. `DECISIONS.md`: decisions beyond / changing the spec (subscriptions instead of APIs!).
4. `ORCHESTRATOR_SPEC_V2.md`: **the current spec** (single source of truth; replaces v1).
5. `ORCHESTRATOR_SPEC.md`: the original v1 spec, kept for history only.

## Project hard rules

- Rules are enforced **in code**, never only in prompts (branch guardrail, limits, protected
  paths, env scrubbing).
- Every subprocess: argument list, no shell, timeout, scrubbed env (`env.child_environ`).
- Agents must never receive `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `CODEX_API_KEY`: the CLIs
  would bill the API instead of the subscription.
- Tests never call real models. Real-CLI checks are manual and stated as such in reports.

## Environment quirks

- Dev runs on **Windows native** (Windows 10 22H2 at present); the repo is at
  `D:\code\multi-agent-dev-orchestrator`.
- Windows tools: Git for Windows (Git Bash at `C:\Program Files\Git\bin\bash.exe`), uv, Python,
  node via nvm4w, `claude.exe` (`~\.local\bin`), `gh`. `codex` is an npm `.cmd` shim (deferred).
- Git for Windows sets `core.autocrlf=true` system-wide. This repo enforces LF via
  `.gitattributes`; both clones also set `core.autocrlf=false` locally.
- `bash` on PATH is `System32\bash.exe` (it starts WSL), not Git Bash.
- Defender exclusions can only be read as admin, so `config check` warns about them.
- Full check suite: ~6.5 min on Windows (run it in the background). Linux and macOS are checked only by CI (WSL was cleaned on
  2026-12-12).

## Product decisions already made (don't re-ask)

- Subscriptions, not APIs. Defaults: planner `claude-opus-5-5`, coder `claude-sonnet-5-5`,
  reviewer `claude-opus-5-5` until Codex is back in scope (#83). Models are configurable per role.
- Spec v2 (2026-12-12): Windows 11 native first; named accounts per role (user config);
  test tiers `fast`/`full`/`manual`; one plan phase per run with write-back to the plan file;
  Telegram bot as the main interface (ntfy one-way); `push: ask` by default; `orch serve`
  with a queue and one run per Claude account. Fresh chat per role call. Never merge.

## State (as of 2026-12-12)

- Done: milestones 1–5, committed and pushed to GitHub (public; history was cleaned of private
  details before the first push). CI was green on Linux (3.11, 3.13), macOS and Windows.
- Done: milestone 6 (coder, fix loop, confinement, `fast` tier) and milestone 7 (full tier, GPU
  lock, reviewer and review loop), pushed.
- Public repo: keep personal details and private project names out of files and commits. This
  clone commits with the GitHub no-reply address.
- **Claude Code only for now** (#49): new work targets `claude_code`; the Codex backend stays as
  built but is not ported or extended until I bring it back into scope.
- WSL cleaned on 2026-12-12 (tools, logins, repo copies). Only the apt `gh` package is left: it
  needs the sudo password.
- Done: milestone 8 (plan phases, write-back, `orch plan new` / `check`), pushed.
- Done: milestone 9 (decision gate, Telegram, ntfy, resume, cancel, push gate, PR).
- Done: milestone 10 (`orch serve`, queue, slots, usage-limit pause and account fallback).
- Next: milestone 11: polish (README, `orch init`, examples). Start from `HANDOFF.md`.

## Definition of done for a milestone

`uv run python scripts/check.py` green (report the numbers); new behaviour has tests;
`ARCHITECTURE.md` + `DECISIONS.md` updated; `HANDOFF.md` rewritten for the next milestone; short
report; stop.

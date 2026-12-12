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

1. `ARCHITECTURE.md`: how it works and what is built.
2. `DECISIONS.md`: decisions beyond / changing the spec (subscriptions instead of APIs!).
3. `ORCHESTRATOR_SPEC_V2.md`: **the current spec** (single source of truth; replaces v1).
4. `ORCHESTRATOR_SPEC.md`: the original v1 spec, kept for history only.

## Project hard rules

- Rules are enforced **in code**, never only in prompts (branch guardrail, limits, protected
  paths, env scrubbing).
- Every subprocess: argument list, no shell, timeout, scrubbed env (`env.child_environ`).
- Agents must never receive `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `CODEX_API_KEY`: the CLIs
  would bill the API instead of the subscription.
- Tests never call real models. Real-CLI checks are manual and stated as such in reports.

## Environment quirks

- Dev runs on **Windows native** (Windows 10 22H2 at present); the repo is at
  `D:\code\multi-agent-dev-orchestrator`, the demo repo at `D:\code\orch-demo-todo`.
- Windows tools: Git for Windows (Git Bash at `C:\Program Files\Git\bin\bash.exe`), uv, Python,
  node via nvm4w, `claude.exe` (`~\.local\bin`), `gh`. `codex` is an npm `.cmd` shim (deferred).
- Git for Windows sets `core.autocrlf=true` system-wide. This repo enforces LF via
  `.gitattributes`; both clones also set `core.autocrlf=false` locally.
- `bash` on PATH is `System32\bash.exe` (it starts WSL), not Git Bash.
- Defender exclusions can only be read as admin, so `config check` warns about them.
- Full check suite: ~55 s on Windows, ~17 s on Linux. Linux runs in CI; until WSL is cleaned up,
  also in WSL with `UV_PROJECT_ENVIRONMENT=~/.venvs/orch-linux` (keeps the Windows `.venv` intact).

## Product decisions already made (don't re-ask)

- Subscriptions, not APIs. Defaults: planner `claude-opus-5-5`, coder `claude-sonnet-5-5`,
  reviewer Codex `gpt-6-luna` (effort medium). Models are configurable per role.
- Spec v2 (2026-12-12): Windows 11 native first; named accounts per role (user config);
  test tiers `fast`/`full`/`manual`; one plan phase per run with write-back to the plan file;
  Telegram bot as the main interface (ntfy one-way); `push: ask` by default; `orch serve`
  with a queue and one run per Claude account. Fresh chat per role call. Never merge.

## State (as of 2026-12-12)

- Done: milestones 1–4 (committed) and milestone 5, accounts and user config (awaiting review,
  not committed). Checks green: Windows 344 passed / 0 skipped, Linux 342 passed / 2 skipped.
  Real runs on Windows with the `claude-work` account succeeded and paused correctly on its
  usage limit.
- **Claude Code only for now** (#49): new work targets `claude_code`; the Codex backend stays as
  built but is not ported or extended until I bring it back into scope.
- Due now that milestone 4 is committed (ask before deleting): remove from WSL (my request):
  Claude Code + login, gh, Codex + logins, nvm/node, uv, caches, and the old repo copies under
  `~/code`. WSL itself stays.
- Next: milestone 6: coder, fix loop, confinement, tiers.

## Definition of done for a milestone

`uv run python scripts/check.py` green (report the numbers); new behaviour has tests;
`ARCHITECTURE.md` + `DECISIONS.md` updated; short report; stop.

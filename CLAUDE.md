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

> Spec v2 moves `orch` to **Windows 11 native** in milestone 4. The WSL notes below describe the
> current dev setup until that move is done; update this section as part of milestone 4.

- Dev runs in **WSL2 Ubuntu-24.04**; the repo lives at `~/code/multi-agent-dev-orchestrator`
  (Linux filesystem; `/mnt/d` is slow). There is no other distro; plain `wsl` opens it.
- Tools in WSL: uv, node via nvm, `claude` (~/.local/bin), `codex` (npm global), `gh`, `tmux`.
- WSL appends the Windows PATH: in shells where nvm isn't loaded, `codex`/`npm` resolve to
  Windows copies under `/mnt/c` that can't run. nvm is loaded from `~/.profile` to prevent it;
  `orch config check` flags it.
- Codex warns that `bubblewrap` is missing and falls back to its bundled copy;
  `sudo apt install bubblewrap` silences it.
- Full check suite takes ~15 s.

## Product decisions already made (don't re-ask)

- Subscriptions, not APIs. Defaults: planner `claude-opus-5-5`, coder `claude-sonnet-5-5`,
  reviewer Codex `gpt-6-luna` (effort medium). Models are configurable per role.
- Spec v2 (2026-12-12): Windows 11 native first; named accounts per role (user config);
  test tiers `fast`/`full`/`manual`; one plan phase per run with write-back to the plan file;
  Telegram bot as the main interface (ntfy one-way); `push: ask` by default; `orch serve`
  with a queue and one run per Claude account. Fresh chat per role call. Never merge.

## State (as of 2026-12-12)

- Done: milestones 1–3. M3 = read-only `claude_code`/`codex` backends, repo summary, planner
  (validated JSON plan, one retry), run state in `.orch/runs/<id>/`, `orch run --plan-only`.
  289 tests green; real plan-only runs with Opus and gpt-6-luna succeeded on
  `~/code/orch-demo-todo` (demo repo for testing).
- Milestones 1–3 are committed. The `DECISIONS.md` entries v2 changes are settled (#40–49).
- **Claude Code only for now** (#49): new work targets `claude_code`; the Codex backend stays as
  built but is not ported or extended until I bring it back into scope.
- Next: **milestone 4 (v2): Windows port**: develop on Windows, spec v2 §3.1 (executable
  resolution, process-tree kill, Git Bash check, worktree git settings, long-path/Defender
  warnings, locked-file retries, WSL checks removed or Linux-only), suite green on Windows and
  Linux. The coder/fix loop moved to milestone 6.

## Definition of done for a milestone

`uv run python scripts/check.py` green (report the numbers); new behaviour has tests;
`ARCHITECTURE.md` + `DECISIONS.md` updated; short report; stop.

# orch: multi-agent dev orchestrator

`orch` automates an AI development loop on any git repository:

1. **Planner** (Claude Opus by default) turns a task into a structured, step-by-step plan.
2. **Coder** (Claude Sonnet via headless Claude Code) implements each step on an `orch/…` branch.
3. **Tests** run using the commands in the target repo's `orchestrator.yaml`; failures are fed back to the coder.
4. **Reviewer** (OpenAI `gpt-6-luna` by default) reviews the diff and the test results.
5. A **decision gate** pings you only when a human decision is needed.
6. When everything passes it opens a pull request. It never merges.

> Status: **milestone 1 (skeleton)**. Only `orch config check` works so far; the
> other commands are stubs. Full setup docs (including WSL2) arrive in milestone 7.

## Install

```bash
pipx install .          # provides the `orch` command
# for development:
uv venv && uv pip install -e ".[dev]"
```

Requires Python 3.11+, `git`, the `claude` CLI (Claude Code) and the `gh` CLI (authenticated).
On Windows, run it inside WSL2.

## Use

In the target repository, add `orchestrator.yaml` and `AGENTS.md`, then:

```bash
orch config check                # validate config, keys, CLIs and commands
orch run "add a dark-mode toggle"
orch run --plan-only "…"         # planner only, no code changes
orch resume <run-id>             # continue after a decision gate
orch status [run-id]
```

API keys come from the environment or the target repo's `.env`
(`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`). They are never logged.

## Development

```bash
ruff check . && ruff format --check .
mypy
pytest
```

See [`DECISIONS.md`](DECISIONS.md) for design decisions not covered by the spec.

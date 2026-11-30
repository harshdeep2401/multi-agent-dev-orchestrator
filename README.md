# orch: multi-agent dev orchestrator

`orch` automates an AI development loop on any git repository, using **your subscriptions**
(Claude Pro via Claude Code, ChatGPT via Codex). No API keys.

1. **Planner** (Claude Opus by default) turns a task into a structured, step-by-step plan.
2. **Coder** (Claude Sonnet) implements each step on an `orch/…` branch in a separate worktree.
3. **Tests** run using the commands in the target repo's `orchestrator.yaml`; failures go back
   to the coder.
4. **Reviewer** (Codex `gpt-6-luna`) reviews the diff and the test results.
5. A **decision gate** pings you only when a human decision is needed.
6. When everything passes it opens a pull request. It never merges.

How it all fits together: [`ARCHITECTURE.md`](ARCHITECTURE.md).
Design decisions beyond the spec: [`DECISIONS.md`](DECISIONS.md).

> Status: **milestones 1–2 done.** `orch config check` works; git worktrees and the command
> runner are built and tested. `orch run` arrives in milestones 3–6.

## Setup (WSL2 on Windows, or Linux/macOS)

Keep repos in the Linux filesystem (`~/code/...`), not under `/mnt/c` or `/mnt/d`.

```bash
# tools: git, node (nvm), uv, Claude Code, Codex, GitHub CLI, tmux
curl -LsSf https://astral.sh/uv/install.sh | sh
curl -fsSL https://claude.ai/install.sh | bash
npm install -g @openai/codex
sudo apt install gh tmux bubblewrap   # bubblewrap: Codex's sandbox

# logins (subscriptions, not API keys)
claude          # choose your Claude subscription, then /exit
codex login     # sign in with ChatGPT
gh auth login

# install orch
git clone <this repo> ~/code/multi-agent-dev-orchestrator
cd ~/code/multi-agent-dev-orchestrator
uv tool install --editable .       # or: pipx install .
```

Do **not** set `ANTHROPIC_API_KEY` / `OPENAI_API_KEY`: if present, the CLIs bill the API.
orch removes them from every agent's environment anyway, and `orch config check` warns.

## Use

In the target repository, add `orchestrator.yaml` and `AGENTS.md`, then:

```bash
orch config check                # validate config, logins, CLIs and commands
orch run "add a dark-mode toggle"
orch run --plan-only "…"         # planner only, no code changes
orch resume <run-id>             # continue after a decision gate
orch status [run-id]
```

## Development

```bash
uv sync
uv run python scripts/check.py          # lint, format check, mypy --strict, pytest
uv run python scripts/check.py --fix    # auto-fix lint and formatting first
```

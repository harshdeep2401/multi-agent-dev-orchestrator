# orch: multi-agent dev orchestrator

`orch` automates an AI development loop on any git repository, using **your subscriptions**
(Claude Pro via Claude Code). No API keys. A Codex (ChatGPT) backend exists for read-only
roles but is out of scope for now.

1. **Planner** (Claude Opus by default) turns a task into a structured, step-by-step plan.
2. **Coder** (Claude Sonnet) implements each step on an `orch/…` branch in a separate worktree.
3. **Tests** run using the commands in the target repo's `orchestrator.yaml`; failures go back
   to the coder.
4. **Reviewer** (Claude Opus by default) reviews the diff and the test results.
5. A **decision gate** pings you only when a human decision is needed.
6. When everything passes it opens a pull request. It never merges.

How it all fits together: [`ARCHITECTURE.md`](ARCHITECTURE.md).
Design decisions beyond the spec: [`DECISIONS.md`](DECISIONS.md).
Where the next milestone starts: [`HANDOFF.md`](HANDOFF.md).

> Status: **milestones 1–7 done.** `orch run` plans, codes, tests, reviews and commits on an
> `orch/…` branch, and `orch config check` and `--plan-only` work. Push and the PR arrive in
> milestone 9, so check the branch and push it yourself.

## Setup (Windows 10/11 native; Linux also works)

Full Windows setup instructions (boot task, Telegram, accounts) come in milestone 11. For now:

1. Install Git for Windows (provides Git Bash, which Claude Code's Bash tool uses), uv,
   Claude Code and the GitHub CLI.
2. Log in with your subscription, not an API key: run `claude` and choose your Claude plan;
   run `gh auth login`.
3. Turn on Windows long paths, and exclude the worktrees folder from Defender scanning;
   `orch config check` prints the exact commands if either is missing.
4. Install orch:

```powershell
git clone <this repo> D:\code\multi-agent-dev-orchestrator
cd D:\code\multi-agent-dev-orchestrator
uv tool install --editable .
```

Do **not** set `ANTHROPIC_API_KEY` / `OPENAI_API_KEY`: if present, the CLIs bill the API.
orch removes them from every agent's environment anyway, and `orch config check` warns.

## Accounts (optional)

To run some repos on another Claude login, give each account its own folder and log in once
per account:

```powershell
$env:CLAUDE_CONFIG_DIR = "$HOME\.claude-work"; claude      # then /login, then /exit
Remove-Item Env:CLAUDE_CONFIG_DIR
```

Name the accounts in `%APPDATA%\orch\config.yaml` (Linux: `~/.config/orch/config.yaml`):

```yaml
accounts:
  claude-personal: { backend: claude_code, config_dir: "~/.claude" }
  claude-work:     { backend: claude_code, config_dir: "~/.claude-work" }
```

Then pick one per role in the repo's `orchestrator.yaml`, e.g.
`planner: { backend: claude_code, model: opus, account: claude-work }`. A role without
`account` uses the CLI's default login. `orch config check` checks every account's login.

## Use

In the target repository, add `AGENTS.md` and an `orchestrator.yaml`:

```yaml
project_name: my-app
tests:
  fast:
    commands: ["npm ci", "npm test"]   # run after every step; no shell
  full:                                # optional: once after all steps, before the review
    commands: ["npm run e2e"]
    gpu: false                         # true: one GPU run at a time on this machine
  manual: ["Check the main flow on a phone"]   # never run; reported as not done
secrets_for_tests: [DATABASE_URL]      # optional; values from this repo's .env
```

Test commands run code the agent just wrote, as your Windows user, with those secrets. Use
throwaway credentials. Then:

```bash
orch config check                # validate config, logins, CLIs and commands
orch run "add a dark-mode toggle"
orch run --plan-only "…"         # planner only, no code changes
orch resume <run-id>             # not built yet
orch status [run-id]             # not built yet
```

## Development

```bash
uv sync
uv run python scripts/check.py          # lint, format check, mypy --strict, pytest
uv run python scripts/check.py --fix    # auto-fix lint and formatting first
```

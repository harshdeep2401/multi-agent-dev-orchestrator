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

> Status: **milestones 1–10 done.** `orch run` plans, codes, tests, reviews, commits and, after
> your yes, pushes and opens a PR. `orch serve` works through a queue and takes orders from
> Telegram. Milestone 11 (polish) is next.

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
orch run --plan docs/plans/x.md --phase P2
orch status [run-id]             # runs of every repo, or one in detail
orch resume <run-id>             # continue a run that stopped
orch push <run-id>               # push and open the PR of a finished run
orch cancel <run-id>
```

## The service and the queue

`orch serve` starts queued runs, resumes them after a usage limit, and answers Telegram. Only
one runs per user.

```bash
orch queue add "add a dark-mode toggle"          # or: --plan docs/plans/x.md --phase P2
orch queue list                                  # what runs, what waits and why
orch queue move q3 1
orch queue remove q3
orch queue auto-resume q3 off                    # stay paused after a usage limit
orch serve                                       # Ctrl+C stops it; runs continue next start
```

- One run per repo, one per Claude account, two in total (`concurrency` in your user config).
  A run waiting for your decision or for a usage limit keeps its place until it goes on or you
  cancel it. One waiting only for your yes to push doesn't.
- A queued item that can't start (uncommitted changes, a phase not ready) stays in the queue
  and is tried again every minute. `orch queue list` says why.
- A usage limit pauses every run on that account. It is tried again after
  `usage_limit.retry_interval_minutes` (30).
- With `fallback_account: <name>` in a repo's `orchestrator.yaml`, you are asked on Telegram
  whether a paused run should continue on that account. It never switches by itself. Check your
  provider's terms before turning this on.
- Its log is `%LOCALAPPDATA%\orch\serve\serve.log`; each queued run has its own in `logs\`
  beside it. Restart `serve` after changing your user config.

### Telegram

Create a bot with @BotFather, put its token in a user environment variable, and name your own
numeric user id:

```yaml
telegram: { token_env: ORCH_TELEGRAM_TOKEN, allowed_user_id: 123456789 }
repos:                        # the names you use from the phone
  my-app: { path: "D:/code/my-app" }
```

Then `/task my-app <text>`, `/phase my-app <plan-file> <n>`, `/queue`, `/remove`, `/move`,
`/autoresume`, `/status`, `/cancel`, `/push`, `/help`.

### Start at boot (Windows)

A scheduled task runs `serve` as you, so it has your CLI logins, whether or not you are signed
in. Windows needs your account password to store such a task (a PIN won't do). Run in an
elevated PowerShell:

```powershell
$orch = (Get-Command orch).Source
$action = New-ScheduledTaskAction -Execute $orch -Argument 'serve'
# At boot, and every 5 minutes after: a second copy is ignored, a stopped one starts again.
$triggers = @(
  New-ScheduledTaskTrigger -AtStartup
  New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 5)
)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable `
  -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
  -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$login = Get-Credential "$env:USERDOMAIN\$env:USERNAME"
Register-ScheduledTask -TaskName 'orch serve' -Action $action -Trigger $triggers `
  -Settings $settings -User $login.UserName -Password $login.GetNetworkCredential().Password
```

Set `ORCH_TELEGRAM_TOKEN` as a **user** environment variable, not just in one terminal.
`Start-ScheduledTask 'orch serve'` starts it now; `Unregister-ScheduledTask 'orch serve'`
removes it. To stop it for good, disable the task first, or it starts again within 5 minutes.

## Development

```bash
uv sync
uv run python scripts/check.py          # lint, format check, mypy --strict, pytest
uv run python scripts/check.py --fix    # auto-fix lint and formatting first
```

# `orch`: Multi-Agent Dev Orchestrator — Build Spec v2

> Give this file to Claude Code as the single source of truth for `orch`. It **replaces** the v1 spec.
> Milestones 1–3 of v1 are built; this spec keeps that work and changes direction where stated.
> Work one milestone at a time and **stop for my approval** at the end of each.
> If this spec conflicts with an entry in `DECISIONS.md`, do not pick silently: list the conflict and ask me.
> Log every design decision this spec does not cover in `DECISIONS.md`.

---

## 0. What changed from v1 (read first)

| Topic | v1 | v2 |
|---|---|---|
| Platform | WSL2 / Linux first | **Windows 11 native first**; code stays cross-platform; tests also run on Linux |
| Model access | Anthropic/OpenAI APIs with keys | **Subscription CLIs only** (`claude -p`, `codex exec`); API keys stripped (already built) |
| Accounts | One login per CLI | **Named accounts** (e.g. `claude-personal`, `claude-work`), chosen per repo |
| Tests | One ordered command list | **Tiers**: `fast`, `full`, `manual`; GPU lock; secrets injected into tests only |
| Task input | Free-text task only | Free text **or one phase of an existing plan file**, with decisions/progress/handoff written back |
| Human interface | stdin prompt | **Telegram bot** (two-way) + ntfy (one-way alerts) + CLI |
| Push | Automatic at the end | **Asks on the phone first** by default (`push: ask`) |
| Running | One CLI run at a time | **`orch serve`**: always-on service, start at boot, queue, one run per Claude account |

---

## 1. Goal

`orch` automates my AI-driven development loop on any git repository on my home Windows PC.
I send a task from my phone, walk away, and am only pinged when a decision is really mine or a PR is ready.

```
task/phase ─► queue ─► PLAN ─► PLAN GATE ─► STEPS (code → fast tests → fix) ─► FULL TESTS
          ─► REVIEW (→ fix → retest → re-review) ─► WRITE-BACK ─► PUSH GATE ─► PR
```

1. **Planner** (default Claude Opus) turns the task or plan phase into ordered, validated steps.
2. **Coder** (default Claude Sonnet) implements each step on an `orch/…` branch in its own worktree.
3. **Tests** run in tiers defined by the target repo. Failures go back to the coder.
4. **Reviewer** (default Codex `gpt-6-luna`, effort `medium`) reviews the diff, test results and plan against the repo's rules.
5. **Decision gate** asks me, on Telegram, only when a human decision is needed.
6. After I approve the push, `orch` pushes and opens a PR. **It never merges.**

### How I work (the tool must fit this)

- Design, research and architecture happen with Claude in chat, outside `orch`.
- I then have Claude write a **phased plan** in the repo (`docs/plans/…`), with a progress table, a decisions table and a handoff.
- I run **one phase per run** (to keep token use low). Each run starts fresh and gets its context from the plan file, not from chat history.
- I review PRs on my phone (GitHub app) or laptop, so PR bodies must be readable on a phone.
- I am sometimes at the PC, often not. I reach it by Telegram, and by AnyDesk for emergencies.

## 2. Non-goals

- No web UI. Telegram and the CLI are the interfaces.
- No model hosting. No API billing: `orch` must never call a model API directly.
- No auto-merge. A human always merges.
- No project-specific logic inside `orch`. Projects configure it through `orchestrator.yaml` and their instructions file.
- No step-level parallelism inside a run.
- No automatic switching between accounts when one hits its usage limit (see §5.3).

---

## 3. Platform and tech

- **Primary platform: Windows 11, native** (not WSL). `orch`, the agent CLIs, the repos and the worktrees all live on Windows.
- **Stay cross-platform:** Python, `subprocess` with argument lists, `pathlib`, no shell-specific syntax. The test suite must pass on Windows and on Linux.
- **Stack (unchanged):** Python 3.11+, `typer`, `pydantic`, `PyYAML`, `git`, `gh`. Keep dependencies minimal and pinned. Any new dependency (e.g. for Telegram HTTP calls or file locks) needs a one-line justification in `DECISIONS.md`.
- **Agent CLIs:** `claude` (Claude Code) and `codex` (Codex CLI), run headless.
- **Verify, don't guess:** every CLI flag, environment variable and output format used for `claude`, `codex`, `gh` and the Telegram Bot API must be checked against the real tool or its official docs before coding, and the check recorded in `DECISIONS.md`.

### 3.1 Windows-specific requirements

- **Executable resolution:** resolve commands with `shutil.which` so `npm` → `npm.cmd` etc. work without a shell.
- **Process trees:** timeouts and cancels must kill the whole child process tree on Windows (Job Objects or `psutil`; choose one, record why).
- **Claude Code on Windows** needs Git for Windows (Git Bash) for its shell tool; `orch config check` verifies it.
- **Git settings for worktrees:** `core.autocrlf=false` (line endings come from each repo's `.gitattributes`), `core.longpaths=true`.
- **`orch config check` warns** (does not fail) when Windows long paths are off, or when the worktrees folder is not excluded from Windows Defender scanning (best-effort check; otherwise print the instruction).
- **Locked files:** deleting a worktree retries with back-off and reports clearly if a file stays locked.
- Remove v1 WSL-specific checks (e.g. "Windows binary picked up inside WSL") or make them Linux-only.
- **Future:** each test tier has a `runner` field. Only `native` is implemented; `wsl` is reserved for Linux-only ML repos later.

---

## 4. Configuration

There are two config files. Project files are committed; user files hold machine- and account-specific settings and never go in a repo.

### 4.1 User-level config (`%APPDATA%\orch\config.yaml`; on Linux the XDG config dir)

```yaml
accounts:
  claude-personal: { backend: claude_code, config_dir: "C:/Users/me/.claude-personal" }
  claude-work:     { backend: claude_code, config_dir: "C:/Users/me/.claude-work" }
  chatgpt:         { backend: codex,       config_dir: "C:/Users/me/.codex" }

repos:                      # names used in Telegram commands
  my-app: { path: "D:/code/my-app" }
  orch-demo: { path: "D:/code/orch-demo-todo" }

worktrees_root: "D:/orch-worktrees"

concurrency:
  max_runs_per_claude_account: 1
  max_runs_per_repo: 1
  max_runs_total: 2

telegram:
  token_env: ORCH_TELEGRAM_TOKEN   # value comes from the environment / user secrets file, never this file
  allowed_user_id: 123456789       # every other sender is ignored and logged

ntfy:
  topic_env: ORCH_NTFY_TOPIC       # optional one-way alerts

usage_limit:
  retry_interval_minutes: 30       # used when the CLI does not report a reset time

retention:
  keep_finished_runs_days: 30      # run folders and worktrees of finished runs are cleaned after this
```

- The account's `config_dir` is passed to the child process as `CLAUDE_CONFIG_DIR` (Claude Code) or `CODEX_HOME` (Codex). **Verify both variable names** against current docs first. The environment scrubber (`env.py`) must let these through while still stripping all API keys.
- Logging in is done by me, once per account (`CLAUDE_CONFIG_DIR=... claude` then `/login`). `orch` never handles login credentials.

### 4.2 Per-project config (`orchestrator.yaml`, committed in the target repo)

```yaml
project_name: my-app
base_branch: main
instructions_file: AGENTS.md        # rules every role must follow; passed explicitly to every role

roles:
  planner:  { backend: claude_code, model: opus,   account: claude-work }
  coder:    { backend: claude_code, model: sonnet, account: claude-work }
  reviewer: { backend: codex, model: gpt-6-luna, effort: medium, account: chatgpt }

fallback_account: null              # optional, e.g. claude-personal; see §5.3. Off by default.

tests:
  fast:                             # after every step; must pass to commit the step
    commands: ["npm run check"]
    timeout_minutes: 15
  full:                             # once, after all steps, before review
    commands: ["npm run e2e"]
    timeout_minutes: 60
    gpu: false
  manual:                           # never run by orch; listed in the PR as "not done"
    - "Smoke test the main user flow on a real phone"
    - "Visual check of the rebuilt UI"
  runner: native                    # per tier override allowed; only native exists in v2

secrets_for_tests: [DATABASE_URL]   # names only; injected into test commands, never into agents
ports_for_tests: [CONTROL_SERVER_PORT]   # orch assigns a free port per run and sets these env vars

push: ask                           # ask | auto

plans:
  dir: docs/plans                   # where phased plans live (§7)

limits:
  max_fix_attempts_per_step: 3
  max_review_rounds: 2
  max_agent_calls: 200
  max_runtime_minutes: 240
  max_notional_cost_usd: null       # optional, as already built

protected_paths:
  - "prisma/schema.prisma"
  - "**/auth/**"
  - ".github/workflows/**"
```

- Keep the strict schema behaviour already built: unknown or duplicate keys are errors, and all problems are reported at once.
- `orchestrator.yaml` and the instructions file are always protected (already built).
- Accounts are referenced by name only. An unknown account name is a config error.

---

## 5. Accounts, usage and limits

### 5.1 Roles

A role is **backend + model + effort + account**. Any role can use either backend.

### 5.2 Usage ledger (shared across all runs)

- One ledger per **account**, shared by every run, with file locking (multiple runs write to it).
- Every agent call records: run id, role, account, model, start/end time, outcome, and usage if the CLI reports it.
- `calls.jsonl` in the run folder also records the account used.

### 5.3 Usage limits

- When a CLI reports a usage limit, **every run using that account** moves to `paused_usage_limit`, and I get one Telegram message (not one per run).
- If the CLI reports a reset time, resume then; otherwise retry after `usage_limit.retry_interval_minutes`. On resume, send one message.
- **Account fallback is off by default.** If a repo sets `fallback_account`, `orch` does **not** switch automatically: it asks on Telegram, e.g. "`claude-work` limited until 15:00. Continue this run on `claude-personal`?" and switches only on yes. (I will check the providers' terms before turning this on.)
- Budget limits (`limits`) stay enforced in code before and after every call, as already built.

---

## 6. Secrets and confidentiality (mandatory)

1. **Agents never see secrets.** Worktrees contain only tracked files, so `.env` and other ignored files are not present. Keep it that way: never copy ignored files into a worktree.
2. **Agents stay inside the worktree.**
   - Claude Code: run in a non-interactive permission mode with settings passed by `orch` (e.g. `--settings`) that deny reading or editing `.env*`, secret-looking files, and any path outside the worktree. The target repo's own `.claude` settings and MCP servers stay unloaded (as built).
   - Codex: use its workspace-limited sandbox.
   - Verify that both restrictions actually hold on Windows with a test that tries to read a file outside the worktree. If a backend cannot be restricted on Windows, stop and report before continuing.
3. **Secrets for tests:** only names listed in `secrets_for_tests` are read by `orch` (from the repo's main checkout `.env` or my user secrets) and set in the **test command's** environment, never in an agent's. Their values are added to the redactor so any echo in test output is masked before it is logged or sent to a model.
4. **Missing secret:** `orch` asks on Telegram: "Set `STRIPE_KEY` in `.env` on the PC, then reply done." It **never asks for a value in chat.** If I paste something that looks like a secret into Telegram, `orch` refuses to use it, does not store it, and tells me to rotate it.
5. **Nothing confidential leaves the PC through chat.** Telegram and ntfy messages carry summaries, file names, counts and links, never source code, diffs, test logs or file contents. Everything sent goes through the redactor.
6. Logs and run files are redacted (as built). Store usage and summaries, not full agent transcripts.

---

## 7. Plan files and memory across runs

`orch` itself is the only memory; agents start fresh each call. Memory across runs lives in **plain files in the repo**.

### 7.1 Running one phase

`orch run --plan docs/plans/<file>.md --phase 3` (and the Telegram equivalent):
- The planner gets **only that phase** to break into steps, plus the plan's decisions table and the latest handoff, so it does not re-ask settled decisions.
- Free-text tasks (`orch run "<task>"`) still work as before.

### 7.2 Write-back at the end of a run

`orch` itself (deterministic code, not the agent) updates the plan file:
- adds my decisions from this run to the decisions table (with date and reason),
- updates the phase's row in the progress table,
- inserts a handoff note drafted by the coder in a final short session (what was done, what was not verified, what's next).

This change is committed as the **last commit on the run branch** (`docs(plan): …`), so it arrives in the same PR. `orch` never commits to the base branch.

### 7.3 Plan file format

My existing plans already have a progress table, a decisions table and a handoff. **Before implementing 7.1/7.2, read the plan files in my repos that I point you to, propose the smallest format convention `orch` can parse reliably (headings, table columns), and ask me.** Add `orch plan check <file>` to validate a plan against it. If a plan can't be parsed during a run, ask through the gate rather than guess.

---

## 8. The run loop

States: `queued`, `planning`, `waiting_decision`, `coding`, `testing`, `reviewing`, `writing_back`, `waiting_push`, `paused_usage_limit`, `done`, `ready_not_pushed`, `failed`, `cancelled`. State is saved atomically after every transition (as built), so any state except `queued` can be resumed.

1. **Init:** validate config, check clean git state, create worktree and branch `orch/<slug>-<timestamp>` under `worktrees_root` (as built). Assign ports.
2. **Plan:** planner gets task or phase, instructions file, plan context (§7) and the bounded repo summary (as built). Strict JSON plan with open questions (as built).
3. **Plan gate:** if there are open questions or the plan touches protected paths, ask on Telegram.
4. **Each step:** coder session → `fast` tier → on failure, trimmed output goes back to the **same** coder session, up to `max_fix_attempts_per_step` → check changed files against protected paths (gate if hit) → commit (Conventional Commit message, no AI attribution). Retries exhausted → gate ("retry with a hint / skip / stop").
5. **Full tier:** run once after all steps. Failures go to the coder like step failures, within the same limits.
6. **Review:** fresh read-only reviewer session gets the diff, test summaries, plan and the instructions file, and reviews **against the repo's rules**. Structured JSON verdict (as specified in v1). `request_changes` → coder fixes → `fast` (+ `full` if it ran) → new reviewer session, up to `max_review_rounds`. `needs_human_decision` → gate.
7. **Write-back** (§7.2) if the run came from a plan.
8. **Push gate:** with `push: ask`, send: "Branch ready: 6 commits, fast 61/61, full 12/12, review approved. Push and open PR?" Yes → push (guarded, explicit refspec, as built) and open the PR. Not now → `ready_not_pushed`; `/push <run>` later. With `push: auto`, push without asking.
9. **PR** via `gh` (§10). Never merge. Notify me with the link.

---

## 9. Decision gate and Telegram

### 9.1 Decision messages (must be enough to decide from a phone)

Each decision message contains:
- run id, repo, phase/task, current step;
- the question in one sentence, and why it is being asked;
- 2–4 options as buttons, **my recommendation first**, each with one line on what happens if chosen;
- relevant facts: files involved (names only), test counts, review issue titles.
- Free-text replies are allowed and recorded.

A run waiting for a decision stays paused and does not time out. Every decision is recorded in `.orch/runs/<id>/decisions.md` and later written back to the plan (§7.2).

### 9.2 Bot commands

| Command | Does |
|---|---|
| `/task <repo> <text>` | Queue a free-text task |
| `/phase <repo> <plan-file> <n>` | Queue one phase of a plan |
| `/status [run]` | Active, waiting and queued runs; or one run's state, step, usage |
| `/queue` | Show the queue with positions and why each item waits |
| `/remove <queue-item>` | Remove a queued item (no confirmation) |
| `/move <queue-item> <position>` | Reorder the queue |
| `/cancel <run>` | Cancel an active or paused run (asks to confirm; keeps branch and worktree for inspection) |
| `/push <run>` | Push and open the PR for a `ready_not_pushed` run |
| `/help` | List commands |

- Only `allowed_user_id` is obeyed. Everything else is ignored and logged.
- Every command has a CLI equivalent (`orch queue list|remove|move`, `orch cancel`, `orch push`, `orch status`), so I can work from the laptop too.

### 9.3 Notification layer

One notifier interface with channels: `console`, `telegram` (two-way, the main one), `ntfy` (one-way: PR ready, run failed, limit hit/resumed). Adding Discord or a webhook later must not touch the loop.

---

## 10. Pull requests

PR body, phone-readable, in this order:
1. **Summary** (3–5 lines): what changed and why.
2. **Checks with numbers:** `fast` and `full` results ("61 tests, 61 pass"), review verdict and rounds.
3. **Not verified:** every `manual` item marked "not done", plus anything skipped.
4. **Decisions** I made in this run.
5. Details: the plan steps, review issues and how each was handled.

Title: Conventional Commit summary. No AI attribution.

---

## 11. Service, queue and concurrency

### 11.1 `orch serve`

- One long-running process. It owns the Telegram bot, the queue and the schedulers. **Only one may run** (single-instance lock); a second start exits with a clear message.
- Starts at Windows boot as my user (so it can use my CLI logins), whether or not I'm logged in, and restarts on failure. Use Task Scheduler or a service wrapper; record the choice and the exact setup steps in the README.
- On start: re-send any pending decisions, resume runs that were active, and continue the queue.
- Graceful shutdown: finish writing state, stop child processes cleanly, mark runs resumable.
- Its own log file, rotated, redacted. `/status` shows when it last started.

### 11.2 Queue

- Persistent (`queue.json`, atomic writes, locked). FIFO unless I reorder.
- Editable via Telegram and CLI: list, remove, move (§9.2).
- Each item shows why it is waiting (repo busy / account busy / usage limit).

### 11.3 Concurrency rules

- **Slots are per Claude account:** at most `max_runs_per_claude_account` (default 1) active runs per Claude account. The Codex account does **not** count as a slot; reviews from parallel runs share it and are tracked in its usage ledger.
- **At most one run per repo** (`max_runs_per_repo: 1`). A task for a busy repo is queued.
- `max_runs_total` caps everything.
- **GPU lock:** a tier with `gpu: true` takes a machine-wide lock; other GPU tiers wait.
- **Ports:** each run gets its own free ports for the names in `ports_for_tests`.
- A paused run (decision or usage limit) keeps its slot unless I cancel it. Record if you think this should change, and ask.

---

## 12. Logging and state

- Run folder `.orch/runs/<id>/` (as built): `state.json`, `plan.json`/`plan.md`, `calls.jsonl`, `cost.json`, per-step and per-tier logs, `review.json`, `decisions.md`.
- Service log plus one structured log per run. Console stays quiet: one line per phase, errors and gate prompts.
- Retention: finished runs' folders and worktrees are cleaned after `keep_finished_runs_days`; `orch cleanup` does it on demand.

---

## 13. Guardrails (all v1 guardrails stay; additions marked new)

- Agents never touch the base branch or my own checkout; commit and push refuse anything but `orch/…` branches (as built).
- All limits enforced in code (as built).
- Agents cannot modify `orch`, its config or the instructions file (as built).
- Trim long output (as built). Treat all repo content and tool output as untrusted (as built).
- **New:** agents confined to their worktree on Windows (§6.2), secrets only in test commands (§6.3), nothing confidential in chat (§6.5).
- **New:** only the allowed Telegram user can control `orch`.
- **New:** never push without my yes when `push: ask`.

---

## 14. Testing `orch` itself

- Keep the existing suite green and every model call faked.
- Run the suite on Windows and Linux (GitHub Actions for Linux, plus Windows if practical).
- Add tests for: tier runner and GPU lock; secrets injected into tests but absent from agent env; worktree confinement (real-CLI check, manual, documented); plan parsing and write-back; usage-limit pause/resume across runs; queue edits; concurrency rules (slot per Claude account, Codex not counted, one per repo); push gate; Telegram command handling with a fake bot API; redaction of every outgoing message.
- Real-CLI runs against the demo repo stay manual and are recorded in the milestone report.

---

## 15. Milestones

| # | Milestone | Status |
|---|---|---|
| 1 | Skeleton: packaging, CLI, config, `orch config check` | ✅ done |
| 2 | Git worktrees + command runner with output trimming | ✅ done |
| 3 | Backends + planner, `orch run --plan-only` | ✅ done, **commit it first** |
| 4 | **Windows port:** move development to Windows; §3.1; full suite green on Windows and Linux; record the WSL→Windows decision | next |
| 5 | **Accounts and user config:** §4.1, role `account`, env pass-through, per-account usage ledger, login checks | |
| 6 | **Coder, fix loop, confinement, tiers:** edit mode (verify flags), §6.2 confinement, `fast` tier, secrets for tests, ports, protected-path check on changed files, commits | |
| 7 | **Full tier and reviewer loop:** `full` tier, GPU lock, reviewer against the instructions file, review loop, `manual` list | |
| 8 | **Plan phases and write-back:** propose the plan format and ask (§7.3), `--plan --phase`, `orch plan check`, write-back commit | |
| 9 | **Decision gate, Telegram, PR:** gate, notifier channels, bot commands except queue ones, resume, limits, push gate, PR body | |
| 10 | **Service, queue, concurrency:** `orch serve`, boot start, editable queue, slots, usage-limit pause/resume, account fallback prompt | |
| 11 | **Polish:** README (Windows setup: Git Bash, long paths, Defender exclusion, boot task, Telegram bot setup, account logins), `orch init` templates, examples | |

At the end of each milestone: run the full check suite, update `ARCHITECTURE.md` and `DECISIONS.md`, report what changed, what was verified (with numbers) and what wasn't, then stop.

### Later (not in v2)

- Per-repo codebase graph (Graphify) added to the planner's context, off by default; measure before keeping.
- `wsl` test runner for Linux-only ML repos.
- Context handoff note when a session's tokens pass a threshold.
- Live view of the coder and reviewer logs.
- More notification channels (Discord, webhook).
- One Telegram topic per project (one chat until then).
- Remote access to the PC, outside `orch`: Tailscale, OpenSSH, AnyDesk unattended, power and
  reboot settings, as a setup guide.
- Step-level parallelism: not planned.

---

## 16. Before you start

1. Commit milestone 3 (ask me first, per `CLAUDE.md`).
2. Read `DECISIONS.md` and list every entry this spec changes or contradicts; ask me about each before milestone 4.
3. Ask me up to 5 clarifying questions if anything here is ambiguous, then start milestone 4.

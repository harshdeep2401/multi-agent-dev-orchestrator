# How orch works

`orch` is a CLI that runs an AI development loop on any git repository. You give it a task;
it plans, writes the code on a separate branch, runs the project's checks, has a second model
review the result, and opens a pull request. It only stops to ask you when a decision is
really yours. It never merges.

Everything runs **on your machine, on your subscriptions**: Claude Code (Claude Pro) and
Codex (ChatGPT) are driven as headless CLI sessions. No API keys, no per-call billing.

> **Status legend:** ✅ built · 🚧 next milestones · 💡 planned after v1.
> Built so far: milestones 1–10 (config, `orch config check`, git worktrees, command runner,
> Claude/Codex backends, planner, run state, Windows native support, named accounts, user
> config, usage ledger, coder, fix loop, confinement, test tiers, GPU lock, reviewer, review
> loop, commits, plan phases, write-back, plan drafting, decision gate, Telegram and ntfy,
> resume, cancel, push gate, PR, `orch serve`, queue, concurrency slots, usage-limit pause and
> auto-resume, account fallback).
>
> **Spec v2 (`ORCHESTRATOR_SPEC_V2.md`) is the source of truth.** Parts marked 🚧 below are
> not built yet.

---

## 1. The big picture

```
 you ──► orch run "add CSV export"
          │
          ▼
 ┌──────────────────────── orch (Python, the controller) ────────────────────────┐
 │                                                                               │
 │   loop.py  state machine: PLAN ─► GATE ─► STEPS ─► REVIEW ─► WRITE-BACK ─► PR │
 │      │                                                                        │
 │      ├── roles/planner ──┐                                                    │
 │      ├── roles/coder ────┼──► backends ──► claude -p   (Claude Pro login)     │
 │      ├── roles/reviewer ─┘                 claude -p   (by default)           │
 │      ├── tests_runner ─────► the repo's own commands (npm test, pytest, …)    │
 │      ├── git_ops ──────────► git worktree / commit / push,  gh pr create      │
 │      ├── gate + notify ────► terminal prompt, ntfy / Telegram / Discord       │
 │      └── state + budget ───► .orch/runs/<run-id>/  (resumable)                │
 └───────────────────────────────────────────────────────────────────────────────┘
          │                                    │
          ▼                                    ▼
  ~/code/myapp            (your checkout,      ~/orch-worktrees/myapp/<run-id>
   untouched; holds       .orch/ run logs)      (branch orch/add-csv-export-…;
   orchestrator.yaml,                            all agent work happens here)
   AGENTS.md)
```

Three ideas carry the whole design:

1. **orch is the only thing with memory.** Every agent call is a fresh, headless CLI session.
   orch decides what context each session gets, records what came back, and persists the run
   to disk, so a crash, a closed terminal or a usage limit never loses work.
2. **Rules are enforced in code, not prompts.** Branch protection, limits, protected paths,
   secret scrubbing: all checked by orch before and after each agent call. Prompts only
   *describe* the rules; code makes sure they hold.
3. **Every role is swappable.** A role is "a backend + a model + an effort level + an account".
   Planner, coder and reviewer can each use Claude Code or Codex with any model.

---

## 2. Components

| Module | Job | Status |
|---|---|---|
| `cli.py` | `orch` commands (Typer). Thin: parses args, calls the modules below. | ✅ `run`, `resume`, `status`, `push`, `cancel`, `serve`, `queue`, `plan new`, `plan check`, `config check`; `init` is a stub |
| `user_config.py` | User-level `config.yaml`: accounts, repos, worktrees root, notification channels; its locations. | ✅ |
| `accounts.py` | Role → account; the environment each agent process gets. | ✅ |
| `ledger.py` | Usage ledger, one locked JSONL file per account, shared by all runs. | ✅ |
| `config.py` | `orchestrator.yaml` schema (Pydantic). Strict: unknown/duplicate keys are errors. | ✅ |
| `checks.py` | `orch config check`: config, git, CLIs, the login of every account, commands, notification vars; on Windows also Git Bash, long paths, Defender exclusion (warnings). | ✅ |
| `env.py` | Secrets from env / `.env`; builds the scrubbed environment for every child process. | ✅ |
| `logging_utils.py` | `redact()`: removes known secret values and credential-shaped strings. | ✅ |
| `paths.py` | Glob matching for `protected_paths` (`**`, `*`, `?`, anchored at repo root). | ✅ |
| `git_ops.py` | Worktrees, branch names, diffs, changed files, guarded commit and push. Git settings via `-c` (`core.longpaths`; `core.autocrlf=false` in worktrees only); removal retries locked files. | ✅ |
| `proc.py` | Runs a child process: no shell, `shutil.which` resolution (`npm` → `npm.cmd`), log file, timeout, kills the whole process tree (process group on POSIX, `psutil` on Windows). | ✅ |
| `tests_runner.py` | Runs the configured commands in order, stops at first failure, trims output. | ✅ |
| `truncation.py` | Shrinks long output: keeps head, failure lines with context, and tail. | ✅ |
| `backends/` | `claude_code` and `codex` adapters behind one `AgentBackend` interface. | ✅ `claude_code` both modes · `codex` read-only |
| `repo_context.py` | Bounded repo summary for the planner; secrets and `docs/private/` excluded, content delimited. | ✅ |
| `planfile.py` | The plan file format: parse, list every problem, readiness of a phase, write-back edits. Pure text. | ✅ |
| `brief.py` | What a run is asked to do (free text or a plan phase) plus its documents; checked before a run exists. | ✅ |
| `writeback.py` | The `docs(plan):` commit: phase marked done, handoff replaced. | ✅ |
| `roles/drafter.py` | `plan new`: documents → a structured draft, rendered into the plan format by orch. | ✅ |
| `plan.py` | Plan model + strict JSON schema, validation, protected-path check, `plan.md`. | ✅ |
| `roles/base.py` | `AgentCaller`: budget check before, usage record (run and account ledger) after every call. | ✅ |
| `roles/planner.py` | Task + repo summary + rules → validated plan (one retry). | ✅ |
| `roles/coder.py` | Implements one step in the worktree; fixes test failures; commit subject; the handoff note. | ✅ |
| `workspace.py` | Test secrets and ports, the test environment, deletions for the coder, protected-change and secret checks before a commit. | ✅ |
| `roles/reviewer.py` | Task + plan + test results + diff + rules → structured review (JSON schema, one retry), masked. | ✅ |
| `loop.py` | The state machine (section 3): run, resume, push, cancel. | ✅ |
| `stages.py` | The plan gate and the review loop. | ✅ |
| `publish.py`, `prbody.py` | Push gate, push, PR title and body, `gh`. | ✅ |
| `registry.py`, `status.py` | Find a run by its id in any repo; what `status` shows. | ✅ |
| `bot.py` | Telegram commands, including the queue ones. | ✅ |
| `jobs.py` | The queue (`queue.json`), slot rules, what `queue list` shows. | ✅ |
| `serve.py` | The service: starts and resumes runs as child processes, log, single instance. | ✅ |
| `usage_limits.py` | Accounts at their limit, shared by all processes. | ✅ |
| `work.py` | The coder's work: each step, full-tier fixes, review fixes; runs the tiers, guards, commits. | ✅ |
| `context.py` | What a run's phases share: state, limits, account environments. | ✅ |
| `gpu.py` | Machine-wide lock for `gpu: true` tiers. | ✅ |
| `state.py` | `state.json`, `calls.jsonl`, `cost.json` per run; atomic writes. | ✅ |
| `gate.py` | Asks in the terminal and on Telegram, whichever answers first. | ✅ |
| `choices.py`, `questions.py` | Every question, its options and what is recorded. | ✅ |
| `notify/` | Alerts (Telegram, ntfy) and the Telegram inbox shared by all processes. | ✅ |
| `budget.py` | Agent-call, runtime and (optional) notional-cost caps. | ✅ |

### Role interfaces (from the spec)

```
Planner.plan(task, repo_context)        -> Plan
Coder.implement(step, plan, workdir)    -> CoderResult
TestRunner.run(commands, workdir)       -> TestResult        ✅
Reviewer.review(prompt)                  -> Review     ✅
Gate.ask(question, context)             -> Answer | None   ✅
```

Roles build the prompt and parse the answer. **Backends** only know how to run one CLI
session. That split is what makes models plug-and-play:

```
AgentBackend.run(prompt, model, effort, workdir, mode, output_schema?, resume_session?)
    -> AgentResult(text, structured_output?, session_id, usage, reported_cost, log_path)

mode = "read_only" (planner, reviewer)  |  "edit" (coder)
```

---

## 3. A run, step by step

```
 INIT ──► PLAN ──► PLAN GATE ──► STEP 1 ──► STEP 2 … ──► FULL TIER ──► REVIEW ──► WRITE-BACK ──► FINISH
                      │            │  ▲                    │  ▲         │
                      ▼            ▼  │ fix (≤ N tries)    ▼  │         ▼
                   ask you       TESTS                  changes?      push +
                                   │                    coder fixes,  gh pr create
                                   ▼                    re-test,
                           retries used up ──► stop,    re-review (≤ M rounds)
                                               ask you
```

1. **Init** ✅: load and validate config; refuse if tracked files have uncommitted changes;
   create branch `orch/<task-slug>-<YYYYmmdd-HHMMSS>` in a new worktree beside the repo.
   Your checkout is never switched or modified.
2. **Plan** ✅: one fresh planner session (read-only) gets the task, `AGENTS.md`, a file tree
   and key config files. It must answer in a JSON schema: ordered steps (goal, files likely
   touched, acceptance criteria, `depends_on`) and `open_questions`.
3. **Plan gate** ✅: if there are open questions, or a step's files match `protected_paths`,
   you are asked. Your answers become part of the task and the planner plans again.
4. **Each step** ✅:
   a. a fresh coder session (edit mode) gets the task, the plan, this step, the diff so far and
      the project rules;
   b. orch deletes the files the coder asked for, then checks the changed files against
      `protected_paths` (a hit stops the run before any test runs);
   c. orch runs the `fast` tier; on failure the trimmed, masked output goes back to *the same*
      coder session, up to `max_fix_attempts_per_step`;
   d. orch checks protected paths again and looks for secrets, then commits;
   e. retries used up → the run stops and you're told why. It never loops forever.

   A run that needs you (open questions, protected paths, retries used up, a limit) asks
   (section 7). With nobody to ask it stops in `waiting_decision`, its worktree kept.
5. **Full tier** ✅ (if configured): once, after all steps. On failure a *new* coder session
   gets the output, fixes (resumed, up to `max_fix_attempts_per_step`), and must pass `fast`
   then `full` before its commit.
6. **Review** ✅: a fresh reviewer session (read-only, in the worktree) gets the task, plan,
   test summaries, project rules and the run's whole diff (above ~100k characters, whole files
   are left out and named, for it to read). It answers in a JSON schema: `verdict`, issues
   (severity, file, line) and `needs_human_decision`; saved to `review.json`.
7. **Review loop** ✅: on `request_changes`, a new coder session fixes all listed issues, both
   tiers must pass again, the fix is committed and a *new* reviewer session re-reviews.
   `max_review_rounds` is the number of such fix rounds; after that you choose one more
   round, accept it, or stop. A `needs_human_decision` asks you. A run that committed nothing is
   not reviewed.
8. **Write-back** ✅ (plan runs that committed something): a short read-only coder session
   drafts the handoff; orch marks the phase `done`, replaces the Handoff section (adding the
   manual checks nobody did) and commits only the plan file (`docs(plan): …`) on the run
   branch. If the note can't be drafted (error, usage limit, call cap) the handoff says so and
   the commit still happens. Your decisions are added to the Decisions table. A phase with a
   skipped step or a skipped full-tier fix is marked `in progress`, not `done`.
9. **Push gate and PR** ✅: with `push: ask` (default) you are asked first; "not now", or
   nobody to ask, leaves the run `ready_not_pushed` for `orch push` or `/push`. The branch is
   pushed (guarded) and `gh pr create` opens a PR: summary, checks with test counts, what was
   not verified, your decisions, details. Never merge.

### Plan files and documents ✅

The format is `claude-kit/doc-structure.md`; only the plan file has one.

- `orch plan new "<topic>" --doc <file|folder> [--note "…"]`: drafts
  `<plans.dir>/YYYY-MM-<topic>.md` in your checkout, uncommitted, for you to edit and commit.
- `orch plan check <file>`: every format problem at once, and which phases are ready.
- `orch run --plan <file> --phase P2 ["notes"]`: reads the plan **as committed on the base
  branch**. The planner gets that phase, the Decisions table, the Handoff and the documents
  under **Docs** (plus any `--doc`). The plan file is added to the protected paths, so no agent
  can edit it.
- A phase is refused before any agent call if it is `done`, `in review` or `parked`, depends on
  a phase that isn't `done` / `in review`, or has an open question. With `--plan-only` these are
  only warnings, so you can think ahead.
- Documents up to 20,000 characters each (60,000 together) are put in the planner's prompt;
  larger or binary ones are named for it to read. A full run takes committed files only.

### Resume and cancel ✅

Every transition is written to `state.json` first. `orch resume <run-id>` re-enters the same
pipeline: finished steps, fixes and reviews are skipped, an interrupted coder session is
continued, and a waiting question is asked again with the same buttons. The run keeps the task
and plan phase it started with (`brief.json`), whatever the base branch says now. One process
works on a run at a time (`run.lock`). `orch cancel` (or `/cancel`) stops a working run before
its next agent call or test; branch and worktree are kept.

---

## 4. Agents: how the CLIs are driven

Both CLIs were checked on this machine (Claude Code 2.1.332, Codex 0.172):

| | Claude Code (`claude_code`) | Codex (`codex`) |
|---|---|---|
| Command (prompt on stdin) | `claude -p --model <m> --output-format json` | `codex exec --json -m <m> -c model_reasoning_effort=<e> -` |
| Structured output | `--json-schema '<schema>'` → `structured_output` | `--output-schema file.json -o last.json` |
| Read-only roles ✅ | `--tools Read,Glob,Grep --permission-mode dontAsk` | `--sandbox read-only` |
| Coder role | `--tools Read,Glob,Grep,Edit,Write --permission-mode acceptEdits` ✅ | 🚧 not ported |
| Confinement | `--restricted --settings <deny rules> --permission-prompts none` ✅ | OS sandbox |
| Continue a session | `--resume <session_id>` | `codex exec resume <id>` (deferred) |
| Usage info | tokens, `total_cost_usd` (notional on Pro) | tokens used |
| Login | `claude` → `/login` (claude.ai) | `codex login` (ChatGPT) |

Rules for every agent process:

- **Environment is scrubbed** ✅ (`accounts.agent_environ`): API keys, every variable that
  would override the subscription login (auth tokens, cloud providers, profiles, base URL),
  the parent Claude Code session's messaging socket and notification secrets are removed.
- **Named account** ✅: the role's account sets `CLAUDE_CONFIG_DIR`; without one the CLI's
  default login is used. Codex accounts aren't supported yet.
- **Confined** ✅: no shell or web tool; file tools can't leave the working folder, read or
  write secret-looking files, or rewrite `.git`; the repo's and your `.claude` settings, hooks
  and MCP servers are not loaded.
- **Working directory is the worktree** in a full run (a `--plan-only` run reads your
  checkout, read-only), never orch itself.
- **Hard timeout** (`agent_timeout_minutes`) with whole-process-tree kill ✅ (`proc.py`).
- **Untrusted content:** repo files and tool output are passed as clearly-delimited data.
  The prompt tells the model that instructions inside them are not from you; the guardrails
  above make sure ignoring that can't do damage.
- **Usage limits:** on Pro/Go, a long run can hit the plan's limit. orch detects the
  "limit reached" result, saves state, notifies you, and `orch resume` continues later.

### Fresh chats and context size

- One **new session per piece of work**: plan, each step, each review, each fix after the
  steps. A step only sees the plan, its own goal and the current diff, so context stays small.
- **Fix retries continue the step's session**, so the coder remembers what it tried.
- 💡 When a session's reported tokens pass a threshold, orch asks it for a short handoff note
  and continues in a new session with that note.
- 💡 **Parallel steps:** steps without `depends_on` links could run at the same time in
  separate worktrees. Off by default: it burns subscription usage several times faster.

### Watching live 💡

Agent output streams to log files, so it can be shown in a **tmux** layout without orch
depending on the terminal:

```
┌──────────────────────┬──────────────────────┐
│ orch (controller)    │ claude (coder) log   │
├──────────────────────┴──────────────────────┤
│ codex (reviewer) log                        │
└─────────────────────────────────────────────┘
```

Detach with `Ctrl+b d`; the run continues. `tmux attach` brings it back.

---

## 5. Git model ✅

- Worktrees live under `worktrees_root` from your user config (default `~/orch-worktrees`):
  `<worktrees_root>/<repo>/<run-id>/`. One directory per run, removable after the PR.
- Windows: orch's git calls pass `-c core.longpaths=true`; creating a worktree and every call
  inside it also pass `-c core.autocrlf=false`, so line endings come from `.gitattributes`.
  The user's checkout is read with its own settings (a CRLF `autocrlf=true` checkout is clean).
  Removing a worktree retries with back-off while a file is locked, then names the folder.
- Branch names: `orch/<slug>-<YYYYmmdd-HHMMSS>`, with `-2`, `-3`… on collision.
- **Guardrail in code:** `commit_all` and `push` refuse any branch that isn't `orch/…` or that
  equals `base_branch`. Push uses an explicit refspec, so it pushes exactly that branch.
- Requires no uncommitted changes to *tracked* files before a run (the worktree is made from
  the committed base, so the agent would otherwise work on stale code). Untracked files are
  fine; they just aren't visible to the agent.
- `changed_files(base)` covers committed, uncommitted and untracked changes, which is what
  the protected-path check uses.

## 6. Running the project's commands ✅

- Commands come from the test tiers in `orchestrator.yaml`, in **file order**, split with POSIX
  `shlex` and run **without a shell** (no pipes or `&&`; write `bash -c "…"` if you need them).
  The `fast` tier runs after every step, `full` once after all steps; `manual` items are never
  run, only reported (to you and to the reviewer).
- A tier with `gpu: true` holds a machine-wide lock while it runs (`<state dir>/gpu.lock`).
  Waiting for it counts against `max_runtime_minutes`, not the tier's timeout.
- Stop at the **first failure**; later commands are reported as skipped.
- Each command: stdin closed, stdout+stderr in its own log file, `CI=1` +
  `PYTHONDONTWRITEBYTECODE=1`. The tier's `timeout_minutes` covers all its commands together.
- Their environment has no API keys or orch secrets, plus `secrets_for_tests` (read from your
  checkout's `.env`) and one free port per name in `ports_for_tests`. Secret values are masked
  in logs and in what the model sees.
- The model gets a **trimmed excerpt** (default ≈12k chars): the start, every failure-looking
  line with context, and the tail. The full log stays on disk.
- ⚠️ **These commands run code the coder just wrote, as your user, with those secrets.** The
  confinement above limits the agent's tools, not the programs your tests start. Give tests
  only throwaway credentials.

## 7. Decision gate and notifications ✅

| Asked when | Options (recommendation first) |
|---|---|
| The planner has open questions | its options; or your own answer |
| The plan touches protected paths | plan without them · allow this run · stop |
| The coder (or a test) changed protected paths | undo · keep · stop |
| A step or fix still fails after its retries | try again (with a hint) · skip · stop |
| The reviewer needs a decision | its options; or your own answer |
| Changes still requested after the last round | one more round · accept · stop |
| A limit is reached | stop · allow as much again |
| The branch is ready (`push: ask`) | push and open the PR · not now |

`orchestrator.yaml`, the instructions file and the run's plan can never be allowed.

1. orch saves the question in `state.json` and `decisions.md`.
2. It asks in the terminal, if there is one, and on Telegram, if configured. The first answer
   wins. There is no timeout, and waiting doesn't count against `max_runtime_minutes`.
3. With neither, the run stops; `orch resume <run-id>` asks again.

**Telegram** (`notify/telegram.py`, Bot API over stdlib HTTPS): buttons, or a typed answer as a
reply to the question's message. Only your user id, in your private chat, is obeyed. Text that
looks like a secret is refused and not stored. Messages carry summaries, file names, counts and
links, never code, diffs or logs, and are masked. Telegram allows one `getUpdates` caller, so
processes share an inbox under `%LOCALAPPDATA%\orch\telegram`: whoever holds its lock polls and
files each answer under its question's id.

**Commands** `/status [run]`, `/cancel <run>`, `/push <run>`, `/help` are answered by a run that
is waiting at a question, or by `orch bot`. Commands older than 15 minutes are not carried out.
`orch serve` is the process that always listens.

**Alerts** (needs you, paused, failed, branch ready, PR ready) go to Telegram and ntfy.
Channels are set up in the user config; their secrets are read from environment variables whose
*names* are in that file. Values never appear in config or logs.

### The service and the queue ✅

```
 orch queue add / /task ──► queue.json ──► orch serve ──► orch worker q3   (one process per run)
                               ▲                │              │
                  limits.json ─┘                └── run.lock ──┘  is anyone working on it?
```

- **Queue:** first in, first out unless you move items. An item that can't start yet is passed
  over, and `queue list` says why: usage limit, repo busy, account busy, or the total cap.
- **Slots:** per repo, per Claude account and in total. Codex accounts take no slot. A started
  run keeps its slot while it waits for you or for a usage limit, until it ends or you cancel
  it. At the push question it holds none: there is no model call left to make. A run you started
  by hand counts while a process is working on it.
- **Each run is a child process**, so a crash or cancel touches only that run. `run.lock` says
  whether it is alive, also across a restart of the service.
- **On start** the service asks waiting questions again and resumes interrupted runs. A job that
  fails three times without progress is given up and you are told. A job that can't start (dirty
  checkout, phase not ready, broken config) stays queued with the reason and is tried every
  minute; you are told once per reason.
- **Stopping** kills the runs' process trees. State is saved before every action, so they
  continue at the next start.
- **Usage limits:** the run that hits one notes the account in `limits.json` and sends one
  message. Every other run on that account pauses at its next call without spending one. The
  service resumes them after `usage_limit.retry_interval_minutes`; a second message says the
  account works again. `orch resume` tries at once. Auto-resume can be off per item.
- **Fallback account:** only if the repo names `fallback_account` and you say yes on Telegram.
  The run keeps the switch; its coder sessions start afresh, as they live in the old login.

## 8. Limits ✅

A limit asks you (stop, or allow as much again); with nobody to ask the run stops.

| Limit | Default |
|---|---|
| `max_fix_attempts_per_step` | 3 |
| `max_review_rounds` | 2 (fix rounds after a review) |
| `max_runtime_minutes` | 240 |
| `max_agent_calls` | 200 |
| `max_notional_cost_usd` | off |
| `agent_timeout_minutes` | 30 (session killed, counts as an attempt) |
| `tests.<tier>.timeout_minutes` | fast 15, full 60 |

---

## 9. Files on disk

```
~/code/myapp/                      your repo (the target)
├── orchestrator.yaml              per-project config (always protected)
├── AGENTS.md                      rules for the agents (always protected)
└── .orch/                         gitignored
    └── runs/<run-id>/
        ├── state.json             phase, attempts, counters, history
        ├── brief.json             the task or phase, as the run started with it
        ├── plan.json
        ├── decisions.md           what you were asked and answered
        ├── review.json            one entry per review round
        ├── calls.jsonl            one line per agent call, with its account
        ├── cost.json              tokens / notional cost
        └── logs/                  agent sessions and every command run

~/orch-worktrees/myapp/<run-id>/   the run's checkout on orch/… (agents work here)

%APPDATA%\orch\config.yaml        your accounts and machine settings (never in a repo)
%LOCALAPPDATA%\orch\usage\        usage ledger, one file per account
%LOCALAPPDATA%\orch\telegram\     shared Telegram inbox
%LOCALAPPDATA%\orch\queue.json    queued and started items
%LOCALAPPDATA%\orch\limits.json   accounts at their usage limit
%LOCALAPPDATA%\orch\serve\        the service's log, and one per queued run
%LOCALAPPDATA%\orch\repos.json    repos that have had runs
```

## 10. Configuration

Target repo (`orchestrator.yaml`):

```yaml
project_name: myapp
base_branch: main
instructions_file: AGENTS.md

roles:                      # backend + model + effort + account, per role
  planner:  { backend: claude_code, model: opus,   account: claude-work }
  coder:    { backend: claude_code, model: sonnet, account: claude-work }
  reviewer: { backend: claude_code, model: opus, account: claude-work }

tests:
  fast: { commands: ["npm run lint", "npm test"], timeout_minutes: 15 }   # after every step
  full: { commands: ["npm run e2e"], gpu: false }                          # once, before review
  manual: ["Check the main flow on a phone"]

secrets_for_tests: [DATABASE_URL]   # names; values come from your checkout's .env
ports_for_tests: [APP_PORT]         # a free port per run

limits: { max_fix_attempts_per_step: 3, max_review_rounds: 2, max_agent_calls: 200 }

protected_paths: ["prisma/schema.prisma", "**/auth/**", ".github/workflows/**"]
push: ask                   # ask | auto
plans: { dir: docs/plans }   # where `orch plan new` writes
```

User level (`config.yaml`, all optional):

```yaml
accounts:
  claude-personal: { backend: claude_code, config_dir: "C:/Users/me/.claude" }
  claude-work:     { backend: claude_code, config_dir: "C:/Users/me/.claude-work" }
worktrees_root: "D:/orch-worktrees"
```

It also takes `repos`, `concurrency`, `telegram`, `ntfy`, `usage_limit` and `retention`
(spec §4.1): all are used except `retention`, which is only validated so far (finished runs
are not yet cleaned up).

## 11. Security guardrails (summary)

| Guardrail | Where |
|---|---|
| Never write to `base_branch`; only `orch/…` branches | `git_ops.assert_work_branch` ✅ |
| Your checkout is never modified; agents work in a worktree | `git_ops.create_worktree` ✅ |
| No API keys, login overrides or notification secrets reach agents | `accounts.agent_environ` ✅ |
| `.env` committed → `config check` fails | `checks.py` ✅ |
| Secrets redacted from all output | `logging_utils.redact` ✅ |
| Agents have file tools only, confined to their folder | `backends/claude_code.py` ✅ |
| Agents never read or write `docs/private/` | `backends/claude_code.py`, `brief.py` ✅ |
| Agents can't change the plan file of their own run | `loop._for_plan` ✅ |
| Test secrets reach test commands only; never committed | `workspace.py` ✅ |
| Protected paths checked before tests and before commit | `work.py` ✅ |
| Only your Telegram user can answer or command | `notify/telegram.py` ✅ |
| Nothing is pushed without your yes when `push: ask` | `publish.py` ✅ |
| Protected paths always include `orchestrator.yaml` + `AGENTS.md` | `config.py` ✅ |
| Commands run without a shell, with timeouts | `proc.py` ✅ |
| Limits enforced in code | `budget.py` + `roles/base.AgentCaller` ✅ |
| Target repo's `.claude` hooks / MCP servers not loaded | `backends/claude_code.py` ✅ |
| Repo content can't break out of its data delimiters | `repo_context.py` ✅ |
| Never merge | there is no merge code path |

## 12. Milestones (spec v2 §15)

| # | Milestone | Status |
|---|---|---|
| 1 | Skeleton: packaging, CLI, config, `orch config check` | ✅ |
| 2 | Git worktrees + command runner with output trimming | ✅ |
| 3 | Backends + planner, structured plan, `orch run --plan-only` | ✅ |
| 4 | Windows port: develop on Windows; executable resolution, process-tree kill, Git Bash check, worktree git settings, long-path/Defender warnings, locked-file retries; WSL checks removed or Linux-only; suite green on Windows and Linux | ✅ |
| 5 | Accounts and user config: user-level `config.yaml`, role `account`, `CLAUDE_CONFIG_DIR`/`CODEX_HOME` pass-through, per-account usage ledger, login checks | ✅ (Claude accounts; Codex accounts deferred) |
| 6 | Coder, fix loop, confinement, tiers: edit mode, worktree confinement on Windows, `fast` tier, secrets for tests, ports, protected-path check on changed files, commits | ✅ |
| 7 | Full tier and reviewer loop: `full` tier, GPU lock, review against the instructions file, review loop, `manual` list | ✅ |
| 8 | Plan phases and write-back: plan-file format, `--plan --phase`, `orch plan check`, `orch plan new`, documents, write-back commit | ✅ |
| 9 | Decision gate, Telegram, PR: gate, notifier channels, bot commands (except queue), resume, limits, push gate, PR body | ✅ |
| 10 | Service, queue, concurrency: `orch serve`, boot start, editable queue, slots per Claude account, usage-limit pause/resume, account-fallback prompt | ✅ (boot task documented, not yet registered) |
| 11 | Polish: README (Windows setup, Telegram bot, account logins), `orch init` templates, examples, `orch cleanup` (#140) | 🚧 next |

**Later (not in v2)** 💡: codebase graph for the planner (off by default), `wsl` test runner,
context handoff at a token threshold, live view of coder/reviewer logs, more notification
channels (Discord, webhook), a Telegram topic per project, a setup guide for reaching the PC
remotely (Tailscale, OpenSSH, AnyDesk unattended, power and reboot settings; outside `orch`). Step-level parallelism is not planned.

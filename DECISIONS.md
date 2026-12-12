# Design decisions

Decisions made while building `orch` that `ORCHESTRATOR_SPEC.md` did not cover, or that
change it. Each entry: what, and why. Newest milestone at the bottom.

## Milestone 1

1. **The repo root is the orchestrator project.** The spec's `orchestrator/` folder is this repo itself, so there's no extra nesting level.
2. **Build backend: hatchling. Dependencies are pinned exactly, managed with uv** (`uv.lock`, `.python-version`, `[dependency-groups] dev`). This follows claude-kit. Runtime dependencies: `typer`, `pydantic`, `pyyaml`, `python-dotenv`.
3. **Strict config.** Unknown keys and duplicate YAML keys are errors, to catch typos like `limts:`. All problems are reported at once.
4. **Commands run without a shell.** Each command string is split with `shlex` (POSIX rules) and run as an argument list. Pipes, `&&` and redirects aren't interpreted. If you need them, write it explicitly, e.g. `bash -c "a && b"`. This keeps behaviour identical on Linux, macOS and WSL and avoids shell injection. On native Windows, quote paths or use forward slashes, since `\` is an escape character.
5. **Commands run in the order they appear in YAML.** Any names are allowed. At least one command is required.
6. **Always protected:** `orchestrator.yaml` and the configured `instructions_file`, even if not listed. Protected paths and `instructions_file` must be relative paths inside the repo.
7. **Secrets:** process environment takes precedence over `.env`. Values from `.env` are never copied into `os.environ`. `config check` reports only *where* a variable is set, never its value. A `.env` tracked by git is a failure. Output passes through `redact()`, which removes known values and credential-shaped strings.
8. **Notifications:** `notifications.method` takes one channel or a list. Channels: `console`, `desktop`, `ntfy` (default recommendation for phone pings), `discord`, `telegram`, `webhook`. The config holds only the *names* of the environment variables containing URLs and tokens. Email from the spec is deferred until it's actually built. Delivery is implemented in milestone 6.
9. **`orch config check` exit codes:** 0 when there are no failures (warnings allowed), 1 otherwise. Stub commands exit 2.
10. **Repo discovery:** commands act on the nearest ancestor directory containing `.git`, or on `--repo/-C PATH`.

## Subscriptions instead of APIs (2026-11-30, replaces spec §3 "Models" and §8 "cost")

11. **Every role runs as a headless CLI session on the user's subscription.** Claude Code (`claude -p`, Claude Pro) and Codex (`codex exec`, ChatGPT Go). Both were verified on this machine: `claude-opus-5-5`, `claude-sonnet-5-5` and `gpt-6-luna` all returned schema-valid JSON. The user asked not to use the APIs. The Anthropic/OpenAI SDKs are not dependencies. An API backend can be added later behind the same `AgentBackend` interface.
12. **Config shape:** each role is `{backend: claude_code | codex, model, reasoning_effort?}`. The spec's `provider` key is gone and is rejected if used. Any role can use either backend, including a Codex coder or a Claude reviewer. Model IDs and effort are passed to the CLI unchanged, so a new model needs no code change. Codex roles default to effort `medium`. Claude Code roles keep Claude Code's default.
13. **Defaults:** planner Claude Opus, coder Claude Sonnet, reviewer Codex `gpt-6-luna` at `medium`.
14. **API keys are stripped from every child process:** `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `CODEX_API_KEY`. If present, the CLIs bill the API instead of the subscription. `config check` warns if they're set, and checks that each CLI is logged in with a subscription (Claude `authMethod: claude.ai`, Codex "Logged in using ChatGPT").
15. **The budget becomes usage caps.** New `max_agent_calls` (default 40), `agent_timeout_minutes` (30) and `command_timeout_minutes` (20). `max_total_cost_usd` is optional and off by default. When set, it caps the *notional* cost Claude Code reports, since nothing is billed per call on a subscription. Removed: per-model `pricing`, `count_coder_cost`.
16. **Usage limits:** hitting a plan's limit is treated like any other cap. Save state, notify, `orch resume` later (milestone 6).

## Platform (2026-11-30)

17. **Runtime is WSL2 (Ubuntu 24.04), code lives in the Linux filesystem** (`~/code/…`, not `/mnt/d/…`). `/mnt` drives are 5–10× slower for git and npm and cause line-ending and permission issues. The code stays cross-platform (argument-list `subprocess`, `pathlib`). CI runs on Linux, macOS and Windows.
18. **LF line endings everywhere** (`.gitattributes: * text=auto eol=lf`). There's one check command, `uv run python scripts/check.py`, which runs lint, format, mypy and pytest, as in CI. This follows claude-kit.

## Milestone 2

19. **Worktrees go in a sibling directory,** `../<repo>-orch-worktrees/<run-id>`, so your checkout is never switched or modified. Override with `worktree_root` (relative to the repo, or absolute).
20. **Branch name:** `orch/<slug>-<YYYYmmdd-HHMMSS>`, with `-2`, `-3`… on collision. The slug is ASCII, lowercase, at most 40 characters, and cut at a word boundary.
21. **Clean-state rule:** a run is refused if *tracked* files have uncommitted changes, because the worktree is created from the committed base. Untracked files are allowed.
22. **Write guardrail in code:** `commit_all` and `push` raise `GuardrailError` unless the branch starts with `orch/` and isn't `base_branch`. Push uses an explicit `refs/heads/X:refs/heads/X` refspec. Removing a worktree keeps its branch.
23. **Protected-path globs are anchored at the repo root.** `*` and `?` stay within one path segment, `**` matches any number of directories, and a trailing `/` means the whole directory. `[...]` is literal. This is simpler and more predictable than gitignore semantics: write `**/x` to match at any depth.
24. **The command runner stops at the first failure.** Later commands are reported as `skipped`, which saves time and gives the coder one clear failure to fix. stdin is closed, stdout and stderr are interleaved into one log file per command, and on timeout the whole process tree is killed (process group on POSIX, `taskkill /T` on Windows).
25. **Every command gets `CI=1` and `PYTHONDONTWRITEBYTECODE=1`** unless your env overrides them. `CI` stops test tools from entering watch mode or prompting. No bytecode fixes a bug the smoke test found: a stale `.pyc` (same size, same timestamp second) made a fixed module keep failing, and `__pycache__` got committed.
26. **`config check` fails if a CLI resolves to a Windows binary** (`/mnt/<drive>/…`) inside WSL. WSL appends the Windows PATH, so in non-interactive shells `codex` resolved to the Windows npm shim, which can't run. Found by the smoke test.
27. **Known limitation:** `commit_all` stages everything that isn't gitignored. A target repo needs a proper `.gitignore` for build output. Milestone 4 will show the coder's changed files and check them against protected paths before committing.
28. **Output trimming** (default about 12,000 characters for the model): strip ANSI codes and carriage-return progress bars, clip lines to 400 characters, then keep the head (15%), the tail (40%) and failure-looking lines with 2 lines before and 4 after, using what's left. Gaps are marked `[... N lines omitted ...]`. Full logs stay on disk. Huge logs are read as head plus tail (4 MB maximum).

## Milestone 3

Verified on this machine against Claude Code 2.1.332 and codex-cli 0.172.0 before coding.

29. **Prompts always go on stdin**, never in argv. Claude's variadic `--tools`/`--disallowedTools` flags swallowed a trailing prompt argument, and Linux caps a single argument at 128 KB, which a diff can easily exceed. Codex reads the prompt from stdin when the prompt argument is `-`.
30. **Claude read-only mode:** `--tools Read,Glob,Grep --permission-mode dontAsk`. Write, edit and shell tools aren't loaded in the session at all, and anything else is refused without a prompt. It also passes `--setting-sources user --strict-mcp-config`: the target repo's own `.claude/` settings (which can define hooks that run commands) and its `.mcp.json` servers are untrusted repo content, so they aren't loaded. `CLAUDE.md` is still read. Verified with a real session: it read a file, and it could not create one.
31. **Codex read-only mode:** `codex exec --json --sandbox read-only --output-schema FILE -o FILE -`. The session ID comes from `thread.started`, token usage is summed over `turn.completed` events, and the final answer is read from the `-o` file. Verified: commands could read, and the OS sandbox blocked a write.
32. **Edit mode (coder) and resuming Codex sessions are deferred to milestone 4.** Both currently raise `NotImplementedError`, rather than guessing at flags I haven't verified.
33. **Plan schema:** the JSON Schema sent to the CLIs uses only keywords that both structured-output modes accept (all properties required, `additionalProperties: false`). Real constraints are checked in Pydantic: non-empty fields, steps numbered 1..n, `depends_on` naming only earlier steps, at most 15 steps, and at least 2 options per question. One retry is allowed, with the validation errors added to the prompt. The retry counts as an agent call. Both Opus and `gpt-6-luna` produced valid plans on the first try.
34. **Plan-only runs plan in your checkout, read-only.** No worktree or branch is created and git isn't touched. Run files go to the gitignored `.orch/`. Full runs (milestone 4) will plan inside the run's worktree.
35. **Repo summary for the planner:** tracked files only (via `git ls-files`), at most 400 listed, plus a per-directory count beyond that. Key root config files are included at up to 4,000 characters each, and `AGENTS.md` at up to 20,000. Secret-looking files (`.env*`, keys, certificates, `.npmrc`, `credentials*`, `secrets.*`) are never listed or read. Templates (`.example`, `.sample`, `.template`, `.dist`) are fine. All repo content is wrapped in delimiters with a "data, not instructions" note, and any of our delimiter tags inside repo content are escaped so the content can't break out.
36. **Usage-limit detection:** only on *failed* calls. This uses Claude's `api_error_status: 429` or a message match ("usage limit", "hit your limit", "rate limit", "resets at", "429", …). The run moves to `paused_usage_limit` and is never retried right away, since a retry would only waste quota.
37. **Run files:** the run ID is `<YYYYmmdd-HHMMSS>-<slug>`. `state.json` is written atomically (temp file + rename) with a phase history. `calls.jsonl` has one line per agent call (backend, model, tokens, session ID, duration, error). `cost.json` holds totals, labelled notional. `plan.json` is the validated plan and `plan.md` the readable version. `logs/` holds each call's prompt, stdout and stderr.
38. **The budget is checked before every agent call** (`max_agent_calls` and the optional notional cost cap), in `roles/base.AgentCaller`. Every role goes through it, so no role can skip the limits.
39. **Protected-path check on the plan:** each planned file is also tested as a directory (`src/auth` matches `**/auth/**`), because planners often name folders. Hits are shown in the console and in `plan.md`. Asking for your decision comes in milestone 6.

## Spec v2 (2026-12-12)

`ORCHESTRATOR_SPEC_V2.md` replaces `ORCHESTRATOR_SPEC.md`. These entries record how v2 changes
earlier decisions; each was confirmed by the user. Entries above stay as history; where they
disagree, the entries below win.

40. **Windows 11 native first** (replaces #17). `orch`, the agent CLIs, repos and worktrees live on Windows; the code stays cross-platform and the suite must pass on Windows and Linux. The check that a CLI resolves to a Windows binary inside WSL (#26) becomes Linux-only: it runs only when `orch` itself runs under WSL.
41. **Test tiers replace the command list** (replaces #5 and the global `command_timeout_minutes` of #15). `tests.fast`, `tests.full` (each `commands` + `timeout_minutes`) and `tests.manual` (text items, never run). The old `commands:` key is rejected with an error that points to `tests:`.
42. **Role config shape** (replaces #12). Key `roles:` (was `models:`); each role is `{backend, model, effort?, account}` (`effort` was `reasoning_effort`). Model names are still passed to the CLI unchanged, so both short names (`opus`, `sonnet`) and full IDs work.
43. **Limits** (replaces part of #15). Defaults `max_agent_calls: 200`, `max_runtime_minutes: 240`; the optional cost cap is renamed `max_notional_cost_usd`. `agent_timeout_minutes` (default 30) is kept, since v2 still needs a per-session timeout.
44. **One worktree root in the user config** (replaces #19). `worktrees_root` in the user-level `config.yaml`; runs go to `<worktrees_root>/<repo>/<run-id>`. The per-repo `worktree_root` key is removed.
45. **Notifications** (replaces #8). Channels are `console`, `telegram` (two-way) and `ntfy` (one-way), configured in the user config by env-var name only. `desktop` is dropped; Discord and webhook come later behind the same notifier interface. The per-project `notifications:` key is removed.
46. **Usage limits pause and resume on their own** (replaces #16). When an account hits its limit, every run on it moves to `paused_usage_limit` with one message; it resumes at the reported reset time, or after `usage_limit.retry_interval_minutes`, with one message. **Auto-resume is on by default and can be switched off per task** (when queuing it, or later for that run); such a run stays paused until resumed by hand.
47. **Process-tree kill on Windows uses `psutil`** (replaces the `taskkill /T` part of #24). One small, widely used dependency with tested tree walking, simpler than calling Windows Job Object APIs directly. POSIX keeps process groups.
48. **Claude Code settings per account** (extends #30). `--setting-sources user` will read the account's `CLAUDE_CONFIG_DIR`, not `~/.claude`. Confirm this against the real CLI in milestone 5, together with the `--settings` file that confines the agent.
49. **Claude Code only, for now.** New work (Windows port, accounts, confinement, coder, tiers) targets the `claude_code` backend only. The existing Codex backend stays as built (read-only, Linux-verified) but is not ported, confined or extended until the user brings it back into scope. The v2 Codex checks (sandbox on Windows, `CODEX_HOME`) are deferred with it.

## Milestone 4: Windows port (2026-12-12)

Verified on this PC (Windows 10 22H2, build 19045; Git for Windows 2.56.0, Claude Code 2.1.346,
uv, Python 3.12 via `.python-version`) and against the Claude Code setup and settings docs.

50. **Development moved to `D:\code`.** Both repos were cloned from WSL with Windows git (nothing pushed); the orch clone's `origin` points at GitHub again, the demo repo has no remote. Both clones have `core.autocrlf=false` locally. The demo repo, which has no `.gitattributes`, had been checked out with CRLF by Git for Windows' system-wide `autocrlf=true` and was checked out again as LF.
51. **Git settings are passed with `-c`, never written to the user's config** (spec §3.1). `core.longpaths=true` on every orch git call; `core.autocrlf=false` only for creating a worktree and for calls inside it (`Git(..., worktree=True)`, `Worktree.git()`). Not for the user's checkout: a real `autocrlf=true` checkout there has CRLF files that, read with `autocrlf=false`, all look modified, so every run would be refused as dirty. Found by the Windows test run; there is a test for it.
52. **Executables are resolved with `shutil.which`** (`npm` → `npm.cmd`), now including `git`. A relative program path without an extension also tries each `PATHEXT` suffix (`node_modules/.bin/tsc` → `tsc.cmd`). Note: `.cmd`/`.bat` shims are run by `cmd.exe`, which applies its own quoting. That is fine for the repo's own test commands; agent CLIs must be real executables (`claude.exe` is). Codex is an npm `.cmd` shim, one more reason it is deferred (#49).
53. **Process-tree kill on Windows: `psutil`** (dependency `psutil==7.2.2`, dev `types-psutil`; see #47). The tree is collected before anything is killed (children can't be found once the root is gone), terminated, then killed after a 5 s grace. The grandchild-kill test now runs on Windows too.
54. **Worktree removal retries with back-off** (0.5, 1, 2, 4, 8 s) when a file is locked, then raises `WorktreeLockedError` naming the folder and the likely cause. If git has already unregistered a worktree but left files behind, the folder is deleted. A Windows-only test holds a real file open during removal.
55. **Git Bash is a warning, not a failure** (changes spec §3.1 "needs"). The Claude Code docs say Git for Windows is recommended, not required: without it Claude Code uses PowerShell, and `CLAUDE_CODE_GIT_BASH_PATH` points it at `bash.exe`. `config check` looks for that variable (a set but missing path fails), otherwise for `<Git>\bin\bash.exe` next to `git.exe`, never `bash` on PATH, which on Windows is often `System32\bash.exe` (WSL).
56. **Long paths and Defender are warnings with the fix printed.** Long paths are read from the registry (`LongPathsEnabled`). Defender exclusions need admin rights to read (`N/A: Must be an administrator`), so without admin the check warns and prints the `Add-MpPreference -ExclusionPath` command for the worktrees folder.
57. **The WSL "Windows binary" check (#26) runs only under WSL** (detected from the kernel release or `WSL_DISTRO_NAME`). On plain Linux, `/mnt/c/...` is just a folder.
58. **Fake agent CLIs in tests run as `[python, script.py]`**, not through a shebang, so they also run on Windows. The backends accept a command prefix (`executable: str | Sequence[str]`). No test is skipped on Windows any more; two Windows-only tests are skipped on Linux.
59. **The test tier `runner` field (spec §3.1) comes with the tiers in milestone 6**, because the tier config doesn't exist yet. Only `native` will be accepted.
60. **Linux checks from Windows development:** run in WSL against the same folder with a separate environment (`UV_PROJECT_ENVIRONMENT=~/.venvs/orch-linux`) so the Windows `.venv` isn't touched, and in CI (`ubuntu-latest`, plus `windows-latest` and `macos-latest`, already configured). Once WSL is cleaned up (user's request, after this milestone), Linux is covered by CI only.

## Milestone 5: accounts and user config (2026-12-12)

Checked against Claude Code 2.1.346 (real CLI, two Pro logins on this PC) and its authentication,
settings, permissions and env-var docs.

61. **User config location:** `%APPDATA%\orch\config.yaml`, elsewhere the XDG config dir. `ORCH_CONFIG` points somewhere else (used for tests and trial setups; a path that doesn't exist is an error). A missing default file means all defaults. All of spec §4.1 is validated now; queue, Telegram, usage-limit and retention settings take effect in milestones 9–10.
62. **`account` is optional per role.** Without it orch leaves the CLI's default login alone, and the ledger calls it `default-<backend>`. This keeps one-account setups and the Codex reviewer default working with no user config.
63. **Account rules:** names are letters, digits, `-`, `_` (they become file names), `default-` is reserved, and two accounts may not share a `config_dir`. A role naming an unknown account, an account of the other backend, or an account whose folder doesn't exist is refused before a run is created, so a CLI is never started on an empty config folder.
64. **Codex accounts are accepted in the user config but can't be used by a role yet** (#49): `CODEX_HOME` is not set, and naming one is an error rather than silently using another login. This is a narrowing of the milestone 5 row in spec §15.
65. **`CLAUDE_CONFIG_DIR` verified:** `claude auth status` reports the folder as `configDirectory`, the session transcript is written under it, and its `settings.json` is loaded with `--setting-sources user`. `config check` fails if the reported folder differs, and warns if two accounts turn out to be one login (compared, never printed).
66. **More than API keys is stripped from agents** (extends #14). Claude Code ranks these above the subscription login or redirects with them: `CLAUDE_CODE_USE_BEDROCK/VERTEX/FOUNDRY`, `ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_PROFILE`, `ANTHROPIC_FEDERATION_RULE_ID`, `ANTHROPIC_ORGANIZATION_ID`, `ANTHROPIC_BASE_URL`. Also `CLAUDE_CODE_MESSAGING_SOCKET/TOKEN`, so an agent can't message a Claude Code session that started orch. Names are matched without case on Windows. Not covered: an `apiKeyHelper` or `env` block in an account's own `settings.json`, or an active Anthropic profile; `config check` shows these as a non-subscription login.
67. **Usage ledger:** `<state dir>/usage/<account>.jsonl` (`%LOCALAPPDATA%\orch`, elsewhere XDG state), one line per call with run id, role, account, model, start, end, outcome and tokens.
68. **New dependency `filelock==4.5.1`:** cross-platform file locking for the ledger (and later the queue); the standard library needs separate Windows and POSIX code.
69. **Renames from spec v2 done now** (#42, #44, #45): `models:` → `roles:`, `reasoning_effort` → `effort`, per-repo `worktree_root` → user `worktrees_root`, per-repo `notifications:` → user `telegram:` / `ntfy:`. Old keys are rejected with a hint. `worktrees_root` defaults to `~/orch-worktrees`. The limit renames (#43) and test tiers (#41) are still to come.
70. **Settings for confinement (for milestone 6, confirms #48).** With the real CLI, `--settings` applies alongside `--setting-sources user`, and the target repo's `.claude/settings.json` is not applied (its deny rule had no effect). `{"permissions": {"deny": ["Read(.env*)"], "blockReadsOutsideWorkingDirectories": true}}` blocked both a `.env` and a file outside the working folder. **Without it the read-only planner can read `.env` in the working folder** (verified), which matters for plan-only runs in your checkout until milestone 6.
71. **Git Bash lookup** also handles `ucrt64` and `clangarm64` installs (fixes a false warning from #55). "You've hit your 5-hour limit" is recognised as a usage limit by its text, not only by the 429 status.
72. **WSL cleaned** (2026-12-12, user's request): Claude Code, Codex, their logins, the `gh` login, nvm/node, uv, caches and the old repo copies are gone. Linux is now checked only by CI (see #60); the last local Linux run was milestone 5 (342 passed, 2 skipped).


## Milestone 6: coder, fix loop, confinement, fast tier (2026-12-12)

Checked against Claude Code 2.1.346 with real calls in throwaway folders.

73. **No agent gets a shell or web tool.** Read-only roles have `Read,Glob,Grep`; the coder adds `Edit,Write`. The path rules below don't limit shell commands, so a shell would undo spec §6.2. orch runs the tests itself. Consequence: the coder can't run commands or install packages, so a new dependency only reaches a lockfile if a fast-tier command (e.g. `npm install`) writes it.
74. **Every Claude role runs with `--restricted` plus `--settings`** (replaces the `--setting-sources user` of #30 and #48). `--restricted` confines file tools to the working folder, ignores user, project and local settings (so no hooks from either) and blocks writes to tool-configuration files; in the probe `.vscode/`, `.husky/` and `.mcp.json` were blocked, while `package.json`, other JSON, YAML, `.gitignore`, `.gitattributes`, `.github/workflows/` and `CLAUDE.md` could be written. The settings add `blockReadsOutsideWorkingDirectories`, `blockWritesOutsideWorkingDirectories` and deny rules for secret-looking files (spec §6.2) and `.git`. `--permission-prompts none` denies anything that would prompt. The account login (`CLAUDE_CONFIG_DIR`) still applies on the default login; a named account with `--restricted` is not yet verified.
75. **`.env*` is denied as the spec says, which includes `.env.example`:** the coder can't update it.
76. **The coder has no delete tool,** so it answers with `delete_files` and orch deletes them, refusing anything outside the worktree, folders, git's files, secrets files and protected paths. A file already gone is ignored: a fix answer repeats the whole step's list, which cost one attempt in the first real run.
77. **Test secrets come only from the repo's main checkout `.env`** (user's decision; narrows spec §6.3, which also allowed user secrets). The process environment does not count. A missing one stops the run before it starts. Values are masked in test logs, excerpts, prompts and messages; orch refuses to commit a changed file that contains one, or any secrets-looking file. API-key and login-override names are rejected in `secrets_for_tests` and `ports_for_tests`.
78. **Until the decision gate exists, a run that needs you stops** (user's decision): open questions or protected paths in the plan, a protected path changed, retries used up, a call or runtime limit. State is `waiting_decision` (renamed from `awaiting_decision`, as in spec §8), nothing of the unfinished step is committed, the worktree is kept, and `orch run` exits with code 3. There is no resume yet.
79. **Protected paths are checked after each coder call and again after the tests,** against the commit the step started from, ignoring letter case (on Windows `agents.md` is `AGENTS.md`).
80. **A tier's `timeout_minutes` covers all its commands together**, not each one. The fast tier defaults to 15 minutes, full to 60. `full` and `manual` are validated now and used in milestone 7.
81. **Commit messages:** only the first line of the coder's message is used, so trailers can't get in. If it isn't a clean Conventional Commit (≤ 72 characters, no attribution wording), orch writes `feat: <step title>`. `git commit` runs with API keys and notification secrets removed, since repo hooks run then.
82. **A failed coder call (timeout, error, invalid answer) counts as an attempt.** The next attempt resumes the same session if there is one.
83. **The default reviewer is Claude Code `claude-opus-5-5`** (user's decision; replaces the Codex `gpt-6-luna` default of #13 and spec §1). Codex is out of scope (#49), and its backend is not confined on Windows. A repo can still name `codex` for the reviewer. To be revisited when Codex is back.

## Milestone 7: full tier and reviewer loop (2026-12-12)

84. **`max_review_rounds` counts fix rounds,** like `max_fix_attempts_per_step`: with N there are up to N+1 reviews, and 0 means review once and stop if changes are requested.
85. **Fixes after the steps are their own work and commit.** A failed full tier or a review starts a new coder session (retries resume it), must pass `fast` and then `full` again, and is committed separately. A full-tier failure allows `max_fix_attempts_per_step` sessions (all are fixes); a review fix allows one more, like a step. Fallback subjects: `fix: make the full test tier pass`, `fix: address review comments`.
86. **All of a review's issues go to the coder,** minor ones included, once it requests changes. Minor issues on an approval are only reported.
87. **A review must be consistent:** `request_changes` needs an issue and `approve` can't carry a blocker, unless it asks for a decision. Otherwise it is retried once, like a plan; then the run is `failed`.
88. **`needs_human_decision` uses the planner's question shape** (question, options, recommendation, why), so the milestone 9 gate handles both alike. It stops the run even with `approve`.
89. **A run that committed nothing runs neither the full tier nor a review.**
90. **The reviewer's diff is capped at 100,000 characters by leaving out whole files,** which are named so it can read them.
91. **The review is masked as it is parsed,** because the reviewer can read files the tests left in the worktree.
92. **The GPU lock is one file in the user's state folder** (`%LOCALAPPDATA%\orch\gpu.lock`): machine-wide for the user `orch` runs as. Waiting for it is bounded by the run's remaining time.
93. **A repo may still name `codex` as reviewer in a full run** (user's decision). It is not confined on Windows; testing and confining it is future work, together with the rest of #49.
94. **The planner must be able to take any project document as input** (user's requirement for milestone 8): technical specs, tech stack, feature list, product scope, research notes. Plans are written from these and from conversations with an AI.
95. **`orch` also drafts plan files** (`orch plan new`) from the project's documents, for the user to review, edit and commit (user's decision; goes beyond spec §1, where plans are written in chat). Part of milestone 8.
96. **The standard doc structure and plan format are `claude-kit/doc-structure.md`** (agreed by the user). Only the plan file has a fixed format; this is what spec §7.3 asked to agree.

## Milestone 8: plan phases, write-back, plan drafts (2026-12-12)

97. **Write-back marks the phase `done`** (user's decision). The row reaches the base branch only if the PR is merged, so it is true there without a manual edit.
98. **A phase that isn't ready refuses a full run and only warns with `--plan-only`** (user's decision: they also want to think about later scope). Not ready: `done`, `in review` or `parked`; a dependency not `done` / `in review`; an open question naming the phase in `Needed by`. `orch plan new` is never restricted by this.
99. **`--phase` takes the plan's ID** (`P2`, `P3a`; `2` means `P2`). Free text given with `--plan` is added to the phase as notes from the user.
100. **A full run reads the plan and documents from the base branch**, as that is all its worktree has. Plan-only, `plan new` and `plan check` read your checkout.
101. **The plan file is a protected path for its own run,** so only orch changes it. The write-back commits that one file, not whatever tests left in the worktree. It isn't reviewed: orch's edit is deterministic.
102. **The coder's handoff is three lists in a JSON schema** (done, not verified, next), from a new read-only session. orch writes the Markdown, so the note can't break the format. It never fails the run: on an error, usage limit or cap, the handoff says it couldn't be drafted.
103. **Nothing committed means no write-back** (and, as in #89, no review): the phase stays as it was.
104. **Decision rows are not written yet.** `record_phase_done` can add them; there is nothing to add until the milestone 9 gate records decisions.
105. **`plan new` answers in a JSON schema and orch renders the file** with IDs `P1`…, so every draft passes `plan check`. It is written uncommitted into your checkout (the one thing orch writes there besides `.orch/`) and never overwrites. `plans.dir` (spec §4.2) is now in the config.
106. **`docs/private/` is denied to every agent** (Read and Edit), left out of the file list, and refused as `--doc` or in **Docs**. Verified with Claude Code 2.1.346: `Read`, a targeted `Grep`, and a repo-wide `Grep` and `Glob` did not reveal the file.
107. **Documents are embedded up to 20,000 characters each and 60,000 together;** bigger and binary files are named for the agent to read. A folder means all its files.

## Before milestone 9 (2026-12-12)

108. **One private Telegram chat for all projects** (user's decision), with room for topics later. Every message names the run, repo and phase or task; a button answers only its own question, and a typed answer must be a reply to it. So that topics (e.g. one per repo, in a group) can be added without touching the loop, the notifier is given each message's repo and run, and only the Telegram channel decides where it goes.
109. **Remote access to the PC is for later** (user's decision): getting the MVP running comes first. It is listed under Later in the spec (§15) and `ARCHITECTURE.md`, and is not part of `orch` itself.

## Milestone 9: decision gate, Telegram, resume, push and PR (2026-12-12)

Checked against the Telegram Bot API and ntfy docs, `gh` 2.106.1 and the real bot.

110. **The run's own process waits at the gate,** for the terminal and Telegram at once; the first answer wins and nothing times out. With neither (no terminal, no Telegram) it stops in `waiting_decision`, and `orch resume` asks again with the same question id, so an old button still counts.
111. **One Telegram poller per user.** `getUpdates` allows one caller, so processes share a lock and an inbox folder; whoever polls files each answer under its question's id. Offsets are saved before acting, so a command runs at most once.
112. **`orch bot` answers commands until `orch serve` exists** (milestone 10); a run waiting at a question answers them too. `/task` and `/phase` queue work, so they come with the queue. Commands older than 15 minutes are ignored: a `/push` from hours ago must not act now.
113. **Telegram and ntfy use the standard library** (`urllib`), so no new dependency. ntfy messages are published as JSON, which allows any title.
114. **A new answer at the plan gate means a new plan** (one more planner call): the old plan was made without it. Answers are added to the task for every later role.
115. **"Allow" for a protected path covers the named files for that run only.** `orchestrator.yaml`, the instructions file and the run's plan can never be allowed (spec §13).
116. **Retries used up: try again (a typed reply is a hint to the coder), skip, or stop.** Skipping discards the unit's uncommitted changes and keeps a copy in the run's logs. "Stop" at any gate marks the run `cancelled`; it can still be resumed.
117. **After the last review round: one more round, accept, or stop.** A reviewer question you already answered is not asked again and doesn't force another review.
118. **A phase with a skipped step or a skipped full-tier fix is written back as `in progress`** (extends #97, which covers finished phases). Accepted review issues leave it `done`, and the handoff lists them.
119. **At a limit the recommendation is to stop;** "allow more" adds the configured amount again. Time spent waiting for you, or with no process running, doesn't count against `max_runtime_minutes`.
120. **A resumed run keeps the task and phase it started with** (`brief.json`), even if the plan changed on the base branch since. Its worktree is from that commit; the difference surfaces in the PR.
121. **Push:** `push: ask` (default) or `auto` in `orchestrator.yaml`. "Not now", nobody to ask, no `origin` remote or a failed push leave the run `ready_not_pushed`. Once you said yes and the branch is pushed, retrying the PR doesn't ask again.
122. **PR checks show test counts** read from the runner's last "N passed" or "Ran N tests" line, only numbers, not log text.
123. **Cancel stops a working run before its next agent call or test;** a session already running finishes first.
124. **Not in this milestone:** asking for a missing test secret through the gate (spec §6.4) is still a config error before the run starts, and usage-limit auto-resume and account fallback are milestone 10. Both need the service.

## Milestone 10: service, queue, concurrency (2026-12-12)

125. **Each run of `orch serve` is a child process** (`python -m orch worker <item>`), not a thread: a crash or cancel touches one run, and `run.lock` shows whether it is alive, also after the service restarts. The child has no timeout (it may wait for you), an exception to "every subprocess has a timeout". It gets the environment minus API keys, login overrides and session sockets; it keeps the notification secrets, as it is orch itself.
126. **`orch bot` is removed;** `serve` replaces it (#112). Without Telegram, `serve` still runs the queue.
127. **The queue is `<state dir>/queue.json`** (spec §11.2): waiting items and started ones. Any orch process edits it under a lock. An unreadable file is reported, never overwritten. Ids `q1`, `q2`… are not reused.
128. **A started item keeps its slot until its run ends** (`done`, `failed`, `cancelled`, `ready_not_pushed`), also while it waits for you, the push question included, or for a usage limit (spec §11.3). A run started by hand counts only while a process works on it, so an old stopped run never blocks the queue. `orch run` itself is not held back by slots. *(The push question: changed by #138.)*
129. **A later item may pass a blocked one,** so a busy repo doesn't idle the other account.
130. **A job that can't start is removed,** with the reason sent to you (dirty checkout, phase not ready, broken config). It is checked when queued too (config, accounts, plan file, phase id), but readiness is checked when it starts, against the base branch. *(Removal: changed by #139.)*
131. **Only repos under `repos:` in the user config can be queued from Telegram;** the CLI queues the repo you are in.
132. **A crashed run is resumed; after three failures without progress it is given up.** On start the service resumes interrupted runs and asks waiting questions again. A run of yours interrupted by hand (`orch run`, then Ctrl+C) is never picked up.
133. **Usage limits are kept per account in `limits.json`.** While one is noted, no call is made on that account: other runs pause without spending a call. One message when it is found, one when a call works again. `orch resume` tries at once; the service waits the interval.
134. **A reset time is not read from the CLI's message** (spec §5.3 allows "if reported"): its format hasn't been seen for real, so only `retry_interval_minutes` is used.
135. **The fallback question is asked by the service, once per run,** after the run has paused, so nothing blocks: if the limit lifts first, the run continues on its own account. Only a button press switches. The run keeps the switch (`account_overrides`), and unfinished coder sessions start afresh, since a session lives in its login's folder. Without Telegram there is no fallback.
136. **Boot start is a Task Scheduler task** with "run whether logged on or not" (needs the Windows password), triggered at boot and every 5 minutes with `IgnoreNew`, which restarts a stopped service. orch doesn't register it; the README has the commands.
137. **State files are replaced with a short retry on Windows,** where a file open for reading can't be replaced; the service reads state while runs write it.
138. **A run at the push question holds no slot** (your call; spec §11.3 asked to raise this). Its work is finished and the push calls no model, so the next item of that repo or account starts. It stays in the queue's started items and can still be answered. A decision or usage-limit wait keeps the slot as before. A queued phase that needs the unmerged one can't start yet and waits (#139).
139. **A job that can't start stays queued** (your call), in its place, with the reason shown by `queue list`. It is tried again every minute, without any model call; you are told once per reason, and `/remove` drops it. Later items may pass it (#129).
140. **`orch cleanup` and `retention.keep_finished_runs_days` (spec §12) join milestone 11** (your call). Cleaning is a dry run unless asked to delete.

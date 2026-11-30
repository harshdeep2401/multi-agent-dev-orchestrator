# Design decisions

Decisions made while building `orch` that `ORCHESTRATOR_SPEC.md` did not cover.
Newest at the bottom. Each entry: what, and why.

## Milestone 1

1. **The repo root is the orchestrator project.** The spec's `orchestrator/` folder is this repo itself, so there's no extra nesting level.
2. **Build backend: hatchling. Dependencies are pinned exactly (`==`).** Runtime dependencies are `typer`, `pydantic`, `pyyaml` and `python-dotenv`. Provider SDKs (`anthropic`, `openai`) are added only in the milestone that uses them, keeping the skeleton minimal.
3. **Models are plug-and-play.** Each role has `provider`, `model`, optional `reasoning_effort`, `max_output_tokens` and `pricing`. The planner and reviewer can use either provider (`anthropic` or `openai`). The coder must be `anthropic`, because it runs through Claude Code (`claude -p`). Model IDs are free strings, not an allow-list, so a new model needs no code change.
4. **`reasoning_effort` is passed to the provider unchanged.** When it's omitted, OpenAI roles default to `medium` (from the spec) and Anthropic roles get no default (the provider's own default applies).
5. **Optional per-model `pricing` override** (USD per million tokens). The budget cap needs prices, and a new or unknown model should still be capped correctly.
6. **Coder cost counts toward `max_total_cost_usd` by default.** This is `limits.count_coder_cost: true` and uses the cost Claude Code reports. Set it to `false` if Claude Code runs on a subscription rather than API billing.
7. **Commands run without a shell.** Each command string is split with `shlex` (POSIX rules) and run as an argument list. Pipes, `&&` and redirects aren't interpreted. If you need them, write it explicitly, e.g. `bash -c "a && b"`. This keeps behaviour identical across Linux, macOS and WSL and avoids shell injection.
8. **Commands run in the order they appear in YAML.** Any names are allowed, not just install/lint/test/build. At least one command is required.
9. **Strict config.** Unknown keys and duplicate YAML keys are errors, to catch typos like `limts:`. All problems are reported at once.
10. **Always protected:** `orchestrator.yaml` and the configured `instructions_file`, even if not listed in `protected_paths`. Protected paths and `instructions_file` must be relative paths inside the repo.
11. **Secrets:** process environment takes precedence over `.env`. Values from `.env` are never copied into `os.environ`, so they don't leak into the target repo's test commands. `config check` reports only *where* a key came from, never its value. A `.env` tracked by git is a failure. Output passes through `redact()`, which removes known values and credential-shaped strings.
12. **API keys are required only for providers called directly** (planner and reviewer). The coder uses Claude Code's own authentication.
13. **Notifications:** `notifications.method` takes one channel or a list. Channels: `console`, `desktop`, `ntfy` (recommended default for phone pings), `discord`, `telegram`, `webhook`. The config holds only the *names* of the environment variables containing URLs and tokens, never the secrets. Email from the spec is deferred until it's actually built. Channel delivery is implemented in milestone 6.
14. **Worktrees go in a sibling directory** of the target repo: `../<repo>-orch-worktrees/<run-id>`. This keeps your main checkout untouched and avoids nesting a worktree inside the repo. Implemented in milestone 2.
15. **Platform:** the code is cross-platform (argument-list `subprocess`, `pathlib`). The recommended runtime is WSL2 on Windows. CI runs on Linux, macOS and Windows.
16. **`orch config check` exit codes:** 0 when there are no failures (warnings allowed), 1 otherwise. Stub commands exit 2.
17. **Repo discovery:** commands act on the nearest ancestor directory containing `.git`, or on `--repo/-C PATH`.

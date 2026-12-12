"""Claude Code backend: ``claude -p`` headless, logged in with the user's Claude subscription.

Verified against Claude Code 2.1.332 and 2.1.346 (see DECISIONS.md, milestones 3 and 6):
- the prompt goes on stdin (variadic flags like ``--tools`` would swallow a trailing prompt,
  and one argv string is capped at 128 KB on Linux);
- ``--output-format json`` prints one JSON object; with ``--json-schema`` the validated answer
  is in ``structured_output``;
- no role gets a shell or web tool. Read-only = ``--tools Read,Glob,Grep`` +
  ``--permission-mode dontAsk``; the coder adds ``Edit,Write`` + ``acceptEdits``;
- ``--restricted`` confines the file tools to the working directory, ignores user, project and
  local settings (so the target repo's hooks never run) and protects tool-configuration
  files; ``--strict-mcp-config`` skips its ``.mcp.json`` servers;
- ``--settings`` still applies under ``--restricted`` and denies secret files,
  ``docs/private/`` and ``.git``.
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from orch.backends.base import (
    AgentRequest,
    AgentResult,
    Usage,
    looks_like_usage_limit,
    write_prompt_log,
)
from orch.proc import CommandNotFoundError, run_process

READ_ONLY_TOOLS = "Read,Glob,Grep"
EDIT_TOOLS = f"{READ_ONLY_TOOLS},Edit,Write"

# Secret-looking files, at any depth: never read or written by an agent.
SECRET_FILE_GLOBS = (
    ".env*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    ".npmrc",
    ".pypirc",
    "credentials",
    "credentials.json",
    "secrets.yml",
    "secrets.yaml",
    "secrets.json",
    "secrets.toml",
)
# The user's private documents (claude-kit/doc-structure.md): never read or written.
PRIVATE_GLOBS = ("docs/private/**",)
# In a worktree `.git` is a file pointing at the real repository: never to be rewritten.
NO_EDIT_GLOBS = (".git", ".git/**")

CONFINEMENT_SETTINGS: dict[str, Any] = {
    "permissions": {
        "deny": [
            *(f"Read({g})" for g in SECRET_FILE_GLOBS),
            *(f"Edit({g})" for g in SECRET_FILE_GLOBS),
            *(f"Read({g})" for g in PRIVATE_GLOBS),
            *(f"Edit({g})" for g in PRIVATE_GLOBS),
            *(f"Edit({g})" for g in NO_EDIT_GLOBS),
        ],
        "blockReadsOutsideWorkingDirectories": True,
        "blockWritesOutsideWorkingDirectories": True,
    }
}


class ClaudeCodeBackend:
    name = "claude_code"

    def __init__(self, env: Mapping[str, str], executable: str | Sequence[str] = "claude") -> None:
        """``executable`` is the program, or a command prefix such as ``[python, fake.py]``."""
        self.env = dict(env)
        self.command = (executable,) if isinstance(executable, str) else tuple(executable)

    def build_argv(self, request: AgentRequest) -> list[str]:
        argv = [
            *self.command,
            "-p",
            "--output-format",
            "json",
            "--model",
            request.model,
            "--restricted",
            "--strict-mcp-config",
            "--settings",
            json.dumps(CONFINEMENT_SETTINGS, separators=(",", ":")),
            # Nobody is there to answer a prompt: whatever would prompt is denied.
            "--permission-prompts",
            "none",
        ]
        if request.effort:
            argv += ["--effort", request.effort]
        if request.mode == "read_only":
            argv += ["--tools", READ_ONLY_TOOLS, "--permission-mode", "dontAsk"]
        else:
            argv += ["--tools", EDIT_TOOLS, "--permission-mode", "acceptEdits"]
        if request.output_schema is not None:
            argv += ["--json-schema", json.dumps(request.output_schema, separators=(",", ":"))]
        if request.resume_session_id:
            argv += ["--resume", request.resume_session_id]
        return argv

    def run(self, request: AgentRequest) -> AgentResult:
        log_path = request.log_dir / f"{request.label}.claude.json"
        err_path = request.log_dir / f"{request.label}.claude.stderr.log"
        write_prompt_log(request)
        start = time.monotonic()

        def fail(error: str, **extra: Any) -> AgentResult:
            return AgentResult(
                ok=False,
                backend=self.name,
                model=request.model,
                text="",
                duration_s=time.monotonic() - start,
                log_path=log_path,
                error=error,
                **extra,
            )

        try:
            proc = run_process(
                self.build_argv(request),
                cwd=request.workdir,
                env=self.env,
                timeout_s=request.timeout_s,
                log_path=log_path,
                stderr_path=err_path,
                stdin_text=request.prompt,
            )
        except CommandNotFoundError as exc:
            return fail(str(exc))

        stdout = log_path.read_text(encoding="utf-8", errors="replace")
        stderr = err_path.read_text(encoding="utf-8", errors="replace")
        if proc.timed_out:
            return fail(f"timed out after {request.timeout_s:.0f}s", timed_out=True)
        return parse_result(
            stdout,
            stderr,
            returncode=proc.returncode,
            model=request.model,
            want_structured=request.output_schema is not None,
            duration_s=proc.duration_s,
            log_path=log_path,
        )


def _usage(raw: Any) -> Usage:
    if not isinstance(raw, dict):
        return Usage()
    fresh = int(raw.get("input_tokens") or 0)
    created = int(raw.get("cache_creation_input_tokens") or 0)
    read = int(raw.get("cache_read_input_tokens") or 0)
    return Usage(
        input_tokens=fresh + created + read,
        output_tokens=int(raw.get("output_tokens") or 0),
        cached_input_tokens=read,
    )


def parse_result(
    stdout: str,
    stderr: str,
    *,
    returncode: int,
    model: str,
    want_structured: bool,
    duration_s: float,
    log_path: Path,
) -> AgentResult:
    """Turn ``claude -p --output-format json`` output into an AgentResult."""
    data: Any = None
    try:
        data = json.loads(stdout) if stdout.strip() else None
    except json.JSONDecodeError:
        data = None

    base: dict[str, Any] = {
        "backend": ClaudeCodeBackend.name,
        "model": model,
        "duration_s": duration_s,
        "log_path": log_path,
    }
    if not isinstance(data, dict):
        detail = (stderr.strip() or stdout.strip() or f"exit {returncode}")[-2000:]
        return AgentResult(
            ok=False,
            text="",
            error=f"claude returned no JSON result: {detail}",
            usage_limited=looks_like_usage_limit(stderr, stdout),
            **base,
        )

    text = str(data.get("result") or "")
    structured = data.get("structured_output")
    cost = data.get("total_cost_usd")
    common: dict[str, Any] = {
        **base,
        "text": text,
        "structured": structured,
        "session_id": data.get("session_id"),
        "usage": _usage(data.get("usage")),
        "reported_cost_usd": float(cost) if isinstance(cost, int | float) else None,
    }

    error: str | None = None
    if returncode != 0 or data.get("is_error"):
        error = f"claude reported an error ({data.get('subtype') or f'exit {returncode}'}): {text}"
    elif want_structured and structured is None:
        error = "claude finished without a structured answer"
    if error is None:
        return AgentResult(ok=True, **common)
    limited = data.get("api_error_status") == 429 or looks_like_usage_limit(text, stderr)
    return AgentResult(ok=False, error=error[:2000], usage_limited=limited, **common)

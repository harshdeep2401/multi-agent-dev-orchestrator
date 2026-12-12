"""Claude Code backend: ``claude -p`` headless, logged in with the user's Claude subscription.

Verified against Claude Code 2.1.332 (see DECISIONS.md, milestone 3):
- the prompt goes on stdin (variadic flags like ``--tools`` would swallow a trailing prompt,
  and one argv string is capped at 128 KB on Linux);
- ``--output-format json`` prints one JSON object; with ``--json-schema`` the validated answer
  is in ``structured_output``;
- read-only = ``--tools Read,Glob,Grep --permission-mode dontAsk``: no edit, write or shell tool
  exists in the session at all, and anything else is denied without prompting;
- ``--setting-sources user --strict-mcp-config``: the target repo's own ``.claude`` settings
  (hooks!) and ``.mcp.json`` servers are untrusted repo content and are not loaded.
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
            "--setting-sources",
            "user",
            "--strict-mcp-config",
        ]
        if request.reasoning_effort:
            argv += ["--effort", request.reasoning_effort]
        if request.mode == "read_only":
            argv += ["--tools", READ_ONLY_TOOLS, "--permission-mode", "dontAsk"]
        else:
            raise NotImplementedError("edit mode for claude_code arrives in milestone 4")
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

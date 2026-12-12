"""Codex backend: ``codex exec`` headless, logged in with the user's ChatGPT plan.

Verified against codex-cli 0.172.0 (see DECISIONS.md, milestone 3):
- prompt on stdin via the ``-`` argument;
- ``--json`` prints JSONL events: ``thread.started`` (thread_id = session id),
  ``item.completed`` (``agent_message`` text, ``command_execution``), ``turn.completed``
  (usage), and ``turn.failed`` / ``error`` on failure;
- ``--output-schema FILE -o FILE``: the final message, matching the schema, is written to FILE;
- ``--sandbox read-only``: commands may read but every write is blocked by the OS sandbox.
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


class CodexBackend:
    name = "codex"

    def __init__(self, env: Mapping[str, str], executable: str | Sequence[str] = "codex") -> None:
        """``executable`` is the program, or a command prefix such as ``[python, fake.py]``."""
        self.env = dict(env)
        self.command = (executable,) if isinstance(executable, str) else tuple(executable)

    def build_argv(self, request: AgentRequest, schema_path: Path, last_path: Path) -> list[str]:
        if request.mode != "read_only":
            raise NotImplementedError(
                "the codex backend is read-only (not ported to edit mode yet)"
            )
        if request.resume_session_id:
            raise NotImplementedError("resuming codex sessions is not supported yet")
        argv = [
            *self.command,
            "exec",
            "--json",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--cd",
            str(request.workdir),
            "-m",
            request.model,
            "-o",
            str(last_path),
        ]
        if request.effort:
            argv += ["-c", f"model_reasoning_effort={request.effort}"]
        if request.output_schema is not None:
            argv += ["--output-schema", str(schema_path)]
        argv.append("-")  # read the prompt from stdin
        return argv

    def run(self, request: AgentRequest) -> AgentResult:
        log_path = request.log_dir / f"{request.label}.codex.jsonl"
        err_path = request.log_dir / f"{request.label}.codex.stderr.log"
        schema_path = request.log_dir / f"{request.label}.schema.json"
        last_path = request.log_dir / f"{request.label}.codex.last.txt"
        write_prompt_log(request)
        if request.output_schema is not None:
            schema_path.write_text(json.dumps(request.output_schema, indent=2), encoding="utf-8")
        last_path.unlink(missing_ok=True)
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
                self.build_argv(request, schema_path, last_path),
                cwd=request.workdir,
                env=self.env,
                timeout_s=request.timeout_s,
                log_path=log_path,
                stderr_path=err_path,
                stdin_text=request.prompt,
            )
        except CommandNotFoundError as exc:
            return fail(str(exc))
        if proc.timed_out:
            return fail(f"timed out after {request.timeout_s:.0f}s", timed_out=True)

        last = last_path.read_text(encoding="utf-8") if last_path.exists() else None
        return parse_events(
            log_path.read_text(encoding="utf-8", errors="replace"),
            err_path.read_text(encoding="utf-8", errors="replace"),
            last_message=last,
            returncode=proc.returncode,
            model=request.model,
            want_structured=request.output_schema is not None,
            duration_s=proc.duration_s,
            log_path=log_path,
        )


def parse_events(
    jsonl: str,
    stderr: str,
    *,
    last_message: str | None,
    returncode: int,
    model: str,
    want_structured: bool,
    duration_s: float,
    log_path: Path,
) -> AgentResult:
    """Turn ``codex exec --json`` events (plus the ``-o`` file) into an AgentResult."""
    session_id: str | None = None
    messages: list[str] = []
    errors: list[str] = []
    usage = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}
    for line in jsonl.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "thread.started":
            session_id = event.get("thread_id") or session_id
        elif kind == "item.completed":
            item = event.get("item") or {}
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                messages.append(item["text"])
        elif kind == "turn.completed":
            for key in usage:
                usage[key] += int((event.get("usage") or {}).get(key) or 0)
        elif kind in ("turn.failed", "error"):
            err = event.get("error")
            message = err.get("message") if isinstance(err, dict) else event.get("message")
            errors.append(str(message or kind))

    text = last_message if last_message is not None else (messages[-1] if messages else "")
    structured: Any = None
    parse_error: str | None = None
    if want_structured and text.strip():
        try:
            structured = json.loads(text)
        except json.JSONDecodeError as exc:
            parse_error = f"final message is not valid JSON: {exc}"

    common: dict[str, Any] = {
        "backend": CodexBackend.name,
        "model": model,
        "text": text,
        "duration_s": duration_s,
        "log_path": log_path,
        "structured": structured,
        "session_id": session_id,
        "usage": Usage(
            input_tokens=usage["input_tokens"],
            output_tokens=usage["output_tokens"],
            cached_input_tokens=usage["cached_input_tokens"],
        ),
    }
    error: str | None = None
    if errors:
        error = "codex reported an error: " + "; ".join(errors)
    elif returncode != 0:
        error = f"codex exited {returncode}: {stderr.strip()[-2000:]}"
    elif want_structured and structured is None:
        error = parse_error or "codex finished without a structured answer"
    if error is None:
        return AgentResult(ok=True, **common)
    limited = looks_like_usage_limit(*errors, stderr)
    return AgentResult(ok=False, error=error[:2000], usage_limited=limited, **common)

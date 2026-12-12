"""Test doubles: no test ever talks to a real model."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from orch.backends.base import AgentBackend, AgentRequest, AgentResult, Usage

VALID_PLAN: dict[str, Any] = {
    "summary": "Add a CSV export endpoint and its tests.",
    "steps": [
        {
            "id": 1,
            "title": "Add CSV serializer",
            "goal": "Turn rows into CSV text.",
            "files": ["src/export/csv.py", "tests/test_csv.py"],
            "acceptance_criteria": ["serializer handles commas and quotes", "tests pass"],
            "depends_on": [],
        },
        {
            "id": 2,
            "title": "Expose /export.csv",
            "goal": "Serve the CSV from an endpoint.",
            "files": ["src/api/routes.py"],
            "acceptance_criteria": ["GET /export.csv returns text/csv"],
            "depends_on": [1],
        },
    ],
    "open_questions": [],
    "risks": [],
}


def agent_result(
    request: AgentRequest,
    *,
    ok: bool = True,
    structured: Any = None,
    text: str = "",
    error: str | None = None,
    usage_limited: bool = False,
    cost: float | None = 0.01,
) -> AgentResult:
    return AgentResult(
        ok=ok,
        backend="fake",
        model=request.model,
        text=text,
        duration_s=0.1,
        log_path=request.log_dir / f"{request.label}.fake.log",
        structured=structured,
        session_id=f"session-{request.label}",
        usage=Usage(input_tokens=100, output_tokens=20, cached_input_tokens=10),
        reported_cost_usd=cost,
        error=error,
        usage_limited=usage_limited,
    )


Responder = Callable[[AgentRequest], AgentResult]


class FakeBackend:
    """Answers each call with the next responder; records every request it gets."""

    name = "fake"

    def __init__(self, *responders: Responder) -> None:
        self.responders = list(responders)
        self.requests: list[AgentRequest] = []

    def run(self, request: AgentRequest) -> AgentResult:
        self.requests.append(request)
        if not self.responders:
            raise AssertionError(f"unexpected extra agent call: {request.label}")
        return self.responders.pop(0)(request)


def returns_plan(plan: Any = None) -> Responder:
    return lambda req: agent_result(req, structured=VALID_PLAN if plan is None else plan)


def fails(error: str = "boom", usage_limited: bool = False) -> Responder:
    return lambda req: agent_result(req, ok=False, error=error, usage_limited=usage_limited)


def factory_for(backend: AgentBackend) -> Callable[[str, Mapping[str, str]], AgentBackend]:
    seen: list[tuple[str, dict[str, str]]] = []

    def make(name: str, env: Mapping[str, str]) -> AgentBackend:
        seen.append((name, dict(env)))
        return backend

    make.seen = seen  # type: ignore[attr-defined]
    return make


def write_fake_cli(directory: Path, name: str, script: str) -> list[str]:
    """A fake `claude`/`codex` CLI written in Python; returns the command that runs it.

    Run as ``[python, script]`` rather than through a shebang, so it works on Windows too.
    """
    import sys

    path = directory / f"{name}.py"
    path.write_text(script, encoding="utf-8")
    return [sys.executable, str(path)]


def reviews(
    verdict: str = "approve",
    *issues: str,
    severity: str = "",
    questions: tuple[str, ...] = (),
) -> Responder:
    """A reviewer answering ``verdict``, with one issue per title in ``issues``."""
    level = severity or ("minor" if verdict == "approve" else "major")
    answer = {
        "summary": "reviewed",
        "verdict": verdict,
        "issues": [
            {"severity": level, "file": "app.txt", "line": 1, "title": t, "detail": f"{t}: fix it"}
            for t in issues
        ],
        "needs_human_decision": [
            {"question": q, "options": ["a", "b"], "recommendation": "a", "why": "w"}
            for q in questions
        ],
    }
    return lambda req: agent_result(req, structured=answer)


def writes(
    files: Mapping[str, str],
    *,
    delete: tuple[str, ...] = (),
    message: str = "feat: change things",
) -> Responder:
    """A coder that writes ``files`` into its workdir and answers in the coder's schema."""

    def respond(request: AgentRequest) -> AgentResult:
        for name, content in files.items():
            path = request.workdir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content.encode("utf-8"))
        answer = {"summary": "done", "commit_message": message, "delete_files": list(delete)}
        return agent_result(request, structured=answer)

    return respond

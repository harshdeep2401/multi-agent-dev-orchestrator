"""The one interface every agent backend implements.

A backend runs a single headless CLI session and reports what happened. It knows nothing
about plans, steps or reviews: roles build the prompt and interpret the answer.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

# read_only: may read files and search, never edit or run commands that write.
# edit: may change files inside the workdir (the coder, milestone 4).
Mode = Literal["read_only", "edit"]

# Seen when a subscription's usage window is used up. Only checked on failed calls, so a
# task that is *about* rate limiting can't trigger it.
_USAGE_LIMIT = re.compile(
    r"usage limit|limit reached|hit your (?:usage )?limit|rate[ -]?limit|quota|too many requests"
    r"|\b429\b|resets? (?:at|in)\b",
    re.IGNORECASE,
)


def looks_like_usage_limit(*texts: str | None) -> bool:
    return any(t and _USAGE_LIMIT.search(t) for t in texts)


@dataclass(frozen=True)
class AgentRequest:
    prompt: str
    model: str
    workdir: Path
    mode: Mode
    log_dir: Path
    # Prefix for this call's log files, e.g. "planner-1" or "step2-coder-attempt1".
    label: str
    timeout_s: float
    reasoning_effort: str | None = None
    # JSON Schema the final answer must match; the result's `structured` holds the parsed JSON.
    output_schema: dict[str, Any] | None = None
    # Continue an earlier session instead of starting a fresh one.
    resume_session_id: str | None = None


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    # Part of input_tokens served from the provider's cache.
    cached_input_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass(frozen=True)
class AgentResult:
    ok: bool
    backend: str
    model: str
    # The agent's final message (for schema calls: the raw JSON text).
    text: str
    duration_s: float
    log_path: Path
    structured: Any | None = None
    session_id: str | None = None
    usage: Usage = field(default_factory=Usage)
    # Notional cost the CLI reports (Claude Code does; Codex doesn't). Not billed on a plan.
    reported_cost_usd: float | None = None
    error: str | None = None
    # The plan's usage window is exhausted: pause and resume later, don't retry now.
    usage_limited: bool = False
    timed_out: bool = False


def write_prompt_log(request: AgentRequest) -> Path:
    """Save exactly what the agent was asked, next to its output."""
    path = request.log_dir / f"{request.label}.prompt.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(request.prompt, encoding="utf-8")
    return path


class AgentBackend(Protocol):
    name: str

    def run(self, request: AgentRequest) -> AgentResult: ...

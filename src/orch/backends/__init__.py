"""Agent backends: each runs one headless CLI session on the user's subscription."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from orch.backends.base import AgentBackend, AgentRequest, AgentResult, Mode, Usage
from orch.backends.claude_code import ClaudeCodeBackend
from orch.backends.codex import CodexBackend

__all__ = [
    "AgentBackend",
    "AgentRequest",
    "AgentResult",
    "BackendFactory",
    "Mode",
    "Usage",
    "make_backend",
]

# name -> backend, given the (already scrubbed) environment for the child process.
BackendFactory = Callable[[str, Mapping[str, str]], AgentBackend]

_BACKENDS: dict[str, Callable[[Mapping[str, str]], AgentBackend]] = {
    "claude_code": ClaudeCodeBackend,
    "codex": CodexBackend,
}


def make_backend(name: str, env: Mapping[str, str]) -> AgentBackend:
    try:
        return _BACKENDS[name](env)
    except KeyError:
        raise ValueError(f"unknown backend {name!r}") from None

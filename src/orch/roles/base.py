"""What every role shares: one guarded way to call an agent."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from orch.backends.base import AgentBackend, AgentRequest, AgentResult
from orch.budget import check_can_call
from orch.config import LimitsConfig
from orch.state import RunState, RunStore


class UsageLimitError(Exception):
    """The subscription's usage window is used up: pause the run, resume later."""


@dataclass
class AgentCaller:
    """Checks the budget before, and records usage after, every agent call of a run."""

    store: RunStore
    state: RunState
    limits: LimitsConfig
    clock: Callable[[], datetime]

    def call(self, role: str, backend: AgentBackend, request: AgentRequest) -> AgentResult:
        check_can_call(self.state, self.limits)  # raises BudgetExceededError
        result = backend.run(request)
        self.store.record_call(self.state, role, result, self.clock())
        if result.usage_limited:
            raise UsageLimitError(result.error or "usage limit reached")
        return result

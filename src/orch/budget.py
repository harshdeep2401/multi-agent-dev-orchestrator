"""Limits enforced in code, before every agent call and every test run.

When a cap is hit the run asks you; an allowance you grant is kept in its state. Time spent
waiting for you, or with no process running, doesn't count against the runtime.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from orch.config import LimitsConfig
from orch.state import RunState

Limit = Literal["agent_calls", "runtime", "cost"]


class BudgetExceededError(Exception):
    """A configured limit is reached."""

    def __init__(self, message: str, limit: Limit) -> None:
        super().__init__(message)
        self.limit: Limit = limit


def remaining_runtime_s(state: RunState, limits: LimitsConfig, now: datetime) -> float:
    """Seconds left before ``max_runtime_minutes``. Raises BudgetExceededError if none."""
    cap = limits.max_runtime_minutes + state.extra_runtime_minutes
    left = cap * 60 - ((now - state.created_at).total_seconds() - state.idle_s)
    if left <= 0:
        raise BudgetExceededError(f"max_runtime_minutes reached ({cap})", "runtime")
    return left


def check_can_call(state: RunState, limits: LimitsConfig) -> None:
    calls = limits.max_agent_calls + state.extra_agent_calls
    if state.agent_calls >= calls:
        raise BudgetExceededError(
            f"max_agent_calls reached ({state.agent_calls}/{calls})", "agent_calls"
        )
    if limits.max_notional_cost_usd is None:
        return
    cap = limits.max_notional_cost_usd + state.extra_cost_usd
    if state.reported_cost_usd >= cap:
        raise BudgetExceededError(
            f"max_notional_cost_usd reached (${state.reported_cost_usd:.2f} of ${cap:.2f})", "cost"
        )

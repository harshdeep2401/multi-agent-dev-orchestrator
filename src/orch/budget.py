"""Limits enforced in code, before every agent call and every test run.

The gate that asks what to do when a cap is hit arrives in milestone 9; until then the run
stops with its state saved.
"""

from __future__ import annotations

from datetime import datetime

from orch.config import LimitsConfig
from orch.state import RunState


class BudgetExceededError(Exception):
    """A configured limit is reached."""


def remaining_runtime_s(state: RunState, limits: LimitsConfig, now: datetime) -> float:
    """Seconds left before ``max_runtime_minutes``. Raises BudgetExceededError if none."""
    left = limits.max_runtime_minutes * 60 - (now - state.created_at).total_seconds()
    if left <= 0:
        raise BudgetExceededError(f"max_runtime_minutes reached ({limits.max_runtime_minutes})")
    return left


def check_can_call(state: RunState, limits: LimitsConfig) -> None:
    if state.agent_calls >= limits.max_agent_calls:
        raise BudgetExceededError(
            f"max_agent_calls reached ({state.agent_calls}/{limits.max_agent_calls})"
        )
    cap = limits.max_notional_cost_usd
    if cap is not None and state.reported_cost_usd >= cap:
        raise BudgetExceededError(
            f"max_notional_cost_usd reached (${state.reported_cost_usd:.2f} of ${cap:.2f})"
        )

"""Limits enforced in code, before every agent call.

Milestone 3 enforces the agent-call cap and the optional notional-cost cap. Runtime limits and
the gate that asks what to do when a cap is hit arrive in milestone 6.
"""

from __future__ import annotations

from orch.config import LimitsConfig
from orch.state import RunState


class BudgetExceededError(Exception):
    """A configured limit would be passed by the next agent call."""


def check_can_call(state: RunState, limits: LimitsConfig) -> None:
    if state.agent_calls >= limits.max_agent_calls:
        raise BudgetExceededError(
            f"max_agent_calls reached ({state.agent_calls}/{limits.max_agent_calls})"
        )
    cap = limits.max_total_cost_usd
    if cap is not None and state.reported_cost_usd >= cap:
        raise BudgetExceededError(
            f"max_total_cost_usd reached (${state.reported_cost_usd:.2f} of ${cap:.2f}, notional)"
        )

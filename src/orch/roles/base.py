"""What every role shares: one guarded way to call an agent."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from orch.backends.base import AgentBackend, AgentRequest, AgentResult
from orch.budget import check_can_call
from orch.config import LimitsConfig
from orch.ledger import UsageLedger
from orch.state import RunState, RunStore
from orch.usage_limits import UsageLimits


class UsageLimitError(Exception):
    """The subscription's usage window is used up: pause the run, resume later."""

    def __init__(self, message: str, *, announce: bool = False) -> None:
        super().__init__(message)
        # True for the run that found the limit, so you hear of it once, not once per run.
        self.announce = announce


def outcome_of(result: AgentResult) -> str:
    if result.usage_limited:
        return "usage_limited"
    if result.timed_out:
        return "timed_out"
    return "ok" if result.ok else "failed"


@dataclass
class AgentCaller:
    """Checks the budget before, and records usage after, every agent call of a run.

    One caller belongs to one account: the call is counted on the run and on that account's
    ledger.
    """

    store: RunStore
    state: RunState
    limits: LimitsConfig
    clock: Callable[[], datetime]
    ledger: UsageLedger
    account: str
    pauses: UsageLimits = field(default_factory=UsageLimits)
    retry_minutes: int = 30
    # Told when the account works again after a limit.
    on_recovered: Callable[[str], None] = lambda _: None

    def call(self, role: str, backend: AgentBackend, request: AgentRequest) -> AgentResult:
        self.store.check_cancelled(self.state.run_id)
        check_can_call(self.state, self.limits)  # raises BudgetExceededError
        started = self.clock()
        until = self.pauses.paused(started).get(self.account)
        if until is not None:  # another call found the limit: don't spend one to find it again
            raise UsageLimitError(f"{self.account} is paused until {until:%H:%M}")
        result = backend.run(request)
        ended = self.clock()
        self.store.record_call(self.state, role, result, ended, account=self.account)
        self.ledger.append(
            self.account,
            {
                "run_id": self.state.run_id,
                "role": role,
                "account": self.account,
                "backend": result.backend,
                "model": result.model,
                "started_at": started.astimezone().isoformat(),
                "ended_at": ended.astimezone().isoformat(),
                "outcome": outcome_of(result),
                "input_tokens": result.usage.input_tokens,
                "cached_input_tokens": result.usage.cached_input_tokens,
                "output_tokens": result.usage.output_tokens,
                "reported_cost_usd": result.reported_cost_usd,
            },
        )
        if result.usage_limited:
            news = self.pauses.record(self.account, ended + timedelta(minutes=self.retry_minutes))
            raise UsageLimitError(result.error or "usage limit reached", announce=news)
        if result.ok and self.pauses.clear(self.account):
            self.on_recovered(self.account)
        return result

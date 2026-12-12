"""What one run's phases share: its state, config, accounts' environments and limits."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from orch.accounts import Account, agent_environ
from orch.backends import BackendFactory
from orch.budget import remaining_runtime_s
from orch.config import OrchestratorConfig
from orch.ledger import UsageLedger
from orch.roles.base import AgentCaller
from orch.state import Phase, RunState, RunStore
from orch.user_config import UserConfig

# Console output: one line per phase (spec §12). Tests pass a list's append.
Echo = Callable[[str], None]


class StopRun(Exception):
    """The run needs the user: stop, keeping everything."""


@dataclass
class RunContext:
    store: RunStore
    state: RunState
    config: OrchestratorConfig
    user: UserConfig
    ledger: UsageLedger
    clock: Callable[[], datetime]
    backend_factory: BackendFactory
    echo: Echo

    def move(self, phase: Phase, note: str) -> None:
        self.store.transition(self.state, phase, note, self.clock())

    def caller(self, account: Account) -> AgentCaller:
        return AgentCaller(
            store=self.store,
            state=self.state,
            limits=self.config.limits,
            clock=self.clock,
            ledger=self.ledger,
            account=account.name,
        )

    def time_left(self, cap_minutes: int) -> float:
        """Seconds for the next agent call or test run. Raises when the run is out of time."""
        left = remaining_runtime_s(self.state, self.config.limits, self.clock())
        return min(left, cap_minutes * 60)

    def agent_env(self, account: Account) -> dict[str, str]:
        hidden = [*self.config.secrets_for_tests, *self.config.ports_for_tests]
        return agent_environ(self.user, account, also_remove=hidden)

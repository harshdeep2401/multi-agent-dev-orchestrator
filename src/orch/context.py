"""What one run's phases share: its state, config, accounts' environments, limits and you."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from orch.accounts import Account, agent_environ
from orch.backends import BackendFactory
from orch.budget import remaining_runtime_s
from orch.config import OrchestratorConfig
from orch.gate import Asker
from orch.gate import Context as GateContext
from orch.ledger import UsageLedger
from orch.logging_utils import redact
from orch.notify import Notice, Notifier
from orch.questions import Answer, Decision, Question
from orch.roles.base import AgentCaller
from orch.state import Phase, RunState, RunStore, atomic_write_text
from orch.usage_limits import UsageLimits
from orch.user_config import UserConfig

# Console output: one line per phase (spec §12). Tests pass a list's append.
Echo = Callable[[str], None]


class StopRun(Exception):
    """The run needs the user: stop, keeping everything."""


class UserStopped(StopRun):
    """You chose to stop the run."""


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
    # Who answers questions and hears alerts; None for both in plan-only runs.
    asker: Asker | None = None
    notifier: Notifier | None = None
    # The phase or task, as messages name it.
    subject: str = ""
    # Secret values, masked in everything sent to you.
    secrets: tuple[str, ...] = ()

    @property
    def repo_root(self) -> Path:
        return self.store.repo_root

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
            pauses=UsageLimits(),
            retry_minutes=self.user.usage_limit.retry_interval_minutes,
            on_recovered=lambda name: self.notify(f"{name} works again after its usage limit."),
        )

    def time_left(self, cap_minutes: int) -> float:
        """Seconds for the next agent call or test run. Raises when the run is out of time."""
        left = remaining_runtime_s(self.state, self.config.limits, self.clock())
        return min(left, cap_minutes * 60)

    def agent_env(self, account: Account) -> dict[str, str]:
        hidden = [*self.config.secrets_for_tests, *self.config.ports_for_tests]
        return agent_environ(self.user, account, also_remove=hidden)

    def check_cancelled(self) -> None:
        self.store.check_cancelled(self.state.run_id)

    # ------------------------------------------------------------------- you

    def notify(self, text: str) -> None:
        if self.notifier is not None:
            notice = Notice(self.repo_root.name, self.state.run_id, self.subject, text)
            self.notifier.send(notice, self.secrets)

    def try_ask(
        self,
        question: Question,
        *,
        phase: Phase = "waiting_decision",
        keep: Callable[[Answer], bool] = lambda _: False,
        round_no: int = 0,
    ) -> Answer | None:
        """Save the question, ask it and record the answer. None if nobody can be asked.

        ``keep`` says whether the answer belongs in the plan's Decisions table. A question
        saved by an earlier attempt keeps its id, so a button pressed meanwhile still counts.
        """
        pending = self.state.pending
        if pending is not None and pending.same_as(question):
            question = question.model_copy(update={"id": pending.id})
        self.state.pending = question
        self.move(phase, redact(question.text, self.secrets))
        self._write_decisions()
        if self.asker is None:
            return None
        asked_at = self.clock()
        answer = self.asker.ask(
            question,
            GateContext(
                self.repo_root.name,
                self.state.run_id,
                self.subject,
                secrets=self.secrets,
                check_cancelled=self.check_cancelled,
            ),
        )
        if answer is None:
            return None
        # Waiting for you doesn't count against max_runtime_minutes.
        self.state.idle_s += (self.clock() - asked_at).total_seconds()
        recommended = answer.key == question.options[0].key
        self.state.decisions.append(
            Decision(
                at=self.clock(),
                kind=question.kind,
                question=question.text,
                answer=answer.text,
                why=(question.why or "the recommendation") if recommended else "your choice",
                keep=keep(answer),
                round=round_no,
            )
        )
        self.state.pending = None
        self.store.save(self.state)
        self._write_decisions()
        return answer

    def ask(
        self,
        question: Question,
        *,
        keep: Callable[[Answer], bool] = lambda _: False,
        round_no: int = 0,
    ) -> Answer:
        """Like ``try_ask``, but the run stops if there is no answer to be had."""
        answer = self.try_ask(question, keep=keep, round_no=round_no)
        if answer is None:
            raise StopRun(question.stop_reason)
        return answer

    def _write_decisions(self) -> None:
        """``decisions.md``: what was asked and answered in this run, for you to read."""
        lines = [f"# Decisions of run {self.state.run_id}", ""]
        for d in self.state.decisions:
            lines.append(f"- {d.at:%Y-%m-%d %H:%M} {d.question}\n  answer: {d.answer} ({d.why})")
        if self.state.pending is not None:
            lines += ["", "## Waiting for your answer", "", self.state.pending.text]
            for number, option in enumerate(self.state.pending.options, 1):
                lines.append(f"{number}. {option.label}")
        path = self.store.path(self.state.run_id, "decisions.md")
        atomic_write_text(path, redact("\n".join(lines) + "\n", self.secrets))

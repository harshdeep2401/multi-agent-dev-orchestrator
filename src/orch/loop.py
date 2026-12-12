"""The run state machine. Milestone 3: INIT -> PLAN -> plan gate check (plan-only runs stop here).

The coder steps, review loop, decision gate and PR are added in milestones 4-6.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from orch.backends import BackendFactory, make_backend
from orch.budget import BudgetExceededError
from orch.config import API_KEY_ENV_VARS, OrchestratorConfig, load_config
from orch.env import child_environ
from orch.plan import Plan, protected_hits_in_plan, render_markdown
from orch.repo_context import build_repo_context
from orch.roles.base import AgentCaller, UsageLimitError
from orch.roles.planner import Planner, PlannerError
from orch.state import RunState, RunStore, atomic_write_json, atomic_write_text

# Console output: one line per phase (spec §10). Tests pass a list's append.
Echo = Callable[[str], None]


@dataclass
class PlanOutcome:
    state: RunState
    plan: Plan | None = None
    # Step id -> [(file, pattern)] the plan touches that are protected.
    protected: dict[int, list[tuple[str, str]]] = field(default_factory=dict)
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.plan is not None

    @property
    def needs_decision(self) -> bool:
        return bool(self.plan and (self.plan.open_questions or self.protected))


def agent_environ(
    config: OrchestratorConfig, base: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Environment for agent CLIs: no API keys (would switch billing), no notification secrets."""
    remove = [*API_KEY_ENV_VARS, *config.notifications.secret_env_vars()]
    return child_environ(remove, base=os.environ if base is None else base)


def run_plan_only(
    repo_root: Path,
    task: str,
    *,
    echo: Echo,
    clock: Callable[[], datetime] = datetime.now,
    backend_factory: BackendFactory | None = None,
    config: OrchestratorConfig | None = None,
) -> PlanOutcome:
    """Plan ``task`` without changing any code. The planner reads the repo, read-only."""
    backend_factory = backend_factory or make_backend
    config = config or load_config(repo_root)
    store = RunStore(repo_root)
    state = store.create(task, base_branch=config.base_branch, now=clock(), plan_only=True)
    run_dir = store.run_dir(state.run_id)
    echo(f"orch: run {state.run_id} (plan only)")

    role = config.models.planner
    planner = Planner(
        backend=backend_factory(role.backend, agent_environ(config)),
        model=role,
        caller=AgentCaller(store=store, state=state, limits=config.limits, clock=clock),
        config=config,
        workdir=repo_root,
        log_dir=store.logs_dir(state.run_id),
        timeout_s=config.limits.agent_timeout_minutes * 60,
    )
    store.transition(state, "planning", f"{role.backend}/{role.model}", clock())
    echo(f"orch: planning with {role.backend} / {role.model} ...")

    try:
        plan = planner.plan(task, build_repo_context(repo_root, config.instructions_file))
    except UsageLimitError as exc:
        store.transition(state, "paused_usage_limit", str(exc), clock())
        return PlanOutcome(state, error=f"usage limit reached: {exc}")
    except (PlannerError, BudgetExceededError) as exc:
        state.error = str(exc)
        store.transition(state, "failed", str(exc), clock())
        return PlanOutcome(state, error=str(exc))

    protected = protected_hits_in_plan(plan, config.effective_protected_paths)
    atomic_write_json(run_dir / "plan.json", plan.model_dump(mode="json"))
    atomic_write_text(run_dir / "plan.md", render_markdown(plan, protected))
    outcome = PlanOutcome(state, plan=plan, protected=protected)
    note = f"{len(plan.steps)} steps, {len(plan.open_questions)} open questions"
    if protected:
        note += f", protected paths in steps {sorted(protected)}"
    store.transition(state, "planned", note, clock())
    return outcome

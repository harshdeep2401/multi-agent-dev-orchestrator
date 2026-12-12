"""The run state machine: INIT -> PLAN -> plan gate -> STEPS -> full tier -> REVIEW.

The work on each step is in ``work.py``. Asking you at the gate, resume and the PR arrive in
milestone 9; until then a run that needs you stops with its state saved.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from orch.accounts import Account, resolve_accounts
from orch.backends import BackendFactory, make_backend
from orch.budget import BudgetExceededError
from orch.config import ConfigError, OrchestratorConfig, RoleConfig, load_config
from orch.context import Echo, RunContext, StopRun
from orch.git_ops import Git, GitError, GuardrailError, create_worktree
from orch.ledger import UsageLedger
from orch.logging_utils import redact
from orch.plan import Plan, protected_hits_in_plan, render_markdown
from orch.repo_context import build_repo_context
from orch.roles.base import UsageLimitError
from orch.roles.planner import Planner, PlannerError
from orch.roles.reviewer import Review, Reviewer, ReviewerError
from orch.state import Phase, RunState, RunStore, StepState, atomic_write_json, atomic_write_text
from orch.user_config import UserConfig, load_user_config
from orch.work import Work
from orch.workspace import assign_ports, read_test_secrets, redaction_values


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


@dataclass
class RunOutcome:
    state: RunState
    plan: Plan | None = None
    # Why the run stopped before finishing; None when the work is committed and approved.
    reason: str | None = None
    # The last review, if the run got that far.
    review: Review | None = None

    @property
    def ok(self) -> bool:
        return self.reason is None

    @property
    def commits(self) -> list[str]:
        return [w.commit for w in [*self.state.steps, *self.state.fixes] if w.commit]


def _plan(run: RunContext, task: str, account: Account, workdir: Path) -> PlanOutcome:
    """One planner call (plus retry) in ``workdir``; writes plan.json and plan.md."""
    role: RoleConfig = run.config.roles.planner
    planner = Planner(
        backend=run.backend_factory(role.backend, run.agent_env(account)),
        role=role,
        caller=run.caller(account),
        config=run.config,
        workdir=workdir,
        log_dir=run.store.logs_dir(run.state.run_id),
        timeout_s=run.time_left(run.config.limits.agent_timeout_minutes),
    )
    run.move("planning", f"{role.backend}/{role.model}")
    run.echo(f"orch: planning with {role.backend} / {role.model} ({account.name}) ...")
    plan = planner.plan(task, build_repo_context(workdir, run.config.instructions_file))
    protected = protected_hits_in_plan(plan, run.config.effective_protected_paths)
    run_dir = run.store.run_dir(run.state.run_id)
    atomic_write_json(run_dir / "plan.json", plan.model_dump(mode="json"))
    atomic_write_text(run_dir / "plan.md", render_markdown(plan, protected))
    note = f"{len(plan.steps)} steps, {len(plan.open_questions)} open questions"
    if protected:
        note += f", protected paths in steps {sorted(protected)}"
    run.move("planned", note)
    return PlanOutcome(run.state, plan=plan, protected=protected)


def run_plan_only(
    repo_root: Path,
    task: str,
    *,
    echo: Echo,
    clock: Callable[[], datetime] = datetime.now,
    backend_factory: BackendFactory | None = None,
    config: OrchestratorConfig | None = None,
    user_config: UserConfig | None = None,
    ledger: UsageLedger | None = None,
) -> PlanOutcome:
    """Plan ``task`` without changing any code. The planner reads the repo, read-only."""
    config = config or load_config(repo_root)
    user_config = user_config or load_user_config()
    # Before the run is created: a bad account name is a config error, not a failed run.
    account = resolve_accounts(config, user_config)["planner"]
    store = RunStore(repo_root)
    state = store.create(task, base_branch=config.base_branch, now=clock(), plan_only=True)
    echo(f"orch: run {state.run_id} (plan only)")
    run = RunContext(
        store,
        state,
        config,
        user_config,
        ledger or UsageLedger(),
        clock,
        backend_factory or make_backend,
        echo,
    )
    try:
        return _plan(run, task, account, repo_root)
    except UsageLimitError as exc:
        run.move("paused_usage_limit", str(exc))
        return PlanOutcome(state, error=f"usage limit reached: {exc}")
    except (PlannerError, BudgetExceededError) as exc:
        state.error = str(exc)
        run.move("failed", str(exc))
        return PlanOutcome(state, error=str(exc))


def run_task(
    repo_root: Path,
    task: str,
    *,
    echo: Echo,
    clock: Callable[[], datetime] = datetime.now,
    backend_factory: BackendFactory | None = None,
    config: OrchestratorConfig | None = None,
    user_config: UserConfig | None = None,
    ledger: UsageLedger | None = None,
) -> RunOutcome:
    """Plan ``task`` and carry out every step on a new ``orch/`` branch in its own worktree.

    Raises ConfigError or GitError, before a run exists, when the repo isn't ready.
    """
    config = config or load_config(repo_root)
    user_config = user_config or load_user_config()
    accounts = resolve_accounts(config, user_config)
    if config.roles.coder.backend != "claude_code":
        raise ConfigError("roles.coder.backend: only claude_code can write code for now")
    secrets = read_test_secrets(repo_root, config.secrets_for_tests)
    git = Git(repo_root)
    git.ensure_clean()
    if not git.branch_exists(config.base_branch):
        raise GitError(f"base branch {config.base_branch!r} does not exist")

    store = RunStore(repo_root)
    state = store.create(task, base_branch=config.base_branch, now=clock(), plan_only=False)
    echo(f"orch: run {state.run_id}")
    run = RunContext(
        store,
        state,
        config,
        user_config,
        ledger or UsageLedger(),
        clock,
        backend_factory or make_backend,
        echo,
    )
    outcome = RunOutcome(state)
    masked = redaction_values(secrets)

    def stop(phase: Phase, reason: str) -> RunOutcome:
        outcome.reason = redact(reason, masked)
        state.error = outcome.reason
        run.move(phase, outcome.reason)
        return outcome

    try:
        worktree = create_worktree(
            repo_root,
            base_branch=config.base_branch,
            task=task,
            worktree_root=user_config.worktrees_dir(repo_root),
            run_id=state.run_id,
            now=clock(),
        )
        state.branch = worktree.branch
        state.worktree = str(worktree.path)
        state.ports = assign_ports(config.ports_for_tests)
        store.save(state)
        echo(f"orch: branch {worktree.branch} in {worktree.path}")

        planned = _plan(run, task, accounts["planner"], worktree.path)
        outcome.plan = plan = planned.plan
        if plan is None:  # plan() raises instead; this is for the type checker
            return stop("failed", "the planner returned no plan")
        if planned.needs_decision:
            return stop("waiting_decision", _plan_gate_reason(planned))

        state.steps = [StepState(id=s.id, title=s.title) for s in plan.steps]
        store.save(state)
        work = Work(run, task, plan, worktree, accounts["coder"], secrets)
        work.run_steps()
        if outcome.commits:  # with nothing committed there is nothing to test or review
            work.run_full()
            _review(run, work, outcome, accounts["reviewer"])
    except UsageLimitError as exc:
        return stop("paused_usage_limit", f"usage limit reached: {exc}")
    except (StopRun, BudgetExceededError) as exc:
        return stop("waiting_decision", str(exc))
    except (PlannerError, ReviewerError, GitError, GuardrailError, OSError) as exc:
        return stop("failed", str(exc))

    run.move("done", f"{len(outcome.commits)} commits on {state.branch}")
    return outcome


def _review(run: RunContext, work: Work, outcome: RunOutcome, account: Account) -> None:
    """Review, fix and re-review until approved. Raises StopRun when the user is needed."""
    role = run.config.roles.reviewer
    reviewer = Reviewer(
        backend=run.backend_factory(role.backend, run.agent_env(account)),
        role=role,
        caller=run.caller(account),
        config=run.config,
        workdir=work.worktree.path,
        log_dir=run.store.logs_dir(run.state.run_id),
        secrets=work.masked,
    )
    history: list[dict[str, object]] = []
    fix_rounds = run.config.limits.max_review_rounds
    for round_no in range(1, fix_rounds + 2):
        run.move("reviewing", f"round {round_no}, {role.backend}/{role.model}")
        run.echo(f"orch: reviewing with {role.backend} / {role.model} (round {round_no}) ...")
        prompt = reviewer.build_prompt(
            work.task, work.plan, work.diff(), run.state.checks, work.rules
        )
        review = reviewer.review(
            prompt,
            round_no=round_no,
            timeout_s=run.time_left(run.config.limits.agent_timeout_minutes),
        )
        outcome.review = review
        history.append({"round": round_no, **review.model_dump(mode="json")})
        atomic_write_json(run.store.path(run.state.run_id, "review.json"), history)
        run.state.review_rounds = round_no
        run.state.verdict = review.verdict
        run.store.save(run.state)
        run.echo(f"orch: review: {review.verdict}, {len(review.issues)} issue(s)")
        if review.needs_human_decision:
            questions = "; ".join(q.question for q in review.needs_human_decision)
            raise StopRun(f"the reviewer needs your decision: {questions}")
        if review.verdict == "approve":
            return
        if round_no <= fix_rounds:
            work.fix_review(_render_issues(review), round_no)
    titles = "; ".join(i.title for i in review.issues)
    raise StopRun(f"the reviewer still requests changes after {fix_rounds} fix round(s): {titles}")


def _render_issues(review: Review) -> str:
    lines = [review.summary, ""]
    for n, issue in enumerate(review.issues, 1):
        where = f" ({issue.where()})" if issue.file else ""
        lines.append(f"{n}. [{issue.severity}] {issue.title}{where}\n   {issue.detail}")
    return "\n".join(lines)


def _plan_gate_reason(planned: PlanOutcome) -> str:
    reasons = []
    if planned.plan and planned.plan.open_questions:
        reasons.append(
            f"the plan has {len(planned.plan.open_questions)} open question(s): "
            "add your answers to the task text and run again"
        )
    if planned.protected:
        files = sorted({f for hits in planned.protected.values() for f, _ in hits})
        reasons.append(f"the plan would change protected paths ({', '.join(files)})")
    return "; ".join(reasons)

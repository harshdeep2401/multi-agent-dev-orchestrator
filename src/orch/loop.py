"""The run state machine: PLAN -> plan gate -> STEPS -> full tier -> REVIEW -> write-back -> PR.

The work on each step is in ``work.py``, the push and PR in ``publish.py``. Every phase reads
what is already done from the run's state, so ``resume_run`` is the same pipeline entered
again. A run asks you when it needs you (``gate.py``); with nobody to ask, it stops.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from orch import choices, registry
from orch.accounts import Account, resolve_accounts
from orch.backends import BackendFactory, make_backend
from orch.brief import Brief, find_documents, make_brief, render_documents, repo_path
from orch.budget import BudgetExceededError
from orch.config import ConfigError, OrchestratorConfig, load_config
from orch.context import Echo, RunContext, StopRun, UserStopped
from orch.env import Env
from orch.gate import Asker
from orch.git_ops import Git, GitError, GuardrailError, Worktree, create_worktree, slugify
from orch.ledger import UsageLedger
from orch.logging_utils import redact
from orch.notify import Notifier
from orch.plan import Plan
from orch.planfile import parse_plan
from orch.publish import publish
from orch.repo_context import build_repo_context
from orch.roles.base import UsageLimitError
from orch.roles.drafter import Drafter, render_plan
from orch.roles.planner import PlannerError
from orch.roles.reviewer import Review, ReviewerError
from orch.stages import PlanOutcome as PlanOutcome  # what run_plan_only returns
from orch.stages import last_review, make_plan, plan_gate, review_loop
from orch.state import (
    Phase,
    RunCancelled,
    RunState,
    RunStore,
    StateError,
    StepState,
    atomic_write_json,
    atomic_write_text,
)
from orch.usage_limits import UsageLimits
from orch.user_config import UserConfig, load_user_config
from orch.work import FULL_FIX, Work
from orch.workspace import assign_ports, read_test_secrets, redaction_values
from orch.writeback import write_back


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
    def skipped(self) -> list[str]:
        steps = [f"step {s.id}" for s in self.state.steps if s.status == "skipped"]
        return steps + [f"{f.name} fix" for f in self.state.fixes if f.status == "skipped"]

    @property
    def commits(self) -> list[str]:
        work = [w.commit for w in [*self.state.steps, *self.state.fixes]]
        return [c for c in [*work, self.state.writeback_commit] if c]


def _for_plan(config: OrchestratorConfig, brief: Brief) -> OrchestratorConfig:
    """The plan file is orch's to update: agents may not change it."""
    if brief.plan_path is None:
        return config
    protected = [*config.protected_paths, brief.plan_path]
    return config.model_copy(update={"protected_paths": protected})


def run_plan_only(
    repo_root: Path,
    task: str,
    *,
    plan_file: str | None = None,
    phase: str | None = None,
    docs: Sequence[str] = (),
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
    brief = make_brief(
        repo_root, config, task, plan=plan_file, phase=phase, docs=docs, for_run=False
    )
    config = _for_plan(config, brief)
    store = RunStore(repo_root)
    state = store.create(brief.title, base_branch=config.base_branch, now=clock(), plan_only=True)
    state.plan_file, state.plan_phase = brief.plan_path, brief.phase_id
    echo(f"orch: run {state.run_id} (plan only)")
    for warning in brief.warnings:
        echo(f"orch: warning: {warning}")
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
        return make_plan(run, brief, account, repo_root)
    except UsageLimitError as exc:
        run.move("paused_usage_limit", str(exc))
        return PlanOutcome(state, error=f"usage limit reached: {exc}")
    except (PlannerError, BudgetExceededError, ConfigError, OSError) as exc:
        state.error = str(exc)
        run.move("failed", str(exc))
        return PlanOutcome(state, error=str(exc))


@dataclass
class DraftOutcome:
    state: RunState
    # The plan file written, relative to the repo.
    path: str | None = None
    error: str | None = None


def run_plan_draft(
    repo_root: Path,
    topic: str,
    *,
    docs: Sequence[str] = (),
    note: str = "",
    echo: Echo,
    clock: Callable[[], datetime] = datetime.now,
    backend_factory: BackendFactory | None = None,
    config: OrchestratorConfig | None = None,
    user_config: UserConfig | None = None,
    ledger: UsageLedger | None = None,
) -> DraftOutcome:
    """Draft a plan file from documents, in your checkout and uncommitted, for you to edit."""
    config = config or load_config(repo_root)
    user_config = user_config or load_user_config()
    account = resolve_accounts(config, user_config)["planner"]
    topic = " ".join(topic.split())
    if not topic:
        raise ConfigError("The topic is empty.")
    documents = find_documents(repo_root, docs, committed=None)
    name = f"{clock():%Y-%m}-{slugify(topic)}.md"
    relative = repo_path(repo_root, f"{config.plans.dir}/{name}", "plan")
    target = repo_root / relative
    if target.exists():
        raise ConfigError(f"{relative} already exists: edit it, or choose another topic")

    store = RunStore(repo_root)
    state = store.create(
        f"plan {topic}", base_branch=config.base_branch, now=clock(), plan_only=True
    )
    echo(f"orch: run {state.run_id} (plan draft)")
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
    role = config.roles.planner
    try:
        drafter = Drafter(
            backend=run.backend_factory(role.backend, run.agent_env(account)),
            role=role,
            caller=run.caller(account),
            config=config,
            workdir=repo_root,
            log_dir=store.logs_dir(state.run_id),
            timeout_s=run.time_left(config.limits.agent_timeout_minutes),
        )
        run.move("planning", f"{role.backend}/{role.model}")
        echo(f"orch: drafting the plan with {role.backend} / {role.model} ({account.name}) ...")
        task = f"{topic}\n\n{note.strip()}".strip()
        draft = drafter.draft(
            task,
            build_repo_context(repo_root, config.instructions_file),
            render_documents(repo_root, documents),
        )
        text = redact(render_plan(topic, draft, documents))
        parse_plan(text, relative)
        atomic_write_text(target, text)
    except UsageLimitError as exc:
        run.move("paused_usage_limit", str(exc))
        return DraftOutcome(state, error=f"usage limit reached: {exc}")
    except (PlannerError, BudgetExceededError, ConfigError, OSError) as exc:
        state.error = str(exc)
        run.move("failed", str(exc))
        return DraftOutcome(state, error=str(exc))
    run.move("done", relative)
    return DraftOutcome(state, path=relative)


# --------------------------------------------------------------------------- full runs


def run_task(
    repo_root: Path,
    task: str,
    *,
    plan_file: str | None = None,
    phase: str | None = None,
    docs: Sequence[str] = (),
    echo: Echo,
    clock: Callable[[], datetime] = datetime.now,
    backend_factory: BackendFactory | None = None,
    config: OrchestratorConfig | None = None,
    user_config: UserConfig | None = None,
    ledger: UsageLedger | None = None,
    asker: Asker | None = None,
    notifier: Notifier | None = None,
    on_start: Callable[[str], None] = lambda _: None,
) -> RunOutcome:
    """Plan ``task`` and carry out every step on a new ``orch/`` branch in its own worktree.

    With ``plan_file`` and ``phase``, the work is that phase (``task`` adds notes to it), and
    the last commit updates the plan file. ``asker`` answers its questions; without one a run
    that needs you stops.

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
    brief = make_brief(
        repo_root, config, task, plan=plan_file, phase=phase, docs=docs, for_run=True
    )
    config = _for_plan(config, brief)

    store = RunStore(repo_root)
    state = store.create(brief.title, base_branch=config.base_branch, now=clock(), plan_only=False)
    state.plan_file, state.plan_phase = brief.plan_path, brief.phase_id
    atomic_write_json(store.path(state.run_id, "brief.json"), asdict(brief))
    registry.remember(repo_root)
    on_start(state.run_id)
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
        asker=asker,
        notifier=notifier,
        subject=_subject(brief),
        secrets=tuple(redaction_values(secrets)),
    )

    def prepare() -> Worktree:
        worktree = create_worktree(
            repo_root,
            base_branch=config.base_branch,
            task=brief.title,
            worktree_root=user_config.worktrees_dir(repo_root),
            run_id=state.run_id,
            now=clock(),
        )
        state.branch = worktree.branch
        state.worktree = str(worktree.path)
        state.base_sha = worktree.base_sha
        state.ports = assign_ports(config.ports_for_tests)
        store.save(state)
        echo(f"orch: branch {worktree.branch} in {worktree.path}")
        return worktree

    return _drive(run, brief, accounts, secrets, prepare)


def resume_run(
    repo_root: Path,
    run_id: str,
    *,
    echo: Echo,
    clock: Callable[[], datetime] = datetime.now,
    backend_factory: BackendFactory | None = None,
    user_config: UserConfig | None = None,
    ledger: UsageLedger | None = None,
    asker: Asker | None = None,
    notifier: Notifier | None = None,
    account_overrides: dict[str, str] | None = None,
    automatic: bool = False,
) -> RunOutcome:
    """Continue a run from where it stopped, asking its waiting question again.

    It keeps the task and plan phase it started with, whatever the base branch says now.
    ``account_overrides`` are accounts you agreed to replace; ``automatic`` is the service
    resuming, which waits out a usage limit instead of trying at once.
    Raises ConfigError, StateError or GitError when there is nothing to continue.
    """
    store = RunStore(repo_root)
    state = store.load(run_id)
    if state.plan_only:
        raise StateError(f"run {run_id} only planned: there is nothing to resume")
    if state.phase == "done":
        raise StateError(f"run {run_id} is finished")
    brief = _load_brief(store, run_id)
    if not (state.worktree and state.branch and state.base_sha and Path(state.worktree).is_dir()):
        raise StateError(f"run {run_id} has no worktree to continue in: start a new run")
    config = _for_plan(load_config(repo_root), brief)
    user_config = user_config or load_user_config()
    accounts = resolve_accounts(config, user_config)
    overrides = {**state.account_overrides, **(account_overrides or {})}
    accounts = _override(accounts, overrides, user_config)
    secrets = read_test_secrets(repo_root, config.secrets_for_tests)
    worktree = Worktree(
        path=Path(state.worktree),
        branch=state.branch,
        base_branch=state.base_branch,
        base_sha=state.base_sha,
    )
    registry.remember(repo_root)
    run = RunContext(
        store,
        state,
        config,
        user_config,
        ledger or UsageLedger(),
        clock,
        backend_factory or make_backend,
        echo,
        asker=asker,
        notifier=notifier,
        subject=_subject(brief),
        secrets=tuple(redaction_values(secrets)),
    )

    def prepare() -> Worktree:
        echo(f"orch: resuming run {run_id} ({state.phase})")
        # The time nothing was running doesn't count against max_runtime_minutes.
        state.idle_s += max((clock() - state.updated_at).total_seconds(), 0.0)
        state.error = None
        store.clear_cancel(run_id)
        if overrides != state.account_overrides:
            state.account_overrides = overrides
            # A coder session lives in the old account's folder: start new ones.
            for work in [*state.steps, *state.fixes]:
                if work.commit is None:
                    work.session_id = None
        if not automatic:
            for account in accounts.values():
                UsageLimits().retry_now(account.name, clock())
        return worktree

    return _drive(run, brief, accounts, secrets, prepare)


def _override(
    accounts: dict[str, Account], overrides: dict[str, str], user: UserConfig
) -> dict[str, Account]:
    """Swap the accounts you agreed to replace."""
    swapped = dict(accounts)
    for role, account in accounts.items():
        if (name := overrides.get(account.name)) is None:
            continue
        other = user.accounts.get(name)
        if other is None:
            raise ConfigError(f"account {name!r} is no longer in your user config")
        swapped[role] = Account(name, other.backend, other.config_dir)
    return swapped


def _subject(brief: Brief) -> str:
    """The phase or task, as messages name it."""
    return brief.title.splitlines()[0][:80]


def _load_brief(store: RunStore, run_id: str) -> Brief:
    try:
        data = json.loads(store.path(run_id, "brief.json").read_text(encoding="utf-8"))
        for name in ("documents", "warnings"):
            data[name] = tuple(data[name])
        return Brief(**data)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise StateError(f"run {run_id} can't be resumed: its brief.json is unreadable") from exc


def _drive(
    run: RunContext,
    brief: Brief,
    accounts: dict[str, Account],
    secrets: dict[str, str],
    prepare: Callable[[], Worktree],
) -> RunOutcome:
    """Run the pipeline, holding the run's lock, and record why it stopped if it did."""
    state = run.state
    outcome = RunOutcome(state)

    def stop(phase: Phase, reason: str, notice: str = "") -> RunOutcome:
        outcome.reason = redact(reason, run.secrets)
        state.error = outcome.reason
        run.move(phase, outcome.reason)
        if notice:
            run.notify(f"{notice}: {outcome.reason.splitlines()[0][:300]}")
        return outcome

    lock = run.store.lock(state.run_id)
    try:
        worktree = prepare()
        while True:
            try:
                _execute(run, brief, accounts, secrets, worktree, outcome)
                return outcome
            except BudgetExceededError as exc:
                _raise_limit(run, exc)  # raises unless you allow more
    except UsageLimitError as exc:
        notice = f"Paused, as is every run on this account (`orch resume {state.run_id}`)"
        return stop(
            "paused_usage_limit",
            f"usage limit reached: {exc}",
            notice if exc.announce else "",
        )
    except (UserStopped, RunCancelled) as exc:
        state.pending = None
        return stop("cancelled", str(exc))
    except StopRun as exc:
        return stop("waiting_decision", str(exc), "Stopped, needs you")
    except (
        PlannerError,
        ReviewerError,
        ConfigError,
        StateError,
        GitError,
        GuardrailError,
        OSError,
    ) as exc:
        return stop("failed", str(exc), "Run failed")
    finally:
        lock.release()


def _raise_limit(run: RunContext, exc: BudgetExceededError) -> None:
    """Ask for a bigger allowance. Returns only if you grant one."""
    limits = run.config.limits
    cost = limits.max_notional_cost_usd or 0.0
    more = {
        "agent_calls": f"{limits.max_agent_calls} agent calls",
        "runtime": f"{limits.max_runtime_minutes} minutes",
        "cost": f"${cost:.2f} notional",
    }[exc.limit]
    answer = run.ask(choices.limit(exc, more))
    if answer.key != "more":
        raise UserStopped(f"you stopped the run: {exc}")
    if exc.limit == "agent_calls":
        run.state.extra_agent_calls += limits.max_agent_calls
    elif exc.limit == "runtime":
        run.state.extra_runtime_minutes += limits.max_runtime_minutes
    else:
        run.state.extra_cost_usd += cost
    run.store.save(run.state)


def _execute(
    run: RunContext,
    brief: Brief,
    accounts: dict[str, Account],
    secrets: dict[str, str],
    worktree: Worktree,
    outcome: RunOutcome,
) -> None:
    """Every phase not yet done, in order."""
    state = run.state
    run.check_cancelled()

    def on_plan(plan: Plan) -> None:
        outcome.plan = plan

    def on_review(review: Review) -> None:
        outcome.review = review

    plan = plan_gate(run, brief, accounts["planner"], worktree.path, on_plan)
    if not state.steps:
        state.steps = [StepState(id=s.id, title=s.title) for s in plan.steps]
        run.store.save(state)
    work = Work(run, brief.text, plan, worktree, accounts["coder"], secrets)
    work.run_steps()
    work.finish_fixes()
    if not outcome.commits:  # with nothing committed there is nothing to test or review
        state.pending = None
        run.move("done", f"no commits on {state.branch}")
        return
    if not state.full_done:
        if FULL_FIX not in work.skipped_fixes():  # skipped by you: don't run it all again
            work.run_full()
        state.full_done = True
        run.store.save(state)
    if not state.review_done:
        review_loop(run, work, accounts["reviewer"], on_review)
        state.review_done = True
        run.store.save(state)
    else:
        outcome.review = last_review(run)
    if not state.writeback_done:
        write_back(run, work, brief)
        state.writeback_done = True
        run.store.save(state)
    publish(run, brief, plan)


# --------------------------------------------------------------------- push and cancel


def push_run(
    repo_root: Path,
    run_id: str,
    *,
    echo: Echo,
    clock: Callable[[], datetime] = datetime.now,
    user_config: UserConfig | None = None,
    notifier: Notifier | None = None,
) -> str:
    """Push a finished run's branch and open its PR, as you asked. Returns what happened."""
    store = RunStore(repo_root)
    state = store.load(run_id)
    if state.phase not in ("ready_not_pushed", "waiting_push"):
        if state.pr_url:
            return f"run {run_id} already has a PR: {state.pr_url}"
        raise StateError(
            f"run {run_id} is {state.phase}: only a finished, unpushed run can be pushed"
        )
    brief = _load_brief(store, run_id)
    config = _for_plan(load_config(repo_root), brief)
    user_config = user_config or load_user_config()
    try:
        source = store.path(run_id, "plan.json").read_text(encoding="utf-8")
        plan = Plan.model_validate_json(source)
    except (OSError, ValueError) as exc:
        raise StateError(f"run {run_id}: plan.json is unreadable") from exc
    dotenv = Env.load(repo_root, environ={}).dotenv
    secrets = {name: dotenv.get(name, "") for name in config.secrets_for_tests}
    run = RunContext(
        store,
        state,
        config,
        user_config,
        UsageLedger(),
        clock,
        make_backend,
        echo,
        notifier=notifier,
        subject=_subject(brief),
        secrets=tuple(redaction_values(secrets)),
    )
    lock = store.lock(run_id)
    try:
        publish(run, brief, plan, asked=True)
    finally:
        lock.release()
    if state.pr_url:
        return f"PR ready: {state.pr_url}"
    return f"not pushed: {state.history[-1].note}"


def cancel_run(
    repo_root: Path, run_id: str, *, clock: Callable[[], datetime] = datetime.now
) -> str:
    """Cancel a run. Its branch and worktree are kept. Returns what happened."""
    store = RunStore(repo_root)
    state = store.load(run_id)
    if state.phase in ("done", "cancelled"):
        return f"run {run_id} is already {state.phase}"
    if store.is_busy(run_id):
        store.request_cancel(run_id)
        return f"run {run_id} will stop before its next agent call or test"
    state.pending = None
    state.error = "you cancelled this run"
    store.transition(state, "cancelled", state.error, clock())
    return f"run {run_id} cancelled; its branch and worktree are kept"

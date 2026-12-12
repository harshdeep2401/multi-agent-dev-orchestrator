"""The run state machine: INIT -> PLAN -> plan gate -> STEPS (code, fast tier, commit).

The full tier and review loop arrive in milestone 7; asking you at the gate, resume and the PR
in milestone 9. Until then a run that needs you stops with its state saved.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from orch.accounts import Account, agent_environ, resolve_accounts, stripped_env_vars
from orch.backends import BackendFactory, make_backend
from orch.budget import BudgetExceededError, remaining_runtime_s
from orch.config import ConfigError, OrchestratorConfig, RoleConfig, load_config, named_commands
from orch.env import child_environ
from orch.git_ops import Git, GitError, GuardrailError, Worktree, create_worktree
from orch.ledger import UsageLedger
from orch.logging_utils import redact
from orch.plan import Plan, PlanStep, protected_hits_in_plan, render_markdown
from orch.repo_context import build_repo_context, is_secret_path
from orch.roles.base import AgentCaller, UsageLimitError
from orch.roles.coder import Coder, commit_subject
from orch.roles.planner import Planner, PlannerError
from orch.state import Phase, RunState, RunStore, StepState, atomic_write_json, atomic_write_text
from orch.tests_runner import SubprocessTestRunner
from orch.user_config import UserConfig, load_user_config
from orch.workspace import (
    assign_ports,
    command_environ,
    delete_files,
    files_containing,
    protected_changes,
    read_test_secrets,
    redaction_values,
)

# Console output: one line per phase (spec §12). Tests pass a list's append.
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


@dataclass
class RunOutcome:
    state: RunState
    plan: Plan | None = None
    # Why the run stopped before finishing; None when every step is committed.
    reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.reason is None

    @property
    def commits(self) -> list[str]:
        return [s.commit for s in self.state.steps if s.commit]


class _Stop(Exception):
    """The run needs the user: stop, keeping everything."""


@dataclass
class _Run:
    """What one run's phases share."""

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

    def plan(self, task: str, account: Account, workdir: Path) -> PlanOutcome:
        """One planner call (plus retry) in ``workdir``; writes plan.json and plan.md."""
        role: RoleConfig = self.config.roles.planner
        planner = Planner(
            backend=self.backend_factory(role.backend, self.agent_env(account)),
            role=role,
            caller=self.caller(account),
            config=self.config,
            workdir=workdir,
            log_dir=self.store.logs_dir(self.state.run_id),
            timeout_s=self.time_left(self.config.limits.agent_timeout_minutes),
        )
        self.move("planning", f"{role.backend}/{role.model}")
        self.echo(f"orch: planning with {role.backend} / {role.model} ({account.name}) ...")
        plan = planner.plan(task, build_repo_context(workdir, self.config.instructions_file))
        protected = protected_hits_in_plan(plan, self.config.effective_protected_paths)
        run_dir = self.store.run_dir(self.state.run_id)
        atomic_write_json(run_dir / "plan.json", plan.model_dump(mode="json"))
        atomic_write_text(run_dir / "plan.md", render_markdown(plan, protected))
        note = f"{len(plan.steps)} steps, {len(plan.open_questions)} open questions"
        if protected:
            note += f", protected paths in steps {sorted(protected)}"
        self.move("planned", note)
        return PlanOutcome(self.state, plan=plan, protected=protected)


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
    run = _Run(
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
        return run.plan(task, account, repo_root)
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
    run = _Run(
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

        planned = run.plan(task, accounts["planner"], worktree.path)
        outcome.plan = plan = planned.plan
        if plan is None:  # plan() raises instead; this is for the type checker
            return stop("failed", "the planner returned no plan")
        if planned.needs_decision:
            return stop("waiting_decision", _plan_gate_reason(planned))

        state.steps = [StepState(id=s.id, title=s.title) for s in plan.steps]
        store.save(state)
        _Steps(run, task, plan, worktree, accounts["coder"], secrets).run_all()
    except UsageLimitError as exc:
        return stop("paused_usage_limit", f"usage limit reached: {exc}")
    except (_Stop, BudgetExceededError) as exc:
        return stop("waiting_decision", str(exc))
    except (PlannerError, GitError, GuardrailError, OSError) as exc:
        return stop("failed", str(exc))

    run.move("done", f"{len(outcome.commits)} commits on {state.branch}")
    return outcome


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


class _Steps:
    """Carry out the plan's steps: code, run the fast tier, fix, commit."""

    def __init__(
        self,
        run: _Run,
        task: str,
        plan: Plan,
        worktree: Worktree,
        account: Account,
        secrets: dict[str, str],
    ) -> None:
        self.ctx = run
        self.task = task
        self.plan = plan
        self.worktree = worktree
        self.masked = redaction_values(secrets)
        config = run.config
        # Commit hooks run with this: no API keys for them either.
        self.git = Git(worktree.path, env=child_environ(stripped_env_vars(run.user)), worktree=True)
        self.coder = Coder(
            backend=run.backend_factory(config.roles.coder.backend, run.agent_env(account)),
            role=config.roles.coder,
            caller=run.caller(account),
            config=config,
            workdir=worktree.path,
            log_dir=run.store.logs_dir(run.state.run_id),
        )
        self.command_env = command_environ(run.user, secrets, run.state.ports)
        # The committed rules, as the coder's worktree has them.
        self.rules = build_repo_context(
            worktree.path, config.instructions_file
        ).render_instructions()

    def run_all(self) -> None:
        for step, record in zip(self.plan.steps, self.ctx.state.steps, strict=True):
            record.status = "running"
            self._run_step(step, record)
            record.status = "done"
            self.ctx.store.save(self.ctx.state)

    def _run_step(self, step: PlanStep, record: StepState) -> None:
        limits = self.ctx.config.limits
        total = len(self.plan.steps)
        attempts = limits.max_fix_attempts_per_step + 1
        start = self.git.rev("HEAD")
        diff = redact(self.git.diff(self.worktree.base_sha), self.masked)
        prompt = self.coder.build_prompt(self.task, self.plan, step, diff, self.rules)
        feedback: str | None = None
        for attempt in range(1, attempts + 1):
            verb = "coding" if attempt == 1 else f"fixing (attempt {attempt}/{attempts})"
            self.ctx.move("coding", f"step {step.id}, attempt {attempt}")
            self.ctx.echo(f"orch: step {step.id}/{total} {verb}: {step.title}")
            if feedback is None:
                text = prompt
            elif record.session_id:
                text = self.coder.fix_prompt(feedback)
            else:  # no session to continue: start again with everything
                text = f"{prompt}\n{self.coder.fix_prompt(feedback)}"
            record.attempts = attempt
            result = self.coder.run(
                text,
                label=f"step{step.id}-coder-{attempt}",
                timeout_s=self.ctx.time_left(limits.agent_timeout_minutes),
                resume=record.session_id,
            )
            record.session_id = result.session_id or record.session_id
            self.ctx.store.save(self.ctx.state)
            self._guard_protected(start, step)
            if result.output is None:
                self.ctx.echo(
                    f"orch: the coder call failed: {redact(str(result.error), self.masked)}"
                )
                feedback = redact(f"The call failed: {result.error}", self.masked)
                continue
            deletion = delete_files(self.worktree.path, result.output.delete_files, self.ctx.config)
            if deletion.refused:
                self.ctx.echo(f"orch: refused to delete {'; '.join(deletion.refused)}")
                feedback = "These deletions were refused:\n" + "\n".join(deletion.refused)
                continue
            feedback = self._test(step, attempt)
            # The tests run the new code, so look again at what changed.
            self._guard_protected(start, step)
            if feedback is None:
                self._commit(start, step, record, result.output.commit_message)
                return
        raise _Stop(
            f"step {step.id} still fails after {attempts} attempt(s); nothing of it was "
            f"committed. Last problem: {(feedback or '').splitlines()[0]}"
        )

    def _test(self, step: PlanStep, attempt: int) -> str | None:
        """Run the fast tier. None if it passed, else what the coder should see."""
        fast = self.ctx.config.tests.fast
        self.ctx.move("testing", f"step {step.id}, attempt {attempt}")
        runner = SubprocessTestRunner(
            env=self.command_env,
            log_dir=self.ctx.store.logs_dir(self.ctx.state.run_id),
            timeout_s=self.ctx.time_left(fast.timeout_minutes),
            secrets=self.masked,
        )
        result = runner.run(
            named_commands("fast", fast),
            self.worktree.path,
            label=f"step{step.id}-attempt{attempt}-",
        )
        failed = result.failed
        if failed is None:
            self.ctx.echo(f"orch: fast tier passed ({len(result.outcomes)} command(s))")
            return None
        self.ctx.echo(f"orch: fast tier: `{failed.command}` {failed.status_word()}")
        return redact(result.feedback(), self.masked)

    def _guard_protected(self, since: str, step: PlanStep) -> None:
        hits = protected_changes(self.git, since, self.ctx.config)
        if hits:
            shown = ", ".join(f"{path} (matches {pattern})" for path, pattern in hits.items())
            raise _Stop(f"step {step.id} changed protected paths: {shown}; nothing was committed")

    def _commit(self, since: str, step: PlanStep, record: StepState, proposed: str) -> None:
        changed = self.git.changed_files(since)
        unsafe = [p for p in changed if is_secret_path(p)]
        unsafe += files_containing(self.worktree.path, changed, self.masked)
        if unsafe:
            raise _Stop(
                f"step {step.id} would commit secrets ({', '.join(sorted(set(unsafe)))}); "
                "nothing was committed"
            )
        subject = redact(commit_subject(proposed, step.title), self.masked)
        record.commit = self.git.commit_all(subject, self.ctx.config.base_branch)
        if record.commit:
            self.ctx.echo(f"orch: committed {record.commit[:8]} {subject}")
        else:
            self.ctx.echo(f"orch: step {step.id} needed no changes")

"""The coder's work in the worktree: each plan step, then fixes for the full tier and reviews.

Every piece of work follows one cycle: coder session, the test tiers that must pass, fixes in
the same session, one commit. Protected paths and secrets are checked here, in code.
"""

from __future__ import annotations

from dataclasses import dataclass

from orch.accounts import Account, stripped_env_vars
from orch.config import FullTierConfig, named_commands
from orch.context import RunContext, StopRun
from orch.env import child_environ
from orch.git_ops import Git, Worktree
from orch.gpu import gpu_lock
from orch.logging_utils import redact
from orch.plan import Plan, PlanStep
from orch.repo_context import build_repo_context, is_secret_path
from orch.roles.coder import Coder, commit_subject
from orch.state import FixState, StepState, WorkState
from orch.tests_runner import SubprocessTestRunner, TestResult
from orch.workspace import (
    command_environ,
    delete_files,
    files_containing,
    protected_changes,
    redaction_values,
)


@dataclass(frozen=True)
class _Unit:
    """One piece of work that ends in (at most) one commit."""

    # Names it in messages, e.g. "step 2".
    name: str
    # Prefixes its log files, e.g. "step2".
    label: str
    record: WorkState
    # The first prompt of its session.
    prompt: str
    # Test tiers that must pass before the commit, in order.
    tiers: list[str]
    # Coder sessions allowed.
    attempts: int
    # For the commit subject, if the coder's own isn't usable.
    kind: str
    title: str


class Work:
    def __init__(
        self,
        ctx: RunContext,
        task: str,
        plan: Plan,
        worktree: Worktree,
        account: Account,
        secrets: dict[str, str],
    ) -> None:
        self.ctx = ctx
        self.task = task
        self.plan = plan
        self.worktree = worktree
        self.masked = redaction_values(secrets)
        config = ctx.config
        # Commit hooks run with this: no API keys for them either.
        self.git = Git(worktree.path, env=child_environ(stripped_env_vars(ctx.user)), worktree=True)
        self.coder = Coder(
            backend=ctx.backend_factory(config.roles.coder.backend, ctx.agent_env(account)),
            role=config.roles.coder,
            caller=ctx.caller(account),
            config=config,
            workdir=worktree.path,
            log_dir=ctx.store.logs_dir(ctx.state.run_id),
        )
        self.command_env = command_environ(ctx.user, secrets, ctx.state.ports)
        # The committed rules, as the coder's worktree has them.
        self.rules = build_repo_context(
            worktree.path, config.instructions_file
        ).render_instructions()

    def diff(self) -> str:
        """Everything committed by this run so far, masked."""
        return redact(self.git.diff(self.worktree.base_sha), self.masked)

    # ------------------------------------------------------------------ the pieces of work

    def run_steps(self) -> None:
        total = len(self.plan.steps)
        for step, record in zip(self.plan.steps, self.ctx.state.steps, strict=True):
            record.status = "running"
            unit = self._step_unit(step, record)
            self._carry_out(unit, f"step {step.id}/{total}", f": {step.title}")
            record.status = "done"
            self.ctx.store.save(self.ctx.state)

    def run_full(self) -> None:
        """The full tier once, after all steps; a failure goes to the coder."""
        if self.ctx.config.tests.full is None:
            return
        start = self.git.rev("HEAD")
        feedback = self._test("full", "full-", "after all steps")
        self._guard_protected(start, "the full tier")
        if feedback is None:
            return
        attempts = self.ctx.config.limits.max_fix_attempts_per_step
        if not attempts:
            raise StopRun("the full tier failed and no fix attempts are allowed")
        self._follow_up("full", "the full-tier fix", feedback, attempts, from_review=False)

    def fix_review(self, issues: str, round_no: int) -> None:
        attempts = self.ctx.config.limits.max_fix_attempts_per_step + 1
        self._follow_up(
            f"review{round_no}", f"review fix {round_no}", issues, attempts, from_review=True
        )

    def _step_unit(self, step: PlanStep, record: StepState) -> _Unit:
        return _Unit(
            name=f"step {step.id}",
            label=f"step{step.id}",
            record=record,
            prompt=self.coder.build_prompt(self.task, self.plan, step, self.diff(), self.rules),
            tiers=["fast"],
            attempts=self.ctx.config.limits.max_fix_attempts_per_step + 1,
            kind="feat",
            title=step.title,
        )

    def _follow_up(
        self, label: str, name: str, problem: str, attempts: int, *, from_review: bool
    ) -> None:
        # What passed before must still pass: the fast tier, and the full tier if there is one.
        tiers = [tier for tier, _ in self.ctx.config.tests.tiers()]
        record = FixState(name=label)
        self.ctx.state.fixes.append(record)
        unit = _Unit(
            name=name,
            label=label,
            record=record,
            prompt=self.coder.follow_up_prompt(
                self.task,
                self.plan,
                from_review=from_review,
                problem=problem,
                tiers=tiers,
                diff=self.diff(),
                rules=self.rules,
            ),
            tiers=tiers,
            attempts=attempts,
            kind="fix",
            title="address review comments" if from_review else "make the full test tier pass",
        )
        self._carry_out(unit, f"{name.removeprefix('the ')}:", "")

    # ------------------------------------------------------------------ the cycle

    def _carry_out(self, unit: _Unit, heading: str, suffix: str) -> None:
        limits = self.ctx.config.limits
        record = unit.record
        start = self.git.rev("HEAD")
        feedback: str | None = None
        for attempt in range(1, unit.attempts + 1):
            fixing = f"fixing (attempt {attempt}/{unit.attempts})"
            verb = "coding" if attempt == 1 else fixing
            self.ctx.move("coding", f"{unit.name}, attempt {attempt}")
            self.ctx.echo(f"orch: {heading} {verb}{suffix}")
            if feedback is None:
                text = unit.prompt
            elif record.session_id:
                text = self.coder.fix_prompt(feedback)
            else:  # no session to continue: start again with everything
                text = f"{unit.prompt}\n{self.coder.fix_prompt(feedback)}"
            record.attempts = attempt
            result = self.coder.run(
                text,
                label=f"{unit.label}-coder-{attempt}",
                timeout_s=self.ctx.time_left(limits.agent_timeout_minutes),
                resume=record.session_id,
            )
            record.session_id = result.session_id or record.session_id
            self.ctx.store.save(self.ctx.state)
            self._guard_protected(start, unit.name)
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
            feedback = self._verify(unit, attempt)
            # The tests run the new code, so look again at what changed.
            self._guard_protected(start, unit.name)
            if feedback is None:
                self._commit(start, unit, result.output.commit_message)
                return
        raise StopRun(
            f"{unit.name} still fails after {unit.attempts} attempt(s); nothing of it was "
            f"committed. Last problem: {(feedback or '').splitlines()[0]}"
        )

    def _verify(self, unit: _Unit, attempt: int) -> str | None:
        """Run the unit's tiers. None if all passed, else what the coder should see."""
        for tier in unit.tiers:
            # Fast-tier logs keep the short name; other tiers say which they are.
            part = "" if tier == "fast" else f"{tier}-"
            label = f"{unit.label}-attempt{attempt}-{part}"
            feedback = self._test(tier, label, f"{unit.name}, attempt {attempt}")
            if feedback is not None:
                return feedback
        return None

    def _test(self, tier: str, label: str, note: str) -> str | None:
        config = dict(self.ctx.config.tests.tiers())[tier]
        self.ctx.move("testing", f"{tier} tier, {note}")
        if isinstance(config, FullTierConfig) and config.gpu:
            with gpu_lock(
                self.ctx.time_left(self.ctx.config.limits.max_runtime_minutes), self.ctx.echo
            ):
                result = self._run_tier(tier, label)
        else:
            result = self._run_tier(tier, label)
        self.ctx.state.checks[tier] = result.summary()
        self.ctx.store.save(self.ctx.state)
        failed = result.failed
        if failed is None:
            self.ctx.echo(f"orch: {tier} tier passed ({len(result.outcomes)} command(s))")
            return None
        self.ctx.echo(f"orch: {tier} tier: `{failed.command}` {failed.status_word()}")
        return redact(result.feedback(), self.masked)

    def _run_tier(self, tier: str, label: str) -> TestResult:
        config = dict(self.ctx.config.tests.tiers())[tier]
        runner = SubprocessTestRunner(
            env=self.command_env,
            log_dir=self.ctx.store.logs_dir(self.ctx.state.run_id),
            # Taken after any wait for the GPU, so waiting doesn't eat the tier's own timeout.
            timeout_s=self.ctx.time_left(config.timeout_minutes),
            secrets=self.masked,
        )
        return runner.run(named_commands(tier, config), self.worktree.path, label=label)

    def _guard_protected(self, since: str, name: str) -> None:
        hits = protected_changes(self.git, since, self.ctx.config)
        if hits:
            shown = ", ".join(f"{path} (matches {pattern})" for path, pattern in hits.items())
            raise StopRun(f"{name} changed protected paths: {shown}; nothing was committed")

    def _commit(self, since: str, unit: _Unit, proposed: str) -> None:
        changed = self.git.changed_files(since)
        unsafe = [p for p in changed if is_secret_path(p)]
        unsafe += files_containing(self.worktree.path, changed, self.masked)
        if unsafe:
            raise StopRun(
                f"{unit.name} would commit secrets ({', '.join(sorted(set(unsafe)))}); "
                "nothing was committed"
            )
        subject = redact(commit_subject(proposed, unit.title, unit.kind), self.masked)
        unit.record.commit = self.git.commit_all(subject, self.ctx.config.base_branch)
        self.ctx.store.save(self.ctx.state)
        if unit.record.commit:
            self.ctx.echo(f"orch: committed {unit.record.commit[:8]} {subject}")
        else:
            self.ctx.echo(f"orch: {unit.name} needed no changes")

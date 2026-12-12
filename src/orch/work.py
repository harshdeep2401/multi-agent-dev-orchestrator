"""The coder's work in the worktree: each plan step, then fixes for the full tier and reviews.

Every piece of work follows one cycle: coder session, the test tiers that must pass, fixes in
the same session, one commit. Protected paths and secrets are checked here, in code. An
interrupted piece of work is picked up again from the run's state and the worktree as it is.
"""

from __future__ import annotations

from dataclasses import dataclass

from orch import choices
from orch.accounts import Account, stripped_env_vars
from orch.config import FullTierConfig, named_commands
from orch.context import RunContext, StopRun, UserStopped
from orch.env import child_environ
from orch.git_ops import Git, Worktree
from orch.gpu import gpu_lock
from orch.logging_utils import redact
from orch.plan import Plan, PlanStep
from orch.questions import TEXT_KEY, render_decisions
from orch.repo_context import build_repo_context, is_secret_path
from orch.roles.coder import Coder, commit_subject
from orch.state import FixState, StepState, WorkState, atomic_write_text
from orch.tests_runner import SubprocessTestRunner, TestResult
from orch.workspace import (
    command_environ,
    delete_files,
    files_containing,
    may_be_allowed,
    protected_changes,
    redaction_values,
)

# The fix record of the full tier; review fixes are "review1", "review2" ...
FULL_FIX = "full"

RESUMED_PROMPT = """\
The run was stopped while you were working on this, and is now continuing. Your earlier changes
are still in the directory. Check that the work is complete, finish it, and answer with the same
JSON object as before, describing all of your work on this.
"""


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
    # Coder sessions allowed before you are asked.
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
        self.base_task = task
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
            allowed=ctx.state.allowed_paths,
        )
        self.command_env = command_environ(ctx.user, secrets, ctx.state.ports)
        # The committed rules, as the coder's worktree has them.
        self.rules = build_repo_context(
            worktree.path, config.instructions_file
        ).render_instructions()

    @property
    def task(self) -> str:
        """The task as it stands: what was asked, plus what you have decided since."""
        return self.base_task + render_decisions(self.ctx.state.decisions)

    def diff(self) -> str:
        """Everything committed by this run so far, masked."""
        return redact(self.git.diff(self.worktree.base_sha), self.masked)

    # ------------------------------------------------------------------ the pieces of work

    def run_steps(self) -> None:
        total = len(self.plan.steps)
        for step, record in zip(self.plan.steps, self.ctx.state.steps, strict=True):
            if record.status in ("done", "skipped"):
                continue
            if record.commit is None:
                record.status = "running"
                unit = self._step_unit(step, record)
                done = self._carry_out(unit, f"step {step.id}/{total}", f": {step.title}")
                record.status = "done" if done else "skipped"
            else:  # committed just before an interruption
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
        self._fix(FixState(name=FULL_FIX, problem=feedback))

    def fix_review(self, issues: str, round_no: int) -> bool:
        """False if you chose to skip the fix."""
        return self._fix(FixState(name=f"review{round_no}", problem=redact(issues, self.masked)))

    def finish_fixes(self) -> None:
        """Continue a fix that an earlier attempt of this run left unfinished."""
        for record in self.ctx.state.fixes:
            if record.status != "running":
                continue
            if record.commit is None:
                self._fix(record)
            else:
                record.status = "done"
                self.ctx.store.save(self.ctx.state)

    def skipped_fixes(self) -> set[str]:
        return {f.name for f in self.ctx.state.fixes if f.status == "skipped"}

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

    def _fix(self, record: FixState) -> bool:
        from_review = record.name != FULL_FIX
        limit = self.ctx.config.limits.max_fix_attempts_per_step
        # A review fix gets a first try plus the retries, like a step; a test failure only fixes.
        attempts = limit + 1 if from_review else max(limit, 1)
        name = (
            f"review fix {record.name.removeprefix('review')}"
            if from_review
            else "the full-tier fix"
        )
        # What passed before must still pass: the fast tier, and the full tier if there is one
        # (unless you chose to go on with it failing).
        tiers = [
            tier
            for tier, _ in self.ctx.config.tests.tiers()
            if not (tier == "full" and FULL_FIX in self.skipped_fixes())
        ]
        if record not in self.ctx.state.fixes:
            self.ctx.state.fixes.append(record)
        unit = _Unit(
            name=name,
            label=record.name,
            record=record,
            prompt=self.coder.follow_up_prompt(
                self.task,
                self.plan,
                from_review=from_review,
                problem=record.problem,
                tiers=tiers,
                diff=self.diff(),
                rules=self.rules,
            ),
            tiers=tiers,
            attempts=attempts,
            kind="fix",
            title="address review comments" if from_review else "make the full test tier pass",
        )
        done = self._carry_out(unit, f"{name.removeprefix('the ')}:", "")
        record.status = "done" if done else "skipped"
        self.ctx.store.save(self.ctx.state)
        return done

    # ------------------------------------------------------------------ the cycle

    def _carry_out(self, unit: _Unit, heading: str, suffix: str) -> bool:
        """Code, test, fix and commit one unit. False if you chose to skip it."""
        limits = self.ctx.config.limits
        record = unit.record
        start = self.git.rev("HEAD")
        checks = dict(self.ctx.state.checks)  # of the committed code, restored if skipped
        resumed = record.attempts > 0
        pending = self.ctx.state.pending
        # Stopped at "it still fails": ask that again before doing anything else.
        asking = pending is not None and pending.kind == "retries" and pending.topic == unit.label
        budget = 0 if asking else unit.attempts
        feedback = None if asking else self._guard_protected(start, unit.name)
        hint = ""
        while True:
            for attempt in range(1, budget + 1):
                number = record.attempts + 1
                fixing = f"fixing (attempt {attempt}/{budget})"
                verb = "coding" if number == 1 else fixing
                self.ctx.move("coding", f"{unit.name}, attempt {number}")
                self.ctx.echo(f"orch: {heading} {verb}{suffix}")
                session = record.session_id
                if feedback is None:
                    text = RESUMED_PROMPT if resumed and session else unit.prompt
                elif session:
                    text = self.coder.fix_prompt(feedback)
                else:  # no session to continue: start again with everything
                    text = f"{unit.prompt}\n{self.coder.fix_prompt(feedback)}"
                if hint:
                    text = f"{text}\n# A hint from the user\n{hint}\n"
                    hint = ""
                record.attempts = number
                result = self.coder.run(
                    text,
                    label=f"{unit.label}-coder-{number}",
                    timeout_s=self.ctx.time_left(limits.agent_timeout_minutes),
                    resume=session,
                )
                record.session_id = result.session_id or record.session_id
                if resumed and result.output is None:
                    record.session_id = None  # the old session may be gone: start a new one
                resumed = False
                self.ctx.store.save(self.ctx.state)
                feedback = self._guard_protected(start, unit.name)
                if feedback is not None:
                    continue
                if result.output is None:
                    self.ctx.echo(
                        f"orch: the coder call failed: {redact(str(result.error), self.masked)}"
                    )
                    feedback = redact(f"The call failed: {result.error}", self.masked)
                    continue
                deletion = delete_files(
                    self.worktree.path,
                    result.output.delete_files,
                    self.ctx.config,
                    self.ctx.state.allowed_paths,
                )
                if deletion.refused:
                    self.ctx.echo(f"orch: refused to delete {'; '.join(deletion.refused)}")
                    feedback = "These deletions were refused:\n" + "\n".join(deletion.refused)
                    continue
                feedback = self._verify(unit, number)
                # The tests run the new code, so look again at what changed.
                undone = self._guard_protected(start, unit.name)
                if undone is not None:
                    feedback = undone
                    continue
                if feedback is None:
                    self._commit(start, unit, result.output.commit_message)
                    return True
            answer = self.ctx.ask(
                choices.retries(
                    unit.name,
                    unit.label,
                    record.attempts,
                    feedback or self.ctx.state.checks.get(unit.tiers[0], ""),
                    self.git.changed_files(start),
                ),
                keep=lambda a: a.key == "skip",
            )
            if answer.key == "stop":
                raise UserStopped(f"you stopped the run at {unit.name}")
            if answer.key == "skip":
                self._discard(unit)
                self.ctx.state.checks = checks
                self.ctx.store.save(self.ctx.state)
                return False
            budget = unit.attempts
            hint = redact(answer.text, self.masked) if answer.key == TEXT_KEY else ""

    def _discard(self, unit: _Unit) -> None:
        """Drop a skipped unit's uncommitted changes; a copy stays with the run's logs."""
        self.git.run("add", "--all")
        dropped = self.git.run("diff", "--cached", "--no-color", "--no-ext-diff", "HEAD")
        path = self.ctx.store.logs_dir(self.ctx.state.run_id) / f"discarded-{unit.label}.diff"
        atomic_write_text(path, redact(dropped, self.masked))
        self.git.discard(self.ctx.config.base_branch)
        self.ctx.echo(f"orch: skipped {unit.name}; its changes are saved in {path}")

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
        self.ctx.check_cancelled()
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

    def _guard_protected(self, since: str, name: str) -> str | None:
        """Ask about changes to protected paths. Feedback for the coder if they were undone."""
        state = self.ctx.state
        hits = protected_changes(self.git, since, self.ctx.config, state.allowed_paths)
        if not hits:
            return None
        allowable = may_be_allowed(hits, self.ctx.config, state.plan_file)
        answer = self.ctx.ask(
            choices.protected_change(name, hits, allowable=allowable),
            keep=lambda a: a.key == "allow",
        )
        if answer.key == "stop":
            raise UserStopped(f"you stopped the run: {name} changed protected paths")
        if answer.key == "allow" and allowable:
            state.allowed_paths += list(hits)
            self.ctx.store.save(state)
            return None
        self.git.discard(self.ctx.config.base_branch, list(hits))
        note = f"You changed protected paths ({', '.join(hits)}). They have been put back. "
        note += "Do the work without changing them."
        if answer.key == TEXT_KEY:
            note += f"\nThe user says: {answer.text}"
        return redact(note, self.masked)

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

"""The stages of a run that may need you: the plan gate and the review loop."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from orch import choices
from orch.accounts import Account
from orch.brief import Brief, render_documents
from orch.config import RoleConfig
from orch.context import RunContext, UserStopped
from orch.plan import Plan, protected_hits_in_plan, render_markdown
from orch.questions import Answer, render_decisions
from orch.repo_context import build_repo_context
from orch.roles.planner import Planner, PlannerError
from orch.roles.reviewer import Review, Reviewer
from orch.state import RunState, atomic_write_json, atomic_write_text
from orch.work import Work
from orch.workspace import is_allowed, may_be_allowed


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


def make_plan(run: RunContext, brief: Brief, account: Account, workdir: Path) -> PlanOutcome:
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
    plan = planner.plan(
        brief.text + render_decisions(run.state.decisions),
        build_repo_context(workdir, run.config.instructions_file),
        render_documents(workdir, brief.documents),
    )
    protected = protected_hits_in_plan(plan, run.config.effective_protected_paths)
    run_dir = run.store.run_dir(run.state.run_id)
    atomic_write_json(run_dir / "plan.json", plan.model_dump(mode="json"))
    atomic_write_text(run_dir / "plan.md", render_markdown(plan, protected))
    note = f"{len(plan.steps)} steps, {len(plan.open_questions)} open questions"
    if protected:
        note += f", protected paths in steps {sorted(protected)}"
    run.move("planned", note)
    return PlanOutcome(run.state, plan=plan, protected=protected)


def _load_plan(run: RunContext) -> Plan | None:
    path = run.store.path(run.state.run_id, "plan.json")
    if not path.is_file():
        return None
    return Plan.model_validate_json(path.read_text(encoding="utf-8"))


def plan_gate(
    run: RunContext,
    brief: Brief,
    account: Account,
    workdir: Path,
    on_plan: Callable[[Plan], None],
) -> Plan:
    """A plan with nothing left to ask: plan, ask, and plan again with your answers."""
    state = run.state
    while True:
        plan = _load_plan(run)
        if plan is None:
            plan = make_plan(run, brief, account, workdir).plan
        if plan is None:  # plan() raises instead; this is for the type checker
            raise PlannerError("the planner returned no plan")
        on_plan(plan)
        if state.plan_approved:
            return plan
        if not _ask_open_questions(run, plan) and not _ask_protected(run, plan):
            state.plan_approved = True
            run.store.save(state)
            return plan
        run.store.path(state.run_id, "plan.json").unlink(missing_ok=True)
        state.plan_round += 1
        run.store.save(state)


def _ask_open_questions(run: RunContext, plan: Plan) -> bool:
    """True if you answered something new, so the plan must be made again."""
    state = run.state
    reason = (
        f"the plan has {len(plan.open_questions)} open question(s): "
        f"answer with `orch resume {state.run_id}`"
    )
    for asked in plan.open_questions:
        if any(d.kind == "question" and d.question == asked.question for d in state.decisions):
            continue
        run.ask(
            choices.open_question(asked, kind="question", stop_reason=reason),
            keep=lambda _: True,
            round_no=state.plan_round,
        )
    return any(d.kind == "question" and d.round == state.plan_round for d in state.decisions)


def _ask_protected(run: RunContext, plan: Plan) -> bool:
    """True if the plan must be made again without the protected paths."""
    state = run.state
    hits = protected_hits_in_plan(plan, run.config.effective_protected_paths)
    files = sorted(
        {f for step in hits.values() for f, _ in step if not is_allowed(f, state.allowed_paths)}
    )
    if not files:
        return False
    allowable = may_be_allowed(files, run.config, state.plan_file)

    def keep(answer: Answer) -> bool:
        return answer.key != "stop"

    answer = run.ask(
        choices.protected_in_plan(files, allowable=allowable, topic=f"plan{state.plan_round}"),
        keep=keep,
        round_no=state.plan_round,
    )
    if answer.key == "stop":
        raise UserStopped("you stopped the run: the plan would change protected paths")
    if answer.key == "allow" and allowable:
        state.allowed_paths += files
        run.store.save(state)
        return False
    return True


def _history(run: RunContext) -> list[dict[str, object]]:
    path = run.store.path(run.state.run_id, "review.json")
    return list(json.loads(path.read_text(encoding="utf-8"))) if path.is_file() else []


def last_review(run: RunContext) -> Review | None:
    history = _history(run)
    if not history:
        return None
    return Review.model_validate({k: v for k, v in history[-1].items() if k != "round"})


def review_loop(
    run: RunContext, work: Work, account: Account, on_review: Callable[[Review], None]
) -> None:
    """Review, fix and re-review until approved, or until you settle it."""
    state = run.state
    role = run.config.roles.reviewer
    reviewer = Reviewer(
        backend=run.backend_factory(role.backend, run.agent_env(account)),
        role=role,
        caller=run.caller(account),
        config=run.config,
        workdir=work.worktree.path,
        log_dir=run.store.logs_dir(state.run_id),
        secrets=work.masked,
    )
    if any(f.status == "skipped" and f.name.startswith("review") for f in state.fixes):
        return  # you skipped a fix: the issues stay open
    # Stopped while asking about a review: ask about that one, don't review again.
    asked_about = state.pending is not None and state.pending.kind.startswith("review")
    while True:
        review = last_review(run) if asked_about else None
        asked_about = False
        if review is None:
            review = _review_once(run, work, reviewer)
        on_review(review)
        round_no = state.review_rounds
        if review.needs_human_decision and _ask_reviewer_questions(run, review, round_no):
            if review.verdict == "approve" or not review.issues:
                continue  # review again, knowing your decisions
        elif review.verdict == "approve":
            return
        elif not review.issues:
            return  # nothing to fix, and only questions you have already answered
        fixes = sum(f.name.startswith("review") for f in state.fixes)
        allowed = run.config.limits.max_review_rounds + state.extra_review_rounds
        if fixes >= allowed:
            answer = run.ask(
                choices.review_limit([i.title for i in review.issues], allowed, round_no),
                keep=lambda a: a.key == "accept",
                round_no=round_no,
            )
            if answer.key == "stop":
                raise UserStopped("you stopped the run at the review")
            if answer.key == "accept":
                return
            state.extra_review_rounds += 1
            run.store.save(state)
        if not work.fix_review(_render_issues(review), round_no):
            return  # you skipped the fix: the issues stay open


def _ask_reviewer_questions(run: RunContext, review: Review, round_no: int) -> bool:
    """True if this review's questions brought a new answer."""
    for asked in review.needs_human_decision:
        if any(
            d.kind == "review_question" and d.question == asked.question
            for d in run.state.decisions
        ):
            continue
        run.ask(
            choices.open_question(
                asked,
                kind="review_question",
                topic=f"round{round_no}",
                stop_reason=f"the reviewer needs your decision: {asked.question}",
            ),
            keep=lambda _: True,
            round_no=round_no,
        )
    return any(d.kind == "review_question" and d.round == round_no for d in run.state.decisions)


def _review_once(run: RunContext, work: Work, reviewer: Reviewer) -> Review:
    state = run.state
    role = run.config.roles.reviewer
    round_no = state.review_rounds + 1
    run.move("reviewing", f"round {round_no}, {role.backend}/{role.model}")
    run.echo(f"orch: reviewing with {role.backend} / {role.model} (round {round_no}) ...")
    prompt = reviewer.build_prompt(work.task, work.plan, work.diff(), state.checks, work.rules)
    review = reviewer.review(
        prompt,
        round_no=round_no,
        timeout_s=run.time_left(run.config.limits.agent_timeout_minutes),
    )
    history = [*_history(run), {"round": round_no, **review.model_dump(mode="json")}]
    atomic_write_json(run.store.path(state.run_id, "review.json"), history)
    state.review_rounds = round_no
    state.verdict = review.verdict
    run.store.save(state)
    run.echo(f"orch: review: {review.verdict}, {len(review.issues)} issue(s)")
    return review


def _render_issues(review: Review) -> str:
    lines = [review.summary, ""]
    for n, issue in enumerate(review.issues, 1):
        where = f" ({issue.where()})" if issue.file else ""
        lines.append(f"{n}. [{issue.severity}] {issue.title}{where}\n   {issue.detail}")
    return "\n".join(lines)

"""The last commit of a plan run: the phase marked done and a handoff note in the plan file.

orch edits the file (spec §7.2); the coder only drafts the note's sentences. The work is
already tested and approved here, so nothing that goes wrong with the note loses it.
"""

from __future__ import annotations

import re
from datetime import date

from orch.brief import Brief
from orch.budget import BudgetExceededError
from orch.context import RunContext, StopRun
from orch.logging_utils import redact
from orch.planfile import record_phase_done
from orch.roles.base import UsageLimitError
from orch.roles.coder import MAX_HANDOFF_ITEMS, HandoffNote
from orch.work import Work
from orch.workspace import files_containing

MAX_ITEM_CHARS = 300


def _item(text: str) -> str:
    """One line, with nothing that could open a code block and hide the sections after it."""
    return " ".join(re.sub(r"`{3,}|~{3,}", "", text).split())[:MAX_ITEM_CHARS]


def _list(heading: str, items: list[str]) -> list[str]:
    shown = [f"- {text}" for text in map(_item, items) if text]
    return [f"{heading}:", "", *(shown or ["- nothing"]), ""]


def render_handoff(
    phase_id: str,
    day: date,
    note: HandoffNote | str,
    manual: list[str],
    status: str = "done",
) -> str:
    lines = [f"**{phase_id} is {status}** ({day:%Y-%m-%d}).", ""]
    if isinstance(note, str):
        lines += [
            f"orch could not draft the handoff note ({_item(note)}): see the commits on this "
            "branch.",
            "",
        ]
        note = HandoffNote(done=[], not_verified=[], next=[])
    else:
        lines += _list("Done", note.done[:MAX_HANDOFF_ITEMS])
    lines += _list("Not verified", [*note.not_verified[:MAX_HANDOFF_ITEMS], *manual])
    if note.next:
        lines += _list("Next", note.next[:MAX_HANDOFF_ITEMS])
    return "\n".join(lines).rstrip()


def _draft(run: RunContext, work: Work) -> HandoffNote | str:
    try:
        return work.coder.handoff(
            work.task,
            work.diff(),
            run.state.checks,
            timeout_s=run.time_left(run.config.limits.agent_timeout_minutes),
        )
    except (UsageLimitError, BudgetExceededError) as exc:
        return str(exc)


def _left_open(run: RunContext) -> list[str]:
    """What the handoff must admit to: skipped work and accepted review issues."""
    state = run.state
    found = [f"Skipped: step {s.id}, {s.title}" for s in state.steps if s.status == "skipped"]
    found += [f"Skipped: the {f.name} fix" for f in state.fixes if f.status == "skipped"]
    if state.verdict == "request_changes":
        found.append("The last review's issues are left open; see the PR")
    return found


def write_back(run: RunContext, work: Work, brief: Brief) -> None:
    """Commit ``docs(plan): …`` on the run branch. Never touches the base branch."""
    if brief.plan_path is None or brief.phase_id is None:
        return
    run.move("writing_back", brief.plan_path)
    run.echo(f"orch: updating {brief.plan_path} ...")
    note = _draft(run, work)
    if isinstance(note, str):
        run.echo(f"orch: no handoff note from the coder: {redact(note, work.masked)}")

    manual = [f"Manual check not done: {m}" for m in run.config.tests.manual]
    if brief.phase_manual_checks:
        manual.append(f"Manual check not done: {brief.phase_manual_checks}")
    # A skipped step or a skipped test fix means the phase isn't finished.
    skipped_step = any(step.status == "skipped" for step in run.state.steps)
    status = "in progress" if skipped_step or "full" in work.skipped_fixes() else "done"
    manual = [*_left_open(run), *manual]
    body = render_handoff(brief.phase_id, run.clock().date(), note, manual, status)

    path = work.worktree.path / brief.plan_path
    # From the committed version every time, so an interrupted run can't add rows twice.
    source = work.git.run("show", f"{work.worktree.base_sha}:{brief.plan_path}")
    decisions = [
        (f"{d.at:%Y-%m-%d}", redact(f"{d.question} -> {d.answer}", work.masked), d.why)
        for d in run.state.decisions
        if d.keep
    ]
    updated = record_phase_done(
        source,
        brief.phase_id,
        redact(body, work.masked).split("\n"),
        decisions,
        status,
    )
    path.write_bytes(updated.encode("utf-8"))
    if files_containing(work.worktree.path, [brief.plan_path], work.masked):
        raise StopRun(f"{brief.plan_path} would commit secrets; the plan was not committed")
    committed = work.git.commit_paths(
        [brief.plan_path],
        f"docs(plan): mark {brief.phase_id} {status} and record the handoff",
        run.config.base_branch,
    )
    run.state.writeback_commit = committed or run.state.writeback_commit
    run.store.save(run.state)
    if run.state.writeback_commit:
        run.echo(f"orch: committed {run.state.writeback_commit[:8]} {brief.plan_path}")

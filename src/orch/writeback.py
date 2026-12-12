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


def render_handoff(phase_id: str, day: date, note: HandoffNote | str, manual: list[str]) -> str:
    lines = [f"**{phase_id} is done** ({day:%Y-%m-%d}).", ""]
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
    body = render_handoff(brief.phase_id, run.clock().date(), note, manual)

    path = work.worktree.path / brief.plan_path
    updated = record_phase_done(
        path.read_bytes().decode("utf-8"),
        brief.phase_id,
        redact(body, work.masked).split("\n"),
    )
    path.write_bytes(updated.encode("utf-8"))
    if files_containing(work.worktree.path, [brief.plan_path], work.masked):
        raise StopRun(f"{brief.plan_path} would commit secrets; the plan was not committed")
    run.state.writeback_commit = work.git.commit_paths(
        [brief.plan_path],
        f"docs(plan): mark {brief.phase_id} done and record the handoff",
        run.config.base_branch,
    )
    run.store.save(run.state)
    if run.state.writeback_commit:
        run.echo(f"orch: committed {run.state.writeback_commit[:8]} {brief.plan_path}")

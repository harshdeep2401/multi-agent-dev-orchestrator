"""The PR's title and body, readable on a phone (spec §10). Pure: everything is passed in."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from orch.brief import Brief
from orch.plan import Plan
from orch.roles.coder import commit_subject
from orch.state import RunState

# GitHub refuses a body over 65536 characters.
MAX_BODY_CHARS = 60_000
# Lines a model might put in its text that must not reach the PR.
_ATTRIBUTION = re.compile(
    r"co-authored-by|generated (with|by) .*(claude|codex|chatgpt|\bai\b)", re.IGNORECASE
)


def pr_title(brief: Brief, subjects: Sequence[str]) -> str:
    """The only commit's subject, else a Conventional Commit line from the task or phase."""
    if len(subjects) == 1:
        return subjects[0]
    title = brief.title.splitlines()[0]
    if brief.phase_id:
        title = title.removeprefix(brief.phase_id).strip() or title
    return commit_subject("", title, "feat")


def _section(heading: str, lines: Sequence[str]) -> list[str]:
    return [f"## {heading}", "", *(lines or ["- nothing"]), ""]


def _checks(state: RunState) -> list[str]:
    lines = []
    for tier, summary in state.checks.items():
        lines.append(f"- {tier} tier:")
        lines += [f"  - {line}" for line in summary.splitlines()]
    if state.verdict is None:
        return [*lines, "- review: none"]
    verdict = "approved" if state.verdict == "approve" else "changes requested"
    return [*lines, f"- review: {verdict}, {state.review_rounds} round(s)"]


def _not_verified(state: RunState, manual: Sequence[str]) -> list[str]:
    lines = [f"- {item}: not done" for item in manual]
    lines += [f"- step {s.id} ({s.title}): skipped" for s in state.steps if s.status == "skipped"]
    for fix in state.fixes:
        if fix.status == "skipped":
            what = "the full test tier still fails" if fix.name == "full" else "review fix skipped"
            lines.append(f"- {what}")
    if state.verdict == "request_changes":
        lines.append("- the review's last issues are left open (see Details)")
    return lines


def _issues(history: Sequence[Mapping[str, Any]], state: RunState) -> list[str]:
    fixed = {f.name for f in state.fixes if f.status == "done"}
    lines = []
    for entry in history:
        round_no = entry.get("round")
        how = "fixed" if f"review{round_no}" in fixed else "left open"
        for issue in entry.get("issues", []):
            where = f" ({issue['file']})" if issue.get("file") else ""
            lines.append(f"- round {round_no}, {issue['severity']}: {issue['title']}{where}: {how}")
    return lines


def pr_body(
    brief: Brief,
    plan: Plan,
    state: RunState,
    history: Sequence[Mapping[str, Any]],
    manual: Sequence[str],
) -> str:
    steps = {s.id: s.status for s in state.steps}
    lines = _section("Summary", [plan.summary])
    lines += _section("Checks", _checks(state))
    lines += _section("Not verified", _not_verified(state, manual))
    lines += _section(
        "Decisions",
        [f"- {d.question} -> {d.answer}" for d in state.decisions if d.keep],
    )
    details = [f"{s.id}. {s.title} ({steps.get(s.id, 'pending')})" for s in plan.steps]
    if brief.plan_path:
        details = [f"Plan: `{brief.plan_path}`, phase {brief.phase_id}", "", *details]
    issues = _issues(history, state)
    if issues:
        details += ["", "Review issues:", "", *issues]
    lines += _section("Details", details)
    kept = [line for line in "\n".join(lines).split("\n") if not _ATTRIBUTION.search(line)]
    return "\n".join(kept).rstrip()[:MAX_BODY_CHARS] + "\n"

"""Plan drafter (``orch plan new``): documents -> a plan file for you to review.

The planner role answers in a JSON schema and orch writes the Markdown, so a draft always
has the format ``orch run --plan`` reads.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from orch.backends.base import AgentBackend, AgentRequest
from orch.config import OrchestratorConfig, RoleConfig
from orch.planfile import cell
from orch.repo_context import RepoContext
from orch.roles.base import AgentCaller
from orch.roles.planner import MAX_ATTEMPTS, PlannerError

MAX_PHASES = 20

PROMPT = """\
You are the PLANNER in an automated development pipeline. Draft a phased plan that the user
will review, edit and commit. Do not write code.

# What the plan is for
<task>
{task}
</task>

# How to plan
- One phase is one run and one pull request: something worth reviewing on its own. Don't list
  the coding steps inside a phase; those are planned when the phase runs.
- Order the phases so each can be built on the ones before. `depends_on`, `needed_by` use the
  phase's position in your list, starting at 1.
- `done_when`: checkable statements (a command, a number, a behaviour).
- `manual_checks`: what only a person can check. [] if nothing.
- Include later or optional work the user asked about as its own phases.
- `open_questions`: only decisions that are the user's (product behaviour, paid services,
  data, security), each with your recommendation and the phases that wait for it.

# Project rules
{rules}
{documents}
# Repository
{repo}

Answer with the JSON object described by the output schema, and nothing else.
"""


def _obj(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


_TEXT: dict[str, Any] = {"type": "string"}
_TEXTS: dict[str, Any] = {"type": "array", "items": _TEXT}
_NUMBERS: dict[str, Any] = {"type": "array", "items": {"type": "integer"}}

DRAFT_JSON_SCHEMA: dict[str, Any] = _obj(
    {
        "goal": _TEXT,
        "phases": {
            "type": "array",
            "items": _obj(
                {
                    "title": _TEXT,
                    "goal": _TEXT,
                    "scope": _TEXTS,
                    "out_of_scope": _TEXT,
                    "depends_on": _NUMBERS,
                    "done_when": _TEXTS,
                    "manual_checks": _TEXTS,
                }
            ),
        },
        "open_questions": {
            "type": "array",
            "items": _obj({"question": _TEXT, "recommendation": _TEXT, "needed_by": _NUMBERS}),
        },
    }
)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DraftPhase(_Model):
    title: str = Field(min_length=1)
    goal: str = Field(min_length=1)
    scope: list[str] = Field(min_length=1)
    out_of_scope: str
    depends_on: list[int]
    done_when: list[str] = Field(min_length=1)
    manual_checks: list[str]


class DraftQuestion(_Model):
    question: str = Field(min_length=1)
    recommendation: str = Field(min_length=1)
    needed_by: list[int] = Field(min_length=1)


class Draft(_Model):
    goal: str = Field(min_length=1)
    phases: list[DraftPhase] = Field(min_length=1, max_length=MAX_PHASES)
    open_questions: list[DraftQuestion]

    @model_validator(mode="after")
    def _check_numbers(self) -> Draft:
        for number, phase in enumerate(self.phases, 1):
            if any(d < 1 or d >= number for d in phase.depends_on):
                raise ValueError(f"phase {number} may only depend on earlier phases")
        for question in self.open_questions:
            if any(n < 1 or n > len(self.phases) for n in question.needed_by):
                raise ValueError(f"needed_by of {question.question!r} names a missing phase")
        return self


def _line(text: str) -> str:
    """One line that can't open a code block."""
    return " ".join(text.replace("```", "").replace("~~~", "").split())


def _ids(numbers: list[int]) -> str:
    return ", ".join(f"P{n}" for n in dict.fromkeys(numbers))


def render_plan(topic: str, draft: Draft, documents: tuple[str, ...]) -> str:
    lines = [f"# Plan: {_line(topic)}", "", f"**Goal:** {_line(draft.goal)}"]
    if documents:
        lines.append(f"**Docs:** {', '.join(documents)}")
    lines += ["", "## Progress", "", "| ID | Phase | Status | PR | Notes |"]
    lines.append("|----|-------|--------|----|-------|")
    for n, phase in enumerate(draft.phases, 1):
        lines.append(f"| P{n} | {cell(_line(phase.title))} | not started | | |")
    lines += ["", "## Open questions", "", "| # | Question | Recommendation | Needed by |"]
    lines.append("|---|----------|----------------|-----------|")
    for n, q in enumerate(draft.open_questions, 1):
        lines.append(
            f"| {n} | {cell(_line(q.question))} | {cell(_line(q.recommendation))} "
            f"| {_ids(q.needed_by)} |"
        )
    lines += ["", "## Decisions", "", "| Date | Decision | Why |", "|------|----------|-----|"]
    lines += ["", "## Handoff", "", "Nothing has been built from this plan yet."]
    lines += ["", "## Phases"]
    for n, phase in enumerate(draft.phases, 1):
        lines += ["", f"### P{n} — {_line(phase.title)}", "", f"**Goal:** {_line(phase.goal)}"]
        lines += ["**Scope:**", *(f"- {_line(s)}" for s in phase.scope), ""]
        lines.append(f"**Out of scope:** {_line(phase.out_of_scope) or 'nothing'}")
        lines.append(f"**Depends on:** {_ids(phase.depends_on) or 'nothing'}")
        lines += ["**Done when:**", *(f"- {_line(d)}" for d in phase.done_when)]
        if phase.manual_checks:
            checks = "; ".join(map(_line, phase.manual_checks))
            lines += ["", f"**Manual checks:** {checks}"]
    return "\n".join(lines) + "\n"


@dataclass
class Drafter:
    backend: AgentBackend
    role: RoleConfig
    caller: AgentCaller
    config: OrchestratorConfig
    workdir: Path
    log_dir: Path
    timeout_s: float

    def draft(self, task: str, context: RepoContext, documents: str) -> Draft:
        base_prompt = PROMPT.format(
            task=task,
            rules=context.render_instructions(),
            documents=f"\n{documents}\n" if documents else "",
            repo=context.render(),
        )
        prompt = base_prompt
        problem = "no attempt made"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            result = self.caller.call(
                "planner",
                self.backend,
                AgentRequest(
                    prompt=prompt,
                    model=self.role.model,
                    effort=self.role.effort,
                    workdir=self.workdir,
                    mode="read_only",
                    log_dir=self.log_dir,
                    label=f"drafter-{attempt}",
                    timeout_s=self.timeout_s,
                    output_schema=DRAFT_JSON_SCHEMA,
                ),
            )
            if not result.ok:
                problem = f"The call failed: {result.error}"
            else:
                try:
                    return Draft.model_validate(result.structured)
                except ValidationError as exc:
                    problem = f"The plan did not pass validation: {exc.errors()[0]['msg']}"
            prompt = f"{base_prompt}\n# Your previous answer was rejected\n{problem}\n"
        raise PlannerError(f"no valid plan after {MAX_ATTEMPTS} attempts. {problem}")

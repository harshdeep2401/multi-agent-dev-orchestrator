"""The plan: what the planner must return, how it's validated, and what needs a human.

The JSON Schema sent to the CLIs only uses keywords both providers' structured-output modes
accept (type, properties, required, additionalProperties, items, description). Everything
else (non-empty strings, step numbering, dependency order) is checked here, in Pydantic.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from orch.paths import glob_match

MAX_STEPS = 15


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PlanStep(_Model):
    id: int = Field(ge=1)
    title: str = Field(min_length=1)
    goal: str = Field(min_length=1)
    files: list[str]
    acceptance_criteria: list[str] = Field(min_length=1)
    depends_on: list[int]


class OpenQuestion(_Model):
    question: str = Field(min_length=1)
    options: list[str] = Field(min_length=2)
    recommendation: str = Field(min_length=1)
    why: str


class Plan(_Model):
    summary: str = Field(min_length=1)
    steps: list[PlanStep] = Field(min_length=1, max_length=MAX_STEPS)
    open_questions: list[OpenQuestion]
    risks: list[str]

    @model_validator(mode="after")
    def _check_steps(self) -> Plan:
        ids = [s.id for s in self.steps]
        if ids != list(range(1, len(ids) + 1)):
            raise ValueError(f"step ids must be 1..{len(ids)} in order, got {ids}")
        for step in self.steps:
            bad = [d for d in step.depends_on if d >= step.id or d < 1]
            if bad:
                raise ValueError(
                    f"step {step.id} depends_on {bad}: a step may only depend on earlier steps"
                )
        return self


def _obj(properties: dict[str, Any], description: str = "") -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }
    if description:
        schema["description"] = description
    return schema


def _str(description: str) -> dict[str, Any]:
    return {"type": "string", "description": description}


def _list(items: dict[str, Any], description: str) -> dict[str, Any]:
    return {"type": "array", "items": items, "description": description}


PLAN_JSON_SCHEMA: dict[str, Any] = _obj(
    {
        "summary": _str("Two or three sentences: what will change and why."),
        "steps": _list(
            _obj(
                {
                    "id": {"type": "integer", "description": "1, 2, 3 ... in order."},
                    "title": _str("Short imperative title, e.g. 'Add CSV serializer'."),
                    "goal": _str("What this step achieves, concretely."),
                    "files": _list(
                        _str("Repo-relative path."), "Files this step will most likely touch."
                    ),
                    "acceptance_criteria": _list(
                        _str("A checkable statement."), "How we know the step is done."
                    ),
                    "depends_on": _list(
                        {"type": "integer"}, "Ids of earlier steps this one needs. [] if none."
                    ),
                }
            ),
            "Ordered steps. Each leaves the project building and its tests passing.",
        ),
        "open_questions": _list(
            _obj(
                {
                    "question": _str("A decision only the user can make."),
                    "options": _list(_str("A concrete choice."), "At least two options."),
                    "recommendation": _str("The option you recommend."),
                    "why": _str("One sentence on why."),
                }
            ),
            "Real human decisions only. [] if there are none.",
        ),
        "risks": _list(_str("A risk or unknown."), "Risks worth knowing. [] if none."),
    }
)


def protected_hits_in_plan(plan: Plan, patterns: list[str]) -> dict[int, list[tuple[str, str]]]:
    """Step id -> [(file, pattern)] for files the plan says it will touch that are protected.

    A planned path may name a directory ("src/auth"), so it is also tested as a directory.
    """
    hits: dict[int, list[tuple[str, str]]] = {}
    for step in plan.steps:
        for path in step.files:
            clean = path.strip().rstrip("/")
            for pattern in patterns:
                if glob_match(pattern, clean) or glob_match(pattern, f"{clean}/_"):
                    hits.setdefault(step.id, []).append((path, pattern))
                    break
    return hits


def render_markdown(plan: Plan, protected: dict[int, list[tuple[str, str]]] | None = None) -> str:
    protected = protected or {}
    lines = [f"## Plan\n\n{plan.summary}\n"]
    for step in plan.steps:
        deps = f" (after step {', '.join(map(str, step.depends_on))})" if step.depends_on else ""
        lines.append(f"### {step.id}. {step.title}{deps}\n\n{step.goal}\n")
        if step.files:
            lines.append("Files: " + ", ".join(f"`{f}`" for f in step.files))
        if step.id in protected:
            shown = ", ".join(f"`{f}` (matches `{p}`)" for f, p in protected[step.id])
            lines.append(f"**Protected:** {shown}")
        lines.append("Done when:")
        lines += [f"- {c}" for c in step.acceptance_criteria]
        lines.append("")
    if plan.open_questions:
        lines.append("## Open questions\n")
        for n, q in enumerate(plan.open_questions, 1):
            lines.append(f"{n}. {q.question}")
            lines += [f"   - {opt}" for opt in q.options]
            lines.append(f"   - Recommended: {q.recommendation} ({q.why})")
        lines.append("")
    if plan.risks:
        lines.append("## Risks\n")
        lines += [f"- {r}" for r in plan.risks]
        lines.append("")
    return "\n".join(lines)

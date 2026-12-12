from __future__ import annotations

import copy
from typing import Any

import pytest
from pydantic import ValidationError

from orch.plan import (
    MAX_STEPS,
    PLAN_JSON_SCHEMA,
    Plan,
    PlanStep,
    protected_hits_in_plan,
    render_markdown,
)

from .fakes import VALID_PLAN


def _plan(**changes: Any) -> dict[str, Any]:
    data = copy.deepcopy(VALID_PLAN)
    data.update(changes)
    return data


def test_valid_plan() -> None:
    plan = Plan.model_validate(VALID_PLAN)
    assert [s.id for s in plan.steps] == [1, 2]
    assert plan.steps[1].depends_on == [1]


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda p: p["steps"][1].update(id=3), "step ids must be 1..2"),
        (lambda p: p["steps"][0].update(depends_on=[1]), "only depend on earlier steps"),
        (lambda p: p["steps"][0].update(depends_on=[2]), "only depend on earlier steps"),
        (lambda p: p["steps"][0].update(acceptance_criteria=[]), "acceptance_criteria"),
        (lambda p: p["steps"][0].update(title=""), "title"),
        (lambda p: p.update(steps=[]), "steps"),
        (lambda p: p.update(summary=""), "summary"),
        (lambda p: p["steps"][0].update(extra="x"), "extra"),
        (
            lambda p: p.update(
                open_questions=[
                    {"question": "q", "options": ["only one"], "recommendation": "a", "why": ""}
                ]
            ),
            "options",
        ),
    ],
)
def test_invalid_plans(mutate: Any, message: str) -> None:
    data = copy.deepcopy(VALID_PLAN)
    mutate(data)
    with pytest.raises(ValidationError, match=message):
        Plan.model_validate(data)


def test_too_many_steps() -> None:
    step = VALID_PLAN["steps"][0]
    steps = [{**step, "id": i, "depends_on": []} for i in range(1, MAX_STEPS + 2)]
    with pytest.raises(ValidationError, match="steps"):
        Plan.model_validate(_plan(steps=steps))


def _objects(schema: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(schema, dict):
        if schema.get("type") == "object":
            found.append(schema)
        for value in schema.values():
            found += _objects(value)
    elif isinstance(schema, list):
        for value in schema:
            found += _objects(value)
    return found


def test_schema_is_strict_mode_compatible() -> None:
    """Strict structured output: every object closed, every property required."""
    objects = _objects(PLAN_JSON_SCHEMA)
    assert len(objects) == 3
    for obj in objects:
        assert obj["additionalProperties"] is False
        assert sorted(obj["required"]) == sorted(obj["properties"])


def test_schema_matches_the_model() -> None:
    assert set(PLAN_JSON_SCHEMA["properties"]) == set(Plan.model_fields)
    step_schema = PLAN_JSON_SCHEMA["properties"]["steps"]["items"]
    assert set(step_schema["properties"]) == set(PlanStep.model_fields)


def test_protected_hits_in_plan() -> None:
    data = copy.deepcopy(VALID_PLAN)
    data["steps"][1]["files"] = ["src/api/auth", "prisma/schema.prisma", "README.md"]
    plan = Plan.model_validate(data)
    hits = protected_hits_in_plan(plan, ["**/auth/**", "prisma/schema.prisma"])
    assert hits == {
        2: [("src/api/auth", "**/auth/**"), ("prisma/schema.prisma", "prisma/schema.prisma")]
    }


def test_no_protected_hits() -> None:
    plan = Plan.model_validate(VALID_PLAN)
    assert protected_hits_in_plan(plan, ["orchestrator.yaml", "AGENTS.md"]) == {}


def test_render_markdown() -> None:
    data = _plan(
        open_questions=[
            {
                "question": "Include archived rows?",
                "options": ["yes", "no"],
                "recommendation": "no",
                "why": "smaller files",
            }
        ],
        risks=["large exports may be slow"],
    )
    plan = Plan.model_validate(data)
    md = render_markdown(plan, {2: [("src/api/routes.py", "src/api/**")]})
    assert "### 1. Add CSV serializer" in md
    assert "### 2. Expose /export.csv (after step 1)" in md
    assert "**Protected:** `src/api/routes.py` (matches `src/api/**`)" in md
    assert "- GET /export.csv returns text/csv" in md
    assert "1. Include archived rows?" in md
    assert "Recommended: no (smaller files)" in md
    assert "- large exports may be slow" in md

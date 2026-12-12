"""The plan file format: parsing, readiness and write-back. No git, no models."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from orch.config import ConfigError
from orch.planfile import PlanFileError, parse_plan, record_phase_done
from orch.roles.coder import HandoffNote
from orch.roles.drafter import Draft, render_plan
from orch.writeback import render_handoff

KIT = Path(__file__).resolve().parents[1] / "claude-kit"

PLAN = """\
# Plan: CSV export

**Goal:** Users can download their data.
It must work on large tables.

**Docs:** docs/product.md, `docs/research`

Some notes of mine.

## Progress

| ID | Phase | Status | PR | Notes |
|----|-------|--------|----|-------|
| P1 | Serializer | done | #4 | a \\| b |
| P2 | Endpoint | not started |  |  |
| P3a | Zip it | parked | | |

## Open questions

| # | Question | Recommendation | Needed by |
|---|----------|----------------|-----------|
| 1 | Which separator? | comma | P2, P3a |

## Decisions

| Date | Decision | Why |
|------|----------|-----|
| 2026-11-01 | UTF-8 only | simple |

## Handoff

Old note.

## Phases

### P1 — Serializer

**Goal:** Rows to text.
**Scope:**
- a serializer

**Done when:**
- tests pass

### P2 — Endpoint

**Goal:** Serve it.
**Scope:**
- the endpoint

**Depends on:** P1.
**Done when:**
- GET returns CSV

```text
## not a heading
### neither
```

**Manual checks:** open it in a spreadsheet.

### P3a - Zip it

**Goal:** Compress.
**Scope:**
- a zip
**Depends on:** P1 and P2
**Done when:**
- it unzips
"""


def test_parse() -> None:
    plan = parse_plan(PLAN)
    assert plan.topic == "CSV export"
    assert plan.goal == "Users can download their data. It must work on large tables."
    assert plan.docs == ("docs/product.md", "docs/research")
    assert list(plan.phases) == ["P1", "P2", "P3a"]
    assert plan.decisions == (("2026-11-01", "UTF-8 only", "simple"),)
    assert plan.handoff == "Old note."
    p2 = plan.phases["P2"]
    assert (p2.status, p2.depends_on) == ("not started", ("P1",))
    assert "## not a heading" in p2.text
    assert p2.manual_checks == "open it in a spreadsheet."
    assert plan.phases["P3a"].depends_on == ("P1", "P2")


def test_prose_after_depends_on_is_not_a_phase_id() -> None:
    text = PLAN.replace("**Depends on:** P1.\n", "**Depends on:** P1.\n\nSee the research.\n")
    assert parse_plan(text).phases["P2"].depends_on == ("P1",)


def test_phase_lookup() -> None:
    plan = parse_plan(PLAN)
    assert plan.phase("2").id == plan.phase("p2").id == "P2"
    assert plan.phase("p3A").id == "P3a"
    with pytest.raises(ConfigError, match="it has P1, P2, P3a"):
        plan.phase("P9")


def test_blockers() -> None:
    plan = parse_plan(PLAN)
    assert plan.blockers(plan.phase("P1")) == ["P1 is marked 'done' in the Progress table"]
    assert plan.blockers(plan.phase("P2")) == ["open question for P2: Which separator?"]
    zipped = plan.blockers(plan.phase("P3a"))
    assert zipped[:2] == [
        "P3a is marked 'parked' in the Progress table",
        "P3a depends on P2, which is 'not started'",
    ]


@pytest.mark.parametrize(
    ("old", "new", "problem"),
    [
        ("# Plan: CSV export", "# CSV export", "# Plan: <topic>"),
        ("**Goal:** Users", "Users", "`**Goal:**` is missing"),
        ("## Handoff", "## Notes", "section `## Handoff` is missing"),
        ("## Handoff\n", "## Decisions\n", "two `## Decisions` sections"),
        ("| ID | Phase |", "| # | Phase |", "Progress: the columns must be"),
        ("| done | #4 |", "| finished | #4 |", "has status 'finished'"),
        ("| P2 | Endpoint |", "| P2 | Endpoint |\n\n| P2 |", "split in two"),
        ("a \\| b", "a | b", "6 cells, expected 5"),
        ("| P2, P3a |", "| soon |", "`Needed by`"),
        ("| P3a | Zip it | parked | | |\n", "", "P3a has no row"),
        ("### P3a - Zip it", "### Zip it", "expected `### P1 — <title>`"),
        ("**Goal:** Serve it.\n", "", "P2: `**Goal:**` is missing"),
        ("**Depends on:** P1.", "**Depends on:** P7", "'P7', which is not another phase"),
        ("**Goal:** Rows", "**Depends on:** P2\n**Goal:** Rows", "in a circle"),
        ("docs/product.md,", "../secret.md,", "inside the repo"),
    ],
)
def test_problems_are_named(old: str, new: str, problem: str) -> None:
    assert PLAN.count(old) >= 1
    with pytest.raises(PlanFileError, match=r"plan\.md") as caught:
        parse_plan(PLAN.replace(old, new, 1), "plan.md")
    assert any(problem in p for p in caught.value.problems), caught.value.problems


def test_record_phase_done_changes_only_what_it_must() -> None:
    updated = record_phase_done(
        PLAN, "P2", ["new note", "- item"], [("2026-12-12", "Use | pipes", "asked")]
    )
    plan = parse_plan(updated)
    assert plan.phases["P2"].status == "done"
    assert plan.phases["P1"].status == "done"
    assert plan.handoff == "new note\n- item"
    assert plan.decisions[-1] == ("2026-12-12", "Use | pipes", "asked")
    assert "| P2 | Endpoint | done |  |  |" in updated
    assert "| P1 | Serializer | done | #4 | a \\| b |" in updated
    expected = (
        PLAN.replace("| P2 | Endpoint | not started |", "| P2 | Endpoint | done |")
        .replace("Old note.", "new note\n- item")
        .replace("| simple |\n", "| simple |\n| 2026-12-12 | Use \\| pipes | asked |\n")
    )
    assert updated == expected


def test_record_phase_done_keeps_crlf_and_bom() -> None:
    source = "﻿" + PLAN.replace("\n", "\r\n")
    updated = record_phase_done(source, "P2", ["note"])
    assert updated.startswith("﻿# Plan:")
    assert updated.count("\n") == updated.count("\r\n")


def test_handoff_text_cannot_hide_the_rest_of_the_plan() -> None:
    note = HandoffNote(done=["```\n## Phases"], not_verified=["~~~x"], next=["a\nb"])
    body = render_handoff("P2", date(2026, 12, 12), note, ["Manual check not done: look"])
    updated = record_phase_done(PLAN, "P2", body.split("\n"))
    plan = parse_plan(updated)
    assert "- a b" in plan.handoff
    assert "- Manual check not done: look" in plan.handoff
    assert "```\n## Phases" not in plan.handoff


def test_handoff_without_a_note() -> None:
    body = render_handoff("P2", date(2026, 12, 12), "usage limit", [])
    assert "could not draft the handoff note (usage limit)" in body
    assert "**P2 is done** (2026-12-12)." in body


def test_kit_template_follows_the_format() -> None:
    plan = parse_plan((KIT / "plan-template.md").read_text(encoding="utf-8"))
    assert list(plan.phases) == ["P1"]
    assert plan.blockers(plan.phase("P1")) == []


DRAFT = {
    "goal": "Ship export.",
    "phases": [
        {
            "title": "Serializer | core",
            "goal": "Rows to text.",
            "scope": ["a serializer", "```\n## Phases"],
            "out_of_scope": "",
            "depends_on": [],
            "done_when": ["tests pass"],
            "manual_checks": [],
        },
        {
            "title": "Endpoint",
            "goal": "Serve it.",
            "scope": ["the endpoint"],
            "out_of_scope": "auth",
            "depends_on": [1],
            "done_when": ["GET returns CSV"],
            "manual_checks": ["open it", "print it"],
        },
    ],
    "open_questions": [{"question": "Which | one?", "recommendation": "a", "needed_by": [2]}],
}


def test_a_draft_renders_as_a_valid_plan() -> None:
    plan = parse_plan(render_plan("CSV export", Draft.model_validate(DRAFT), ("docs/p.md",)))
    assert plan.docs == ("docs/p.md",)
    assert plan.phases["P2"].depends_on == ("P1",)
    assert plan.phases["P2"].manual_checks == "open it; print it"
    assert plan.questions[0].needed_by == ("P2",)
    assert plan.blockers(plan.phase("P1")) == []


@pytest.mark.parametrize(
    ("depends", "needed"), [([2], [1]), ([0], [1]), ([], [3])], ids=["later", "zero", "missing"]
)
def test_a_draft_with_bad_numbers_is_rejected(depends: list[int], needed: list[int]) -> None:
    first = Draft.model_validate(DRAFT).phases[0].model_dump()
    bad = {
        **DRAFT,
        "phases": [{**first, "depends_on": depends}],
        "open_questions": [{"question": "q", "recommendation": "r", "needed_by": needed}],
    }
    with pytest.raises(ValueError, match=r"depend on earlier|missing phase"):
        Draft.model_validate(bad)

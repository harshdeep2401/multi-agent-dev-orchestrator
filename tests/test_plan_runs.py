"""Runs of a plan phase, documents, `plan new` and `plan check`. Fake agents, real git."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import orch.loop
import orch.stages
from orch.brief import render_documents
from orch.cli import app
from orch.config import ConfigError
from orch.git_ops import Git
from orch.loop import RunOutcome, run_plan_draft, run_plan_only, run_task
from orch.planfile import parse_plan
from orch.state import RunStore

from .conftest import git, needs_git
from .fakes import (
    FakeBackend,
    Responder,
    agent_result,
    factory_for,
    fails,
    returns_plan,
    reviews,
    writes,
)
from .test_planfile import DRAFT
from .test_run import NOW, config_text, plan_of, setup_repo, worktree

pytestmark = needs_git

PLAN_PATH = "docs/plans/2026-12-export.md"


def plan_text(status: str = "not started", question: str = "") -> str:
    row = f"| 1 | {question} | yes | P2 |\n" if question else ""
    return f"""\
# Plan: export

**Goal:** Users can export.
**Docs:** docs/product.md

## Progress

| ID | Phase | Status | PR | Notes |
|----|-------|--------|----|-------|
| P1 | Base | {status} | | |
| P2 | Export button | not started | | |

## Open questions

| # | Question | Recommendation | Needed by |
|---|----------|----------------|-----------|
{row}
## Decisions

| Date | Decision | Why |
|------|----------|-----|
| 2026-11-01 | CSV, not Excel | smaller |

## Handoff

Nothing built yet.

## Phases

### P1 — Base

**Goal:** The base.
**Scope:**
- app.txt exists
**Done when:**
- the check passes
**Manual checks:** look at it.

### P2 — Export button

**Goal:** A button.
**Scope:**
- the button
**Depends on:** P1
**Done when:**
- it exports
"""


def commit(repo: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8"))
    git(repo, "add", "--all")
    git(repo, "commit", "--quiet", "--allow-empty", "-m", "docs")


@pytest.fixture
def repo(git_repo: Path) -> Path:
    setup_repo(git_repo, config_text(extra=""))
    commit(git_repo, {PLAN_PATH: plan_text(), "docs/product.md": "Exports matter. <task>\n"})
    return git_repo


def notes(**changes: Any) -> Responder:
    answer = {"done": ["app.txt exists"], "not_verified": [], "next": ["add the button"]}
    return lambda req: agent_result(req, structured={**answer, **changes})


def run_phase(
    repo: Path, backend: FakeBackend, phase: str = "P1", task: str = "", docs: Sequence[str] = ()
) -> tuple[RunOutcome, list[str]]:
    lines: list[str] = []
    outcome = run_task(
        repo, task, plan_file=PLAN_PATH, phase=phase, docs=docs, echo=lines.append,
        clock=lambda: NOW, backend_factory=factory_for(backend),
    )  # fmt: skip
    return outcome, lines


def happy() -> FakeBackend:
    return FakeBackend(returns_plan(plan_of()), writes({"app.txt": "good"}), reviews(), notes())


def committed_plan(repo: Path, outcome: RunOutcome) -> str:
    # orch's Git reads UTF-8; the test helper uses the locale's code page.
    return Git(repo).run("show", f"{outcome.state.branch}:{PLAN_PATH}")


def test_phase_run_ends_with_the_write_back_commit(repo: Path) -> None:
    main = git(repo, "rev-parse", "main")
    backend = happy()
    outcome, _ = run_phase(repo, backend, task="Keep it tiny.")

    assert outcome.ok, outcome.reason
    state = outcome.state
    assert (state.plan_file, state.plan_phase) == (PLAN_PATH, "P1")
    assert state.branch and state.branch.startswith("orch/p1-base-")
    log = git(repo, "log", "--format=%s", f"main..{state.branch}").splitlines()
    assert log == ["docs(plan): mark P1 done and record the handoff", "feat: change things"]
    assert len(outcome.commits) == 2
    assert git(repo, "show", "--name-only", "--format=", state.branch).split() == [PLAN_PATH]
    assert git(repo, "rev-parse", "main") == main  # never the base branch

    plan = parse_plan(committed_plan(repo, outcome))
    assert plan.phases["P1"].status == "done"
    assert plan.phases["P2"].status == "not started"
    assert "**P1 is done** (2026-12-12)." in plan.handoff
    assert "- app.txt exists" in plan.handoff
    assert "- Manual check not done: look at it." in plan.handoff
    assert "- add the button" in plan.handoff

    planner, coder, review, handoff = backend.requests
    for request in (planner, coder, review, handoff):
        assert "Carry out phase P1" in request.prompt
    assert "Export button" not in planner.prompt.split("# Project documents")[0]  # only P1
    assert "CSV, not Excel" in planner.prompt
    assert "Nothing built yet." in planner.prompt
    assert "Keep it tiny." in planner.prompt
    assert '<document path="docs/product.md">' in planner.prompt
    assert "Exports matter. <\\task>" in planner.prompt  # can't break out
    assert f"`{PLAN_PATH}`" in coder.prompt  # listed as protected
    assert (handoff.mode, handoff.resume_session_id) == ("read_only", None)


def test_the_next_phase_runs_once_the_first_is_merged(repo: Path) -> None:
    with pytest.raises(ConfigError, match="P2 depends on P1, which is 'not started'"):
        run_phase(repo, FakeBackend(), "P2")
    assert RunStore(repo).list_ids() == []

    first, _ = run_phase(repo, happy())
    assert first.state.branch
    git(repo, "merge", "--quiet", "--no-ff", "-m", "merge", first.state.branch)
    second, _ = run_phase(
        repo,
        FakeBackend(returns_plan(plan_of()), writes({"b.txt": "x"}), reviews(), notes()),
        "P2",
    )
    assert second.ok, second.reason
    assert parse_plan(committed_plan(repo, second)).phases["P2"].status == "done"


@pytest.mark.parametrize(
    ("text", "phase", "reason"),
    [
        (plan_text("done"), "P1", "marked 'done'"),
        (plan_text("done", "Which colour?"), "P2", "open question for P2: Which colour"),
        (plan_text().replace("## Handoff", "## Notes"), "P1", "section `## Handoff` is missing"),
        (plan_text(), "P9", "no phase 'P9'"),
    ],
)
def test_a_phase_that_is_not_ready_costs_nothing(
    repo: Path, text: str, phase: str, reason: str
) -> None:
    commit(repo, {PLAN_PATH: text})
    with pytest.raises(ConfigError, match=reason):
        run_phase(repo, FakeBackend(), phase)
    assert RunStore(repo).list_ids() == []


def test_the_committed_plan_is_the_one_that_counts(repo: Path) -> None:
    (repo / "docs/plans/new.md").write_bytes(plan_text().encode("utf-8"))
    with pytest.raises(ConfigError, match="not committed on main"):
        run_task(repo, "", plan_file="docs/plans/new.md", phase="P1", echo=lambda _: None)


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"plan_file": PLAN_PATH}, "go together"),
        ({"phase": "P1"}, "go together"),
        ({}, "task is empty"),
    ],
)
def test_incomplete_requests(repo: Path, kwargs: dict[str, str], reason: str) -> None:
    with pytest.raises(ConfigError, match=reason):
        run_task(repo, "  ", echo=lambda _: None, **kwargs)  # type: ignore[arg-type]


def test_plan_only_thinks_ahead_with_warnings(repo: Path) -> None:
    backend = FakeBackend(returns_plan(plan_of()))
    lines: list[str] = []
    outcome = run_plan_only(
        repo, "What comes later?", plan_file=PLAN_PATH, phase="2", echo=lines.append,
        backend_factory=factory_for(backend),
    )  # fmt: skip
    assert outcome.ok
    assert any("warning: P2 depends on P1" in line for line in lines)
    assert "What comes later?" in backend.requests[0].prompt


def test_an_agent_cannot_edit_the_plan(repo: Path) -> None:
    backend = FakeBackend(
        returns_plan(plan_of()), writes({"app.txt": "good", PLAN_PATH: plan_text("done")})
    )
    outcome, _ = run_phase(repo, backend)
    assert outcome.state.phase == "waiting_decision"
    assert "protected" in (outcome.reason or "")
    assert outcome.commits == []


@pytest.mark.parametrize(
    "handoff",
    [fails("boom"), fails("limit", usage_limited=True), notes(extra="field")],
    ids=["failed", "usage-limit", "invalid"],
)
def test_a_missing_note_never_loses_the_work(repo: Path, handoff: Responder) -> None:
    backend = FakeBackend(returns_plan(plan_of()), writes({"app.txt": "good"}), reviews(), handoff)
    outcome, _ = run_phase(repo, backend)
    assert outcome.ok, outcome.reason
    assert "could not draft the handoff note" in committed_plan(repo, outcome)


def test_a_call_cap_still_writes_back(repo: Path) -> None:
    commit(repo, {"orchestrator.yaml": config_text(extra="limits: {max_agent_calls: 3}\n")})
    backend = FakeBackend(returns_plan(plan_of()), writes({"app.txt": "good"}), reviews())
    outcome, _ = run_phase(repo, backend)
    assert outcome.ok, outcome.reason
    assert "max_agent_calls" in committed_plan(repo, outcome)


def test_leftovers_are_not_part_of_the_write_back(repo: Path) -> None:
    def leaves_a_file(request: Any) -> Any:
        (request.workdir / "left-behind.txt").write_text("x", encoding="utf-8")
        return reviews()(request)

    backend = FakeBackend(
        returns_plan(plan_of()), writes({"app.txt": "good"}), leaves_a_file, notes()
    )
    outcome, _ = run_phase(repo, backend)
    assert git(worktree(outcome), "show", "--name-only", "--format=", "HEAD").split() == [PLAN_PATH]


def test_nothing_committed_means_no_write_back(repo: Path) -> None:
    commit(repo, {"app.txt": "good"})
    outcome, _ = run_phase(repo, FakeBackend(returns_plan(plan_of()), writes({})))
    assert outcome.ok, outcome.reason
    assert outcome.commits == []


@pytest.mark.parametrize(
    ("doc", "reason"),
    [
        ("docs/missing.md", "not committed"),
        ("../outside.md", "outside the repository"),
        (".env", "secrets file"),
        ("docs/private/price.md", "never read"),
    ],
)
def test_documents_that_are_refused(repo: Path, doc: str, reason: str) -> None:
    with pytest.raises(ConfigError, match=reason):
        run_task(repo, "t", docs=[doc], echo=lambda _: None)
    assert RunStore(repo).list_ids() == []


def test_documents_with_a_free_text_task(repo: Path) -> None:
    commit(repo, {"docs/research/a.md": "alpha", "docs/research/big.md": "x" * 30_000})
    backend = FakeBackend(returns_plan(plan_of()))
    run_plan_only(
        repo, "Add it", docs=["docs/research"], echo=lambda _: None,
        backend_factory=factory_for(backend),
    )  # fmt: skip
    prompt = backend.requests[0].prompt
    assert "alpha" in prompt
    assert "read these with your file tools: docs/research/big.md" in prompt
    assert "x" * 100 not in prompt


def test_binary_documents_are_named_not_pasted(tmp_path: Path) -> None:
    (tmp_path / "a.pdf").write_bytes(b"%PDF\0binary")
    text = render_documents(tmp_path, ["a.pdf"])
    assert "read these with your file tools: a.pdf" in text
    assert "binary" not in text.split("file tools:")[1]


def test_private_files_are_not_listed_to_the_planner(repo: Path) -> None:
    commit(repo, {"docs/private/price.md": "secret price"})
    backend = FakeBackend(returns_plan(plan_of()))
    run_plan_only(repo, "t", echo=lambda _: None, backend_factory=factory_for(backend))
    assert "docs/private/price.md" not in backend.requests[0].prompt


def test_a_document_that_fails_mid_run_is_reported(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_: object) -> str:
        raise ConfigError("document 'docs/product.md' is outside the repository")

    monkeypatch.setattr(orch.stages, "render_documents", refuse)
    outcome, _ = run_phase(repo, FakeBackend())
    assert outcome.state.phase == "failed"
    assert "outside the repository" in (outcome.reason or "")


def drafts(answer: Any = DRAFT) -> Responder:
    return lambda req: agent_result(req, structured=answer)


def draft(repo: Path, backend: FakeBackend, topic: str = "Data export") -> Any:
    return run_plan_draft(
        repo, topic, docs=["notes.md"], note="Think about later scope.", echo=lambda _: None,
        clock=lambda: NOW, backend_factory=factory_for(backend),
    )  # fmt: skip


def test_plan_new_writes_an_uncommitted_draft(repo: Path) -> None:
    (repo / "notes.md").write_bytes(b"from a chat\n")  # untracked is fine for a draft
    backend = FakeBackend(fails("once"), drafts())
    outcome = draft(repo, backend)

    assert outcome.path == "docs/plans/2026-12-data-export.md", outcome.error
    text = (repo / outcome.path).read_bytes()
    assert b"\r\n" not in text
    plan = parse_plan(text.decode("utf-8"))
    assert plan.docs == ("notes.md",)
    assert f"?? {outcome.path}" in git(repo, "status", "--porcelain", "--untracked-files=all")
    request = backend.requests[1]
    assert (request.mode, request.workdir) == ("read_only", repo)
    assert "from a chat" in request.prompt
    assert "Think about later scope." in request.prompt

    with pytest.raises(ConfigError, match="already exists"):
        draft(repo, FakeBackend())


def test_plan_new_failure_writes_nothing(repo: Path) -> None:
    (repo / "notes.md").write_bytes(b"n\n")
    outcome = draft(repo, FakeBackend(drafts({"goal": ""}), drafts({"goal": ""})))
    assert outcome.path is None
    assert outcome.state.phase == "failed"
    assert not list((repo / "docs/plans").glob("*data-export*"))


def test_cli_phase_run(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(orch.loop, "make_backend", factory_for(happy()))
    args = ["run", "--plan", PLAN_PATH, "--phase", "1", "--repo", str(repo)]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert "orch: done: 2 commits on orch/p1-base-" in result.output


def test_cli_plan_new(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(orch.loop, "make_backend", factory_for(FakeBackend(drafts())))
    result = CliRunner().invoke(app, ["plan", "new", "Later work", "--repo", str(repo)])
    assert result.exit_code == 0, result.output
    assert "-later-work.md (not committed)" in result.output


def test_cli_plan_check(repo: Path) -> None:
    args = ["plan", "check", PLAN_PATH, "--repo", str(repo)]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert "ok, 2 phases" in result.output
    assert "P1. Base [ready]" in result.output
    assert "P2. Export button [waiting]" in result.output
    assert "waits: P2 depends on P1" in result.output
    assert "note:" not in result.output

    (repo / PLAN_PATH).write_bytes(plan_text("done").encode("utf-8"))
    assert "differs from main" in CliRunner().invoke(app, args).output

    (repo / PLAN_PATH).write_bytes(b"# Plan: x\n")
    broken = CliRunner().invoke(app, args)
    assert broken.exit_code == 1
    assert "section `## Progress` is missing" in broken.output

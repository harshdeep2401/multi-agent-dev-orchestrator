"""The push gate and the PR: a real push to a local bare repo, a fake ``gh``."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest
from typer.testing import CliRunner

import orch.publish
from orch.cli import app
from orch.config import parse_config
from orch.git_ops import Git
from orch.loop import RunOutcome, push_run, run_task
from orch.state import RunStore
from orch.tests_runner import test_counts

from .conftest import git, needs_git, py_cmd
from .fakes import FakeBackend, factory_for, returns_plan, reviews, write_fake_cli, writes
from .test_gate_runs import Asker
from .test_plan_runs import PLAN_PATH, commit, notes, plan_text
from .test_run import NOW, config_text, plan_of, setup_repo

pytestmark = needs_git

# Records each call; `pr view` finds nothing until a PR was created.
FAKE_GH = textwrap.dedent(
    """\
    import json, pathlib, sys

    home = pathlib.Path(__file__).parent
    calls = home / "gh-calls.jsonl"
    args = sys.argv[1:]
    body = sys.stdin.read() if "--body-file" in args else ""
    with calls.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"args": args, "body": body}) + "\\n")
    if (home / "gh-fails").exists():
        sys.exit("gh: not logged in")
    if args[:2] == ["pr", "view"]:
        sys.exit("no pull requests found")
    print("https://github.com/example/proj/pull/7")
    """
)
URL = "https://github.com/example/proj/pull/7"


@pytest.fixture
def gh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    command = write_fake_cli(tmp_path, "gh", FAKE_GH)
    monkeypatch.setattr(orch.publish, "GH_COMMAND", tuple(command))
    return tmp_path


def with_remote(repo: Path) -> Path:
    bare = repo.parent / "origin.git"
    git(repo.parent, "init", "--quiet", "--bare", str(bare))
    git(repo, "remote", "add", "origin", str(bare))
    return bare


def calls(gh: Path) -> list[dict[str, object]]:
    path = gh / "gh-calls.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def run(repo: Path, asker: Asker | None = None, *titles: str) -> RunOutcome:
    backend = FakeBackend(
        returns_plan(plan_of()),
        writes({"app.txt": "good"}, message="feat: add app"),
        reviews("approve", *titles),
    )
    return run_task(
        repo, "Add app file", echo=lambda _: None, clock=lambda: NOW,
        backend_factory=factory_for(backend), asker=asker,
    )  # fmt: skip


def pushed(bare: Path) -> str:
    return git(bare, "branch", "--list", "orch/*")


def test_yes_pushes_and_opens_the_pr(git_repo: Path, gh: Path) -> None:
    repo = setup_repo(git_repo, config_text())
    bare = with_remote(repo)
    asker = Asker("push")
    outcome = run(repo, asker, "Naming")

    assert outcome.ok, outcome.reason
    assert (outcome.state.phase, outcome.state.pr_url) == ("done", URL)
    assert outcome.state.branch and outcome.state.branch in pushed(bare)
    question = asker.asked[0]
    assert question.kind == "push" and not question.free_text
    assert any("1 commit(s)" in fact for fact in question.facts)
    assert any("review approved" in fact for fact in question.facts)

    create = calls(gh)[-1]
    args, body = create["args"], str(create["body"])
    assert args[:6] == ["pr", "create", "--base", "main", "--head", outcome.state.branch]  # type: ignore[index]
    assert args[6:8] == ["--title", "feat: add app"]  # type: ignore[index]
    headings = [line for line in body.splitlines() if line.startswith("## ")]
    assert headings == [
        "## Summary", "## Checks", "## Not verified", "## Decisions", "## Details",
    ]  # fmt: skip
    assert "fast-1: passed" in body and "review: approved, 1 round(s)" in body
    assert "minor: Naming (app.txt): left open" in body


@pytest.mark.parametrize("asker", [Asker("later"), Asker(None), None])
def test_nothing_is_pushed_without_your_yes(git_repo: Path, gh: Path, asker: Asker | None) -> None:
    repo = setup_repo(git_repo, config_text())
    bare = with_remote(repo)
    outcome = run(repo, asker)
    assert outcome.ok, outcome.reason
    assert outcome.state.phase == "ready_not_pushed" and outcome.state.pending is None
    assert not pushed(bare) and not calls(gh)

    result = CliRunner().invoke(app, ["push", outcome.state.run_id, "--repo", str(repo)])
    assert result.exit_code == 0, result.output
    assert f"PR ready: {URL}" in result.output
    assert pushed(bare)


def test_push_auto_does_not_ask(git_repo: Path, gh: Path) -> None:
    repo = setup_repo(git_repo, config_text(extra="push: auto\n"))
    bare = with_remote(repo)
    outcome = run(repo, Asker())
    assert outcome.state.phase == "done" and pushed(bare)


def test_a_failed_pr_is_retried_without_asking_again(git_repo: Path, gh: Path) -> None:
    repo = setup_repo(git_repo, config_text())
    with_remote(repo)
    (gh / "gh-fails").write_text("")
    outcome = run(repo, Asker("push"))
    assert outcome.state.phase == "ready_not_pushed" and outcome.state.pushed
    assert "gh pr create failed" in outcome.state.history[-1].note

    (gh / "gh-fails").unlink()
    result = push_run(repo, outcome.state.run_id, echo=lambda _: None)
    assert result == f"PR ready: {URL}"
    assert "already has a PR" in push_run(repo, outcome.state.run_id, echo=lambda _: None)


def test_plan_run_pr_names_the_phase_and_your_decisions(git_repo: Path, gh: Path) -> None:
    repo = setup_repo(git_repo, config_text())
    commit(repo, {PLAN_PATH: plan_text(), "docs/product.md": "Exports matter.\n"})
    with_remote(repo)
    asked = {"question": "Which format?", "options": ["a", "b"], "recommendation": "a", "why": "w"}
    backend = FakeBackend(
        returns_plan(plan_of(open_questions=[asked])),
        returns_plan(plan_of()),
        writes({"app.txt": "good"}),
        reviews(),
        notes(),
    )
    outcome = run_task(
        repo, "", plan_file=PLAN_PATH, phase="P1", echo=lambda _: None, clock=lambda: NOW,
        backend_factory=factory_for(backend), asker=Asker("o1", "push"),
    )  # fmt: skip
    assert outcome.ok, outcome.reason

    body = str(calls(gh)[-1]["body"])
    assert f"Plan: `{PLAN_PATH}`" in body
    assert "- Which format? -> a" in body
    assert "- look at it.: not done" not in body  # the phase's own checks are in the plan
    plan_text_after = Git(repo).run("show", f"{outcome.state.branch}:{PLAN_PATH}")
    assert "| 2026-12-12 | Which format? -> a | w |" in plan_text_after


def test_status_command(git_repo: Path) -> None:
    repo = setup_repo(git_repo, config_text())
    outcome = run(repo)
    runner = CliRunner()
    listed = runner.invoke(app, ["status", "--repo", str(repo)])
    assert f"{outcome.state.run_id}  proj  ready_not_pushed  1/1 steps" in listed.output
    one = runner.invoke(app, ["status", outcome.state.run_id, "--repo", str(repo)])
    assert f"next: orch push {outcome.state.run_id}" in one.output
    assert RunStore(repo).load(outcome.state.run_id).phase == "ready_not_pushed"


def test_config_push_values() -> None:
    base = "project_name: x\ntests: {fast: {commands: [a]}}\n"
    assert parse_config(base).push == "ask"
    assert parse_config(base + "push: auto\n").push == "auto"


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("=== 61 passed, 2 skipped in 1.2s ===", "61 passed, 2 skipped"),
        ("Tests:  1 failed, 60 passed, 61 total\nDone in 3s.", "1 failed, 60 passed"),
        ("  12 passing (40ms)", "12 passing"),
        ("Ran 2 tests in 0.001s\n\nOK", "2 tests"),
        ("all good", ""),
    ],
)
def test_counts_from_test_output(output: str, expected: str) -> None:
    assert test_counts(output) == expected


def test_counts_appear_in_the_checks(git_repo: Path) -> None:
    repo = setup_repo(git_repo, config_text(py_cmd("print('3 passed in 0.1s')")))
    outcome = run(repo)
    assert "(3 passed)" in outcome.state.checks["fast"]

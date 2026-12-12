"""After the steps: the full tier, the GPU lock and the review loop. Agents are fakes."""

from __future__ import annotations

import json
import shlex
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from filelock import FileLock
from typer.testing import CliRunner

import orch.loop
from orch.budget import BudgetExceededError
from orch.cli import app
from orch.gpu import gpu_lock, gpu_lock_path
from orch.roles.reviewer import fit_diff
from orch.state import RunStore

from .conftest import needs_git, py_cmd
from .fakes import (
    FakeBackend,
    agent_result,
    factory_for,
    fails,
    returns_plan,
    reviews,
    writes,
)
from .test_run import CHECK, SECRET, log_of, plan_of, run, setup_repo, worktree

pytestmark = needs_git

# The full tier passes once app.txt says "good" and e2e.txt exists.
FULL = "import pathlib,sys; print('e2e ran'); sys.exit(not pathlib.Path('e2e.txt').exists())"


def config(full: str = "", gpu: bool = False, extra: str = "") -> str:
    tests: dict[str, Any] = {"fast": {"commands": [py_cmd(CHECK)]}, "manual": ["Try it on a phone"]}
    if full:
        tests["full"] = {"commands": [full], "gpu": gpu}
    return f"project_name: demo\ntests: {json.dumps(tests)}\nprotected_paths: ['ci/**']\n{extra}"


@pytest.fixture
def repo(git_repo: Path) -> Path:
    return setup_repo(git_repo, config())


@pytest.fixture
def full_repo(git_repo: Path) -> Path:
    return setup_repo(git_repo, config(py_cmd(FULL)))


def good(**files: str) -> Any:
    return writes({"app.txt": "good", **files})


def labels(backend: FakeBackend) -> list[str]:
    return [r.label for r in backend.requests]


def test_reviewer_sees_the_change_read_only(repo: Path) -> None:
    backend = FakeBackend(returns_plan(plan_of()), good(), reviews())
    outcome, lines = run(repo, backend)

    assert outcome.ok, outcome.reason
    request = backend.requests[-1]
    assert request.mode == "read_only"
    assert request.workdir == worktree(outcome)
    assert request.resume_session_id is None
    assert "Add CSV export" in request.prompt
    assert "+good" in request.prompt
    assert "Keep functions small." in request.prompt
    assert "fast-1: passed" in request.prompt
    assert "Try it on a phone" in request.prompt
    state = RunStore(repo).load(outcome.state.run_id)
    assert (state.phase, state.verdict, state.review_rounds) == ("ready_not_pushed", "approve", 1)
    assert "reviewing" in [h.phase for h in state.history]
    assert any("review: approve" in line for line in lines)


def test_requested_changes_are_fixed_and_reviewed_again(repo: Path) -> None:
    backend = FakeBackend(
        returns_plan(plan_of()),
        good(),
        reviews("request_changes", "No tests"),
        writes({"test_app.txt": "t"}, message="test: cover app"),
        reviews(),
    )
    outcome, _ = run(repo, backend)

    assert outcome.ok, outcome.reason
    assert log_of(repo, outcome) == ["test: cover app", "feat: change things"]
    assert len(outcome.commits) == 2
    assert labels(backend)[2:] == [
        "review1-reviewer-1",
        "review1-coder-1",
        "review2-reviewer-1",
    ]
    fix = backend.requests[3]
    assert fix.mode == "edit"
    assert fix.resume_session_id is None
    assert "[major] No tests (app.txt:1)" in fix.prompt
    assert "<review_issues>" in fix.prompt
    assert "test_app.txt" in backend.requests[4].prompt  # the new diff
    store = RunStore(repo)
    rounds = json.loads(store.path(outcome.state.run_id, "review.json").read_text("utf-8"))
    assert [r["verdict"] for r in rounds] == ["request_changes", "approve"]
    assert [f.name for f in store.load(outcome.state.run_id).fixes] == ["review1"]


def test_review_fix_that_breaks_tests_is_retried_in_its_session(repo: Path) -> None:
    backend = FakeBackend(
        returns_plan(plan_of()),
        good(),
        reviews("request_changes", "Rename"),
        writes({"app.txt": "bad"}),
        writes({"app.txt": "good", "b.txt": "b"}),
        reviews(),
    )
    outcome, _ = run(repo, backend)
    assert outcome.ok, outcome.reason
    assert backend.requests[4].resume_session_id == "session-review1-coder-1"
    assert "failed (exit 1)" in backend.requests[4].prompt


@pytest.mark.parametrize("rounds", [0, 1])
def test_review_rounds_run_out(git_repo: Path, rounds: int) -> None:
    repo = setup_repo(git_repo, config(extra=f"limits: {{max_review_rounds: {rounds}}}\n"))
    answers = [returns_plan(plan_of()), good()]
    for n in range(rounds):
        answers += [reviews("request_changes", "Still wrong"), writes({f"{n}.txt": "x"})]
    backend = FakeBackend(*answers, reviews("request_changes", "Still wrong"))
    outcome, _ = run(repo, backend)

    assert outcome.state.phase == "waiting_decision"
    assert f"after {rounds} fix round(s): Still wrong" in (outcome.reason or "")
    assert len(outcome.commits) == 1 + rounds  # kept for you to look at
    assert not backend.responders


@pytest.mark.parametrize("verdict", ["approve", "request_changes"])
def test_human_decision_stops_the_run(
    repo: Path, monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    backend = FakeBackend(
        returns_plan(plan_of()), good(), reviews(verdict, "Odd", questions=("Keep the old API?",))
    )
    monkeypatch.setattr(orch.loop, "make_backend", factory_for(backend))
    result = CliRunner().invoke(app, ["run", "add app", "--repo", str(repo)])

    assert result.exit_code == 3, result.output
    assert "Keep the old API?" in result.output
    assert "recommended: a" in result.output
    assert not backend.responders


def test_invalid_review_is_retried_once(repo: Path) -> None:
    contradiction = reviews("approve", "Data loss", severity="blocker")
    backend = FakeBackend(returns_plan(plan_of()), good(), contradiction, reviews())
    outcome, _ = run(repo, backend)
    assert outcome.ok, outcome.reason
    assert "can't approve with a blocker" in backend.requests[-1].prompt


def test_two_unusable_reviews_fail_the_run(repo: Path) -> None:
    nothing = lambda req: agent_result(req, structured={"verdict": "lgtm"})  # noqa: E731
    backend = FakeBackend(returns_plan(plan_of()), good(), fails("boom"), nothing)
    outcome, _ = run(repo, backend)
    assert outcome.state.phase == "failed"
    assert "no valid review" in (outcome.reason or "")
    assert len(outcome.commits) == 1


def test_usage_limit_during_review_pauses(repo: Path) -> None:
    backend = FakeBackend(returns_plan(plan_of()), good(), fails("limit", usage_limited=True))
    outcome, _ = run(repo, backend)
    assert outcome.state.phase == "paused_usage_limit"


def test_secrets_are_masked_in_the_review(git_repo: Path) -> None:
    repo = setup_repo(git_repo, config(extra="secrets_for_tests: [DATABASE_URL]\n"))
    (repo / ".env").write_text(f"DATABASE_URL={SECRET}\n", encoding="utf-8")
    backend = FakeBackend(
        returns_plan(plan_of()),
        good(),
        reviews("request_changes", f"Leaks {SECRET}"),
        writes({"b.txt": "b"}),
        reviews("approve", f"Saw {SECRET}"),
    )
    outcome, lines = run(repo, backend)

    assert outcome.ok, outcome.reason
    assert all(SECRET not in r.prompt for r in backend.requests)
    assert outcome.review is not None
    assert SECRET not in outcome.review.model_dump_json()
    for file in RunStore(repo).run_dir(outcome.state.run_id).rglob("*.json"):
        assert SECRET not in file.read_text(encoding="utf-8"), file
    assert not any(SECRET in line for line in lines)


def test_full_tier_runs_once_after_all_steps(full_repo: Path) -> None:
    backend = FakeBackend(
        returns_plan(plan_of(2)), good(**{"e2e.txt": "x"}), writes({"b.txt": "b"}), reviews()
    )
    outcome, lines = run(full_repo, backend)

    assert outcome.ok, outcome.reason
    assert sum("full tier passed" in line for line in lines) == 1
    logs = [p.name for p in RunStore(full_repo).logs_dir(outcome.state.run_id).glob("full-*")]
    assert logs == ["full-01-full-1.log"]
    assert "full tier:\nfull-1: passed" in backend.requests[-1].prompt
    # Steps are told about the fast tier only.
    assert "e2e ran" not in backend.requests[1].prompt


def test_full_tier_failure_goes_to_a_fresh_coder(full_repo: Path) -> None:
    backend = FakeBackend(
        returns_plan(plan_of()), good(), writes({}), writes({"e2e.txt": "x"}), reviews()
    )
    outcome, _ = run(full_repo, backend)

    assert outcome.ok, outcome.reason
    first, second = backend.requests[2], backend.requests[3]
    assert first.label == "full-coder-1"
    assert first.resume_session_id is None
    assert "e2e ran" in first.prompt and "<command_output>" in first.prompt
    assert second.resume_session_id == "session-full-coder-1"
    assert log_of(full_repo, outcome) == ["feat: change things", "feat: change things"]


def test_full_tier_fix_without_a_usable_message(full_repo: Path) -> None:
    backend = FakeBackend(
        returns_plan(plan_of()), good(), writes({"e2e.txt": "x"}, message="done"), reviews()
    )
    outcome, _ = run(full_repo, backend)
    assert log_of(full_repo, outcome)[0] == "fix: make the full test tier pass"


@pytest.mark.parametrize(("attempts", "expected"), [(0, "no fix attempts"), (1, "still fails")])
def test_full_tier_gives_up(git_repo: Path, attempts: int, expected: str) -> None:
    limits = f"limits: {{max_fix_attempts_per_step: {attempts}}}\n"
    repo = setup_repo(git_repo, config(py_cmd(FULL), extra=limits))
    backend = FakeBackend(returns_plan(plan_of()), good(), *[writes({})] * attempts)
    outcome, _ = run(repo, backend)

    assert outcome.state.phase == "waiting_decision"
    assert expected in (outcome.reason or "")
    assert len(outcome.commits) == 1
    assert not backend.responders


def test_full_tier_that_touches_protected_paths_is_caught(git_repo: Path) -> None:
    code = "import pathlib; pathlib.Path('AGENTS.md').write_text('x')"
    repo = setup_repo(git_repo, config(py_cmd(code)))
    outcome, _ = run(repo, FakeBackend(returns_plan(plan_of()), good()))
    assert outcome.state.phase == "waiting_decision"
    assert "the full tier changed protected paths" in (outcome.reason or "")


def test_review_fix_runs_fast_and_full_again(full_repo: Path) -> None:
    backend = FakeBackend(
        returns_plan(plan_of()),
        good(**{"e2e.txt": "x"}),
        reviews("request_changes", "Tidy up"),
        writes({"b.txt": "b"}),
        reviews(),
    )
    outcome, _ = run(full_repo, backend)
    assert outcome.ok, outcome.reason
    logs = RunStore(full_repo).logs_dir(outcome.state.run_id)
    assert sorted(p.name for p in logs.glob("review1-attempt1-*")) == [
        "review1-attempt1-01-fast-1.log",
        "review1-attempt1-full-01-full-1.log",
    ]


def test_nothing_committed_means_no_full_tier_and_no_review(git_repo: Path) -> None:
    text = config(py_cmd(FULL)).replace(json.dumps(py_cmd(CHECK)), json.dumps(py_cmd("pass")))
    repo = setup_repo(git_repo, text)
    outcome, lines = run(repo, FakeBackend(returns_plan(plan_of()), writes({})))
    assert outcome.ok, outcome.reason
    assert outcome.review is None
    assert not any("full tier" in line for line in lines)


# ------------------------------------------------------------------ GPU lock

PROBE = """
import sys
from filelock import FileLock, Timeout
try:
    FileLock(sys.argv[1]).acquire(blocking=False)
    held = False
except Timeout:
    held = True
sys.exit(held != (sys.argv[2] == "held"))
"""


@pytest.mark.parametrize(("gpu", "expected"), [(True, "held"), (False, "free")])
def test_gpu_tier_holds_the_machine_lock(git_repo: Path, gpu: bool, expected: str) -> None:
    # Outside the repo, so it isn't part of the change.
    probe = git_repo.parent / "probe.py"
    probe.write_text(PROBE, encoding="utf-8")
    path = gpu_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    command = shlex.join([sys.executable, str(probe), str(path), expected])
    repo = setup_repo(git_repo, config(command, gpu=gpu))
    outcome, _ = run(repo, FakeBackend(returns_plan(plan_of()), good(), reviews()))
    assert outcome.ok, outcome.reason
    with FileLock(path).acquire(blocking=False):  # released afterwards
        pass


def test_gpu_lock_waits_for_the_holder(tmp_path: Path) -> None:
    path = tmp_path / "gpu.lock"
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with FileLock(path):
            held.set()
            release.wait(10)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(10)
    lines: list[str] = []

    def echo(line: str) -> None:
        lines.append(line)
        release.set()  # free it once the waiting is announced

    try:
        with gpu_lock(10, echo, path):
            pass
    finally:
        release.set()
        holder.join()
    assert "waiting for the GPU" in lines[0]


def test_gpu_lock_gives_up_when_the_run_is_out_of_time(tmp_path: Path) -> None:
    path = tmp_path / "gpu.lock"
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with FileLock(path):
            held.set()
            release.wait(10)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(10)
    try:
        with pytest.raises(BudgetExceededError, match="GPU"), gpu_lock(0.2, print, path):
            pass
    finally:
        release.set()
        holder.join()


# ------------------------------------------------------------------ diff size


def test_long_diff_keeps_whole_files_and_names_the_rest() -> None:
    small = "diff --git a/a.py b/a.py\n+a"
    big = "diff --git a/big.lock b/big.lock\n" + "+x\n" * 500
    last = "diff --git a/z.py b/z.py\n+z"
    shown = fit_diff("\n".join([small, big, last]), max_chars=200)
    assert "+a" in shown and "+z" in shown
    assert "+x" not in shown
    assert "Read these changed files yourself: big.lock]" in shown
    assert fit_diff(small, max_chars=200) == small

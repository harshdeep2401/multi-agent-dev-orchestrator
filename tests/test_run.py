"""The full run: plan, code, fast tier, fix, commit. The agents are fakes; git is real."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import orch.loop
from orch.cli import app
from orch.config import CONFIG_FILENAME, ConfigError
from orch.git_ops import DirtyRepoError
from orch.loop import RunOutcome, run_task
from orch.state import RunStore

from .conftest import git, needs_git, py_cmd
from .fakes import (
    VALID_PLAN,
    FakeBackend,
    Responder,
    factory_for,
    fails,
    returns_plan,
    reviews,
    writes,
)

pytestmark = needs_git

NOW = datetime(2026, 12, 12, 9, 0, 0)
# The fast tier passes once app.txt says "good".
CHECK = (
    "import pathlib,sys; t = pathlib.Path('app.txt').read_text(); print(t); sys.exit(t != 'good')"
)
SECRET = "postgres://fake-test-password"  # noqa: S105 - not a real one


def config_text(command: str = "", extra: str = "") -> str:
    tier = json.dumps({"fast": {"commands": [command or py_cmd(CHECK)]}})
    return f"project_name: demo\ntests: {tier}\nprotected_paths: ['ci/**']\n{extra}"


def setup_repo(repo: Path, config: str) -> Path:
    (repo / CONFIG_FILENAME).write_text(config, encoding="utf-8")
    (repo / "AGENTS.md").write_text("Keep functions small.\n", encoding="utf-8")
    (repo / ".gitignore").write_bytes(b".orch/\n.env\n")
    (repo / "old.txt").write_bytes(b"old\n")
    git(repo, "add", "--all")
    git(repo, "commit", "--quiet", "-m", "orch config")
    return repo


@pytest.fixture
def repo(git_repo: Path) -> Path:
    return setup_repo(git_repo, config_text())


def plan_of(keep: int = 1, **changes: Any) -> dict[str, Any]:
    plan = copy.deepcopy(VALID_PLAN)
    plan["steps"] = plan["steps"][:keep]
    plan["steps"][0]["files"] = ["app.txt"]
    plan.update(changes)
    return plan


def run(
    repo: Path, backend: FakeBackend, clock: Callable[[], datetime] = lambda: NOW
) -> tuple[RunOutcome, list[str]]:
    lines: list[str] = []
    outcome = run_task(
        repo, "Add CSV export", echo=lines.append, clock=clock,
        backend_factory=factory_for(backend),
    )  # fmt: skip
    return outcome, lines


def worktree(outcome: RunOutcome) -> Path:
    assert outcome.state.worktree
    return Path(outcome.state.worktree)


def log_of(repo: Path, outcome: RunOutcome) -> list[str]:
    assert outcome.state.branch
    return git(repo, "log", "--format=%s", f"main..{outcome.state.branch}").splitlines()


def test_two_steps_are_tested_and_committed(repo: Path) -> None:
    backend = FakeBackend(
        returns_plan(plan_of(2)),
        writes({"app.txt": "good"}, message="feat: add app"),
        writes({"more.txt": "x"}, message="test: cover app", delete=("old.txt",)),
        reviews(),
    )
    head = git(repo, "rev-parse", "HEAD")
    outcome, lines = run(repo, backend)

    assert outcome.ok, outcome.reason
    assert outcome.state.phase == "ready_not_pushed"  # the repo has no remote
    assert log_of(repo, outcome) == ["test: cover app", "feat: add app"]
    assert not (worktree(outcome) / "old.txt").exists()
    assert "old.txt" in git(worktree(outcome), "show", "--stat", "HEAD")
    # The user's checkout is untouched.
    assert git(repo, "rev-parse", "HEAD") == head
    assert git(repo, "status", "--porcelain") == ""
    assert not (repo / "app.txt").exists()

    planner, first, second, _ = backend.requests
    assert planner.mode == "read_only"
    assert planner.workdir == worktree(outcome)
    assert (first.mode, second.mode) == ("edit", "edit")
    assert first.workdir == worktree(outcome)
    assert first.resume_session_id is None and second.resume_session_id is None
    assert "Keep functions small." in first.prompt
    assert "(none yet)" in first.prompt
    assert "+good" in second.prompt  # the diff so far
    assert [s.status for s in RunStore(repo).load(outcome.state.run_id).steps] == ["done", "done"]
    assert any("fast tier passed" in line for line in lines)


def test_failure_goes_back_to_the_same_session(repo: Path) -> None:
    backend = FakeBackend(
        returns_plan(plan_of()),
        writes({"app.txt": "bad"}),
        writes({"app.txt": "good"}),
        reviews(),
    )
    outcome, _ = run(repo, backend)

    assert outcome.ok, outcome.reason
    fix = backend.requests[2]
    assert fix.resume_session_id == "session-step1-coder-1"
    assert "failed (exit 1)" in fix.prompt
    assert "bad" in fix.prompt
    assert outcome.state.steps[0].attempts == 2
    assert len(log_of(repo, outcome)) == 1


def test_retries_run_out_and_nothing_is_committed(git_repo: Path) -> None:
    repo = setup_repo(git_repo, config_text(extra="limits: {max_fix_attempts_per_step: 1}\n"))
    backend = FakeBackend(
        returns_plan(plan_of()), writes({"app.txt": "bad"}), writes({"app.txt": "worse"})
    )
    outcome, _ = run(repo, backend)

    assert not outcome.ok
    assert outcome.state.phase == "waiting_decision"
    assert "still fails after 2 attempt(s)" in (outcome.reason or "")
    assert log_of(repo, outcome) == []
    assert (worktree(outcome) / "app.txt").read_text() == "worse"  # kept for inspection


def test_failed_coder_call_counts_as_an_attempt(repo: Path) -> None:
    backend = FakeBackend(
        returns_plan(plan_of()), fails("timed out"), writes({"app.txt": "good"}), reviews()
    )
    outcome, _ = run(repo, backend)
    assert outcome.ok, outcome.reason
    retry = backend.requests[2]
    assert retry.resume_session_id == "session-step1-coder-1"
    assert "timed out" in retry.prompt


@pytest.mark.parametrize("path", ["ci/build.yml", "AGENTS.md", "orchestrator.yaml", "CI/x.yml"])
def test_protected_change_stops_before_tests(repo: Path, path: str) -> None:
    backend = FakeBackend(returns_plan(plan_of()), writes({"app.txt": "good", path: "changed"}))
    outcome, _ = run(repo, backend)

    assert outcome.state.phase == "waiting_decision"
    assert "protected" in (outcome.reason or "")
    assert log_of(repo, outcome) == []
    assert not list(RunStore(repo).logs_dir(outcome.state.run_id).glob("step1-attempt1-*"))


def test_tests_that_touch_protected_paths_are_caught(git_repo: Path) -> None:
    code = "import pathlib; pathlib.Path('AGENTS.md').write_text('x')"
    repo = setup_repo(git_repo, config_text(py_cmd(code)))
    outcome, _ = run(repo, FakeBackend(returns_plan(plan_of()), writes({"app.txt": "good"})))
    assert outcome.state.phase == "waiting_decision"
    assert "AGENTS.md" in (outcome.reason or "")
    assert log_of(repo, outcome) == []


@pytest.mark.parametrize("target", ["../escape.txt", "AGENTS.md", ".git", ".env.local", "src"])
def test_risky_deletions_are_refused(repo: Path, target: str) -> None:
    files = {"app.txt": "good", "src/a.txt": "a"}
    if target == ".env.local":
        files[target] = "x"
    backend = FakeBackend(
        returns_plan(plan_of()),
        writes(files, delete=(target,)),
        writes({}),
        reviews(),
    )
    outcome, _ = run(repo, backend)
    assert "deletions were refused" in backend.requests[2].prompt
    assert (worktree(outcome) / "AGENTS.md").is_file()
    assert (worktree(outcome) / ".git").is_file()


SHOW_ENV = (
    "import os,pathlib; e = os.environ; "
    "print(e['DATABASE_URL']); print('port', e['APP_PORT']); "
    "print('key', 'ANTHROPIC_API_KEY' in e, 'ORCH_NTFY_TOPIC' in e); "
    "raise SystemExit(pathlib.Path('app.txt').read_text() != 'good')"
)
SECRETS = "secrets_for_tests: [DATABASE_URL]\nports_for_tests: [APP_PORT]\n"


def test_deleting_a_file_already_gone_is_not_a_failure(repo: Path) -> None:
    backend = FakeBackend(
        returns_plan(plan_of()),
        writes({"app.txt": "bad"}, delete=("old.txt",)),
        writes({"app.txt": "good"}, delete=("old.txt",)),
        reviews(),
    )
    outcome, _ = run(repo, backend)
    assert outcome.ok, outcome.reason
    assert outcome.state.steps[0].attempts == 2


def test_secrets_reach_tests_only_and_are_masked(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = setup_repo(git_repo, config_text(py_cmd(SHOW_ENV), SECRETS))
    (repo / ".env").write_text(f"DATABASE_URL={SECRET}\n", encoding="utf-8")
    monkeypatch.setenv("DATABASE_URL", "from-the-process")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-must-not-pass")
    monkeypatch.setenv("ORCH_NTFY_TOPIC", "topic-must-not-pass")
    backend = FakeBackend(
        returns_plan(plan_of()),
        writes({"app.txt": "bad"}),
        writes({"app.txt": "good"}),
        reviews(),
    )
    factory = factory_for(backend)
    outcome = run_task(repo, "t", echo=lambda _: None, clock=lambda: NOW, backend_factory=factory)

    assert outcome.ok, outcome.reason
    for _, env in factory.seen:  # type: ignore[attr-defined]
        assert "DATABASE_URL" not in env and "APP_PORT" not in env
    port = outcome.state.ports["APP_PORT"]
    feedback = backend.requests[2].prompt
    assert f"port {port}" in feedback
    assert "key False False" in feedback
    assert "***REDACTED***" in feedback
    assert all(SECRET not in r.prompt for r in backend.requests)
    for file in RunStore(repo).run_dir(outcome.state.run_id).rglob("*"):
        if file.is_file():
            assert SECRET not in file.read_text(encoding="utf-8", errors="replace"), file


@pytest.mark.parametrize(
    "files", [{"app.txt": "good", "dump.txt": f"url={SECRET}"}, {"app.txt": "good", "k.pem": "x"}]
)
def test_secrets_are_never_committed(git_repo: Path, files: dict[str, str]) -> None:
    repo = setup_repo(git_repo, config_text(extra="secrets_for_tests: [DATABASE_URL]\n"))
    (repo / ".env").write_text(f"DATABASE_URL={SECRET}\n", encoding="utf-8")
    outcome, _ = run(repo, FakeBackend(returns_plan(plan_of()), writes(files)))
    assert outcome.state.phase == "waiting_decision"
    assert "would commit secrets" in (outcome.reason or "")
    assert SECRET not in (outcome.reason or "")
    assert log_of(repo, outcome) == []


def test_missing_secret_starts_no_run(git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = setup_repo(git_repo, config_text(extra="secrets_for_tests: [DATABASE_URL]\n"))
    # Only the repo's .env counts, not the process environment.
    monkeypatch.setenv("DATABASE_URL", SECRET)
    with pytest.raises(ConfigError, match="set DATABASE_URL in"):
        run(repo, FakeBackend())
    assert RunStore(repo).list_ids() == []


def test_dirty_checkout_starts_no_run(repo: Path) -> None:
    (repo / "README.md").write_bytes(b"changed, not committed\n")
    with pytest.raises(DirtyRepoError):
        run(repo, FakeBackend())
    assert RunStore(repo).list_ids() == []


def test_codex_coder_is_refused(git_repo: Path) -> None:
    repo = setup_repo(git_repo, config_text(extra="roles: {coder: {backend: codex, model: m}}\n"))
    with pytest.raises(ConfigError, match="only claude_code"):
        run(repo, FakeBackend())


@pytest.mark.parametrize(
    "changes",
    [
        {"open_questions": [
            {"question": "Which?", "options": ["a", "b"], "recommendation": "a", "why": ""}
        ]},
        {"steps": [{**VALID_PLAN["steps"][0], "files": ["ci/build.yml"]}]},
    ],
)  # fmt: skip
def test_plan_gate_stops_before_coding(repo: Path, changes: dict[str, Any]) -> None:
    backend = FakeBackend(returns_plan(plan_of(**changes)))
    outcome, _ = run(repo, backend)
    assert outcome.state.phase == "waiting_decision"
    assert len(backend.requests) == 1


def test_usage_limit_pauses(repo: Path) -> None:
    backend = FakeBackend(returns_plan(plan_of()), fails("limit reached", usage_limited=True))
    outcome, _ = run(repo, backend)
    assert outcome.state.phase == "paused_usage_limit"
    assert log_of(repo, outcome) == []


def test_agent_call_cap(git_repo: Path) -> None:
    repo = setup_repo(git_repo, config_text(extra="limits: {max_agent_calls: 2}\n"))
    backend = FakeBackend(returns_plan(plan_of()), writes({"app.txt": "bad"}))
    outcome, _ = run(repo, backend)
    assert outcome.state.phase == "waiting_decision"
    assert "max_agent_calls" in (outcome.reason or "")


def test_runtime_cap(git_repo: Path) -> None:
    repo = setup_repo(git_repo, config_text(extra="limits: {max_runtime_minutes: 10}\n"))
    now = [NOW]

    def slow(inner: Responder) -> Responder:
        def respond(request: Any) -> Any:
            now[0] += timedelta(minutes=11)
            return inner(request)

        return respond

    backend = FakeBackend(slow(returns_plan(plan_of())))
    outcome, _ = run(repo, backend, clock=lambda: now[0])
    assert "max_runtime_minutes" in (outcome.reason or "")


def test_planner_failure(repo: Path) -> None:
    outcome, _ = run(repo, FakeBackend(fails("a"), fails("b")))
    assert outcome.state.phase == "failed"


def test_step_with_no_changes_is_done_without_a_commit(git_repo: Path) -> None:
    repo = setup_repo(git_repo, config_text(py_cmd("pass")))
    outcome, _ = run(repo, FakeBackend(returns_plan(plan_of()), writes({})))
    assert outcome.ok, outcome.reason
    assert outcome.commits == []


@pytest.mark.parametrize(
    ("proposed", "expected"),
    [
        ("fix(api): handle commas.\n\nCo-Authored-By: Claude <x@y>", "fix(api): handle commas"),
        ("Did some things", "feat: add CSV serializer"),
        ("chore: generated with Claude Code", "feat: add CSV serializer"),
    ],
)
def test_commit_messages_are_cleaned(repo: Path, proposed: str, expected: str) -> None:
    backend = FakeBackend(
        returns_plan(plan_of()), writes({"app.txt": "good"}, message=proposed), reviews()
    )
    outcome, _ = run(repo, backend)
    assert log_of(repo, outcome) == [expected]
    assert outcome.state.branch
    body = git(repo, "log", "-1", "--format=%B", outcome.state.branch)
    assert body.strip() == expected


def test_cli_run(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backend = FakeBackend(
        returns_plan(plan_of()), writes({"app.txt": "good"}), reviews("approve", "Naming")
    )
    monkeypatch.setattr(orch.loop, "make_backend", factory_for(backend))
    result = CliRunner().invoke(app, ["run", "add app", "--repo", str(repo)])
    assert result.exit_code == 0, result.output
    assert "orch: done: 1 commit on orch/add-app-" in result.output
    assert "review: approved after 1 round" in result.output
    assert "[minor] Naming app.txt:1" in result.output
    assert "not pushed; when you want the PR: orch push" in result.output


def test_cli_run_stopped(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    question = {"question": "Which?", "options": ["a", "b"], "recommendation": "a", "why": ""}
    backend = FakeBackend(returns_plan(plan_of(open_questions=[question])))
    monkeypatch.setattr(orch.loop, "make_backend", factory_for(backend))
    result = CliRunner().invoke(app, ["run", "add app", "--repo", str(repo)])
    assert result.exit_code == 3, result.output
    assert "Which?" in result.output
    assert "worktree kept" in result.output

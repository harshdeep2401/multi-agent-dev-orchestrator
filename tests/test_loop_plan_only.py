from __future__ import annotations

import copy
import json
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

import orch.loop
from orch.accounts import agent_environ, default_account
from orch.cli import app
from orch.config import CONFIG_FILENAME, ConfigError
from orch.loop import run_plan_only
from orch.state import RunStore
from orch.user_config import UserConfig, user_state_dir

from .conftest import git, needs_git
from .fakes import VALID_PLAN, FakeBackend, factory_for, fails, returns_plan

NOW = datetime(2026, 11, 30, 9, 0, 0)
CONFIG_TEXT = (
    "project_name: demo\ntests: {fast: {commands: [pytest -q]}}\nprotected_paths: ['src/api/**']\n"
)


@pytest.fixture
def repo(git_repo: Path) -> Path:
    (git_repo / CONFIG_FILENAME).write_text(CONFIG_TEXT, encoding="utf-8")
    (git_repo / "AGENTS.md").write_text("Keep functions small.\n", encoding="utf-8")
    git(git_repo, "add", "--all")
    git(git_repo, "commit", "--quiet", "-m", "orch config")
    return git_repo


def _run(repo: Path, backend: FakeBackend) -> tuple[orch.loop.PlanOutcome, list[str]]:
    lines: list[str] = []
    outcome = run_plan_only(
        repo, "Add CSV export", echo=lines.append, clock=lambda: NOW,
        backend_factory=factory_for(backend),
    )  # fmt: skip
    return outcome, lines


@needs_git
def test_plan_only_happy_path(repo: Path) -> None:
    backend = FakeBackend(returns_plan())
    head_before = git(repo, "rev-parse", "HEAD")
    outcome, lines = _run(repo, backend)

    assert outcome.ok
    assert outcome.state.phase == "planned"
    assert outcome.protected == {2: [("src/api/routes.py", "src/api/**")]}
    assert outcome.needs_decision
    run_dir = RunStore(repo).run_dir(outcome.state.run_id)
    assert json.loads((run_dir / "plan.json").read_text()) == VALID_PLAN
    assert "### 1. Add CSV serializer" in (run_dir / "plan.md").read_text()
    state = json.loads((run_dir / "state.json").read_text())
    assert [h["phase"] for h in state["history"]] == ["created", "planning", "planned"]
    assert state["agent_calls"] == 1
    assert (run_dir / "calls.jsonl").is_file()
    # The planner ran read-only in the repo itself; nothing in git changed.
    [request] = backend.requests
    assert request.workdir == repo
    assert request.mode == "read_only"
    assert "Keep functions small." in request.prompt
    assert git(repo, "rev-parse", "HEAD") == head_before
    assert git(repo, "status", "--porcelain") == ""  # .orch/ is gitignored
    assert lines[0].startswith("orch: run ")
    assert any("planning with claude_code / claude-opus-5-5" in line for line in lines)


@needs_git
def test_plan_without_questions_or_protected_paths(repo: Path) -> None:
    plan = copy.deepcopy(VALID_PLAN)
    plan["steps"][1]["files"] = ["src/web/routes.py"]
    outcome, _ = _run(repo, FakeBackend(returns_plan(plan)))
    assert outcome.ok
    assert not outcome.needs_decision


@needs_git
def test_planner_failure_marks_run_failed(repo: Path) -> None:
    outcome, _ = _run(repo, FakeBackend(fails("a"), fails("b")))
    assert not outcome.ok
    assert outcome.state.phase == "failed"
    assert "b" in (outcome.error or "")
    assert RunStore(repo).load(outcome.state.run_id).error


@needs_git
def test_usage_limit_pauses_run(repo: Path) -> None:
    outcome, _ = _run(repo, FakeBackend(fails("limit reached", usage_limited=True)))
    assert outcome.state.phase == "paused_usage_limit"
    assert "usage limit" in (outcome.error or "")


@needs_git
def test_agents_never_get_secrets(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-pass")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-pass")
    monkeypatch.setenv("ORCH_NTFY_TOPIC", "secret-topic")
    backend = FakeBackend(returns_plan())
    factory = factory_for(backend)
    run_plan_only(repo, "t", echo=lambda _: None, clock=lambda: NOW, backend_factory=factory)
    [(name, env)] = factory.seen  # type: ignore[attr-defined]
    assert name == "claude_code"
    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "ORCH_NTFY_TOPIC"):
        assert var not in env
    assert "PATH" in env


def test_agent_environ_keeps_ordinary_vars() -> None:
    base = {"PATH": "/bin", "HOME": "/h", "CODEX_API_KEY": "k", "CLAUDE_CONFIG_DIR": "/mine"}
    env = agent_environ(UserConfig(), default_account("claude_code"), base=base)
    # No account named: the CLI's own default login, wherever the user keeps it.
    assert env == {"PATH": "/bin", "HOME": "/h", "CLAUDE_CONFIG_DIR": "/mine"}


def _ledger(account: str) -> list[dict[str, object]]:
    path = user_state_dir() / "usage" / f"{account}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@needs_git
def test_default_account_is_recorded(repo: Path) -> None:
    outcome, _ = _run(repo, FakeBackend(fails("a"), returns_plan()))
    calls = RunStore(repo).path(outcome.state.run_id, "calls.jsonl").read_text(encoding="utf-8")
    assert [json.loads(c)["account"] for c in calls.splitlines()] == ["default-claude_code"] * 2
    entries = _ledger("default-claude_code")
    assert [e["outcome"] for e in entries] == ["failed", "ok"]
    assert entries[0]["run_id"] == outcome.state.run_id
    assert entries[0]["role"] == "planner"
    assert entries[0]["model"] == "claude-opus-5-5"
    assert entries[0]["output_tokens"] == 20
    assert str(entries[0]["started_at"]) <= str(entries[0]["ended_at"])


@needs_git
def test_named_account_sets_config_dir_and_ledger(repo: Path, tmp_path: Path) -> None:
    folder = tmp_path / "claude-work"
    folder.mkdir()
    (repo / CONFIG_FILENAME).write_text(
        CONFIG_TEXT + "roles: {planner: {backend: claude_code, model: opus, account: work}}\n",
        encoding="utf-8",
    )
    user = UserConfig.model_validate(
        {"accounts": {"work": {"backend": "claude_code", "config_dir": str(folder)}}}
    )
    factory = factory_for(FakeBackend(fails("limit reached", usage_limited=True)))
    lines: list[str] = []
    run_plan_only(
        repo, "t", echo=lines.append, clock=lambda: NOW, backend_factory=factory, user_config=user
    )
    [(_, env)] = factory.seen  # type: ignore[attr-defined]
    assert env["CLAUDE_CONFIG_DIR"] == str(folder)
    assert [e["outcome"] for e in _ledger("work")] == ["usage_limited"]
    assert any("(work)" in line for line in lines)


@needs_git
def test_unknown_account_starts_no_run(repo: Path) -> None:
    (repo / CONFIG_FILENAME).write_text(
        CONFIG_TEXT + "roles: {planner: {backend: claude_code, model: opus, account: nope}}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="unknown account"):
        run_plan_only(repo, "t", echo=lambda _: None)
    assert RunStore(repo).list_ids() == []
    result = CliRunner().invoke(app, ["run", "--plan-only", "t", "--repo", str(repo)])
    assert result.exit_code == 1
    assert "unknown account" in result.output


# --------------------------------------------------------------------------- CLI


@needs_git
def test_cli_plan_only(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backend = FakeBackend(returns_plan())
    monkeypatch.setattr(orch.loop, "make_backend", factory_for(backend))
    result = CliRunner().invoke(app, ["run", "--plan-only", "Add CSV export", "--repo", str(repo)])
    assert result.exit_code == 0, result.output
    assert "orch: plan ready: 2 steps, 0 open questions" in result.output
    assert "1. Add CSV serializer" in result.output
    assert "2. Expose /export.csv  [protected paths]" in result.output
    assert "needs your decision" in result.output
    assert "plan.md" in result.output


@needs_git
def test_cli_dry_run_is_plan_only(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(orch.loop, "make_backend", factory_for(FakeBackend(returns_plan())))
    result = CliRunner().invoke(app, ["run", "--dry-run", "x", "--repo", str(repo)])
    assert result.exit_code == 0, result.output


@needs_git
def test_cli_plan_failure(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(orch.loop, "make_backend", factory_for(FakeBackend(fails(), fails())))
    result = CliRunner().invoke(app, ["run", "--plan-only", "x", "--repo", str(repo)])
    assert result.exit_code == 1
    assert "planning failed" in result.output


def test_cli_plan_only_needs_config(tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["run", "--plan-only", "x", "--repo", str(tmp_path)])
    assert result.exit_code == 1
    assert "orch init" in result.output


@needs_git
def test_cli_rejects_empty_task(repo: Path) -> None:
    result = CliRunner().invoke(app, ["run", "--plan-only", "   ", "--repo", str(repo)])
    assert result.exit_code == 1
    assert "empty" in result.output

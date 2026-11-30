from __future__ import annotations

import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from typer.testing import CliRunner

from orch.checks import CheckResult, ProbeResult, Status, find_repo_root, has_failures, run_checks
from orch.cli import app
from orch.config import CONFIG_FILENAME
from orch.env import Env

GOOD_ENV = Env(environ={"ANTHROPIC_API_KEY": "sk-ant-xxxxxxxxxxxx", "OPENAI_API_KEY": "sk-yyyyyyy"})


class FakeProbe:
    """Pretends git, gh, claude and the configured commands all exist and succeed."""

    def __init__(self) -> None:
        self.programs: dict[str, str | None] = {
            "git": "/usr/bin/git",
            "gh": "/usr/bin/gh",
            "claude": "/usr/bin/claude",
            "npm": "/usr/bin/npm",
            "python": "/usr/bin/python",
        }
        # Keyed by argv[1:] joined with spaces; anything not listed returns 0 / "".
        self.responses: dict[str, ProbeResult] = {
            "rev-parse --is-inside-work-tree": ProbeResult(0, "true"),
            "--version": ProbeResult(0, "2.1.0 (Claude Code)"),
            "ls-files --error-unmatch .env": ProbeResult(1, ""),
        }
        self.calls: list[list[str]] = []

    def which(self, program: str) -> str | None:
        return self.programs.get(program)

    def run(self, argv: Sequence[str], cwd: Path) -> ProbeResult:
        self.calls.append(list(argv))
        return self.responses.get(" ".join(argv[1:]), ProbeResult(0, ""))


@pytest.fixture
def repo(tmp_path: Path, full_config_text: str) -> Path:
    (tmp_path / CONFIG_FILENAME).write_text(full_config_text, encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("# rules\n", encoding="utf-8")
    return tmp_path


def _by_name(results: list[CheckResult]) -> dict[str, CheckResult]:
    return {r.name: r for r in results}


def test_all_good(repo: Path) -> None:
    results = run_checks(repo, FakeProbe(), GOOD_ENV)
    assert not has_failures(results), results
    names = _by_name(results)
    for expected in [
        CONFIG_FILENAME,
        "git repo",
        "base branch",
        "instructions",
        "claude CLI",
        "gh CLI",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "command install",
        "command build",
        "notify console",
    ]:
        assert names[expected].status is Status.OK, expected


def test_invalid_config_stops_early(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text("project_name: x\n", encoding="utf-8")
    probe = FakeProbe()
    results = run_checks(tmp_path, probe, GOOD_ENV)
    assert [r.status for r in results] == [Status.FAIL]
    assert "commands" in results[0].detail
    assert probe.calls == []


def test_missing_config(tmp_path: Path) -> None:
    results = run_checks(tmp_path, FakeProbe(), GOOD_ENV)
    assert results[0].status is Status.FAIL
    assert "orch init" in results[0].detail


def test_missing_api_key_fails_without_printing_others(repo: Path) -> None:
    env = Env(environ={"ANTHROPIC_API_KEY": "sk-ant-secretvalue123"})
    results = run_checks(repo, FakeProbe(), env)
    names = _by_name(results)
    assert names["OPENAI_API_KEY"].status is Status.FAIL
    assert names["ANTHROPIC_API_KEY"].status is Status.OK
    assert names["ANTHROPIC_API_KEY"].detail == "set (from environment)"
    assert all("secretvalue" not in r.detail for r in results)


def test_api_key_from_dotenv_is_reported_by_source(repo: Path) -> None:
    env = Env(environ={"OPENAI_API_KEY": "x" * 10}, dotenv={"ANTHROPIC_API_KEY": "y" * 10})
    names = _by_name(run_checks(repo, FakeProbe(), env))
    assert names["ANTHROPIC_API_KEY"].detail == "set (from .env)"


def test_only_providers_in_use_need_keys(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text(
        "project_name: x\ncommands: {test: python -m pytest}\n"
        "models:\n  reviewer: {provider: anthropic, model: m}\n",
        encoding="utf-8",
    )
    (tmp_path / "AGENTS.md").write_text("", encoding="utf-8")
    env = Env(environ={"ANTHROPIC_API_KEY": "k" * 10})
    results = run_checks(tmp_path, FakeProbe(), env)
    assert not has_failures(results)
    assert "OPENAI_API_KEY" not in _by_name(results)


def test_missing_command_executable(repo: Path) -> None:
    probe = FakeProbe()
    probe.programs["npm"] = None
    names = _by_name(run_checks(repo, probe, GOOD_ENV))
    assert names["command install"].status is Status.FAIL
    assert "'npm' not found on PATH" in names["command install"].detail


def test_repo_relative_command_path(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text(
        "project_name: x\ncommands:\n  test: ./gradlew test\n  lint: ./missing.sh\n",
        encoding="utf-8",
    )
    (tmp_path / "AGENTS.md").write_text("", encoding="utf-8")
    (tmp_path / "gradlew").write_text("", encoding="utf-8")
    names = _by_name(run_checks(tmp_path, FakeProbe(), GOOD_ENV))
    assert names["command test"].status is Status.OK
    assert names["command lint"].status is Status.FAIL
    assert "in the repo" in names["command lint"].detail


@pytest.mark.parametrize("program", ["claude", "gh", "git"])
def test_missing_cli(repo: Path, program: str) -> None:
    probe = FakeProbe()
    probe.programs[program] = None
    results = run_checks(repo, probe, GOOD_ENV)
    assert has_failures(results)
    assert any(r.status is Status.FAIL and "not found on PATH" in r.detail for r in results)


def test_gh_not_authenticated(repo: Path) -> None:
    probe = FakeProbe()
    probe.responses["auth status"] = ProbeResult(1, "not logged in")
    names = _by_name(run_checks(repo, probe, GOOD_ENV))
    assert names["gh CLI"].status is Status.FAIL
    assert "gh auth login" in names["gh CLI"].detail


def test_not_a_git_repo(repo: Path) -> None:
    probe = FakeProbe()
    probe.responses["rev-parse --is-inside-work-tree"] = ProbeResult(128, "fatal")
    names = _by_name(run_checks(repo, probe, GOOD_ENV))
    assert names["git repo"].status is Status.FAIL
    assert "base branch" not in names


def test_base_branch_only_on_remote_warns(repo: Path) -> None:
    probe = FakeProbe()
    probe.responses["rev-parse --verify --quiet refs/heads/main"] = ProbeResult(1, "")
    names = _by_name(run_checks(repo, probe, GOOD_ENV))
    assert names["base branch"].status is Status.WARN


def test_base_branch_missing_fails(repo: Path) -> None:
    probe = FakeProbe()
    probe.responses["rev-parse --verify --quiet refs/heads/main"] = ProbeResult(1, "")
    probe.responses["rev-parse --verify --quiet refs/remotes/origin/main"] = ProbeResult(1, "")
    names = _by_name(run_checks(repo, probe, GOOD_ENV))
    assert names["base branch"].status is Status.FAIL


def test_missing_instructions_file(repo: Path) -> None:
    (repo / "AGENTS.md").unlink()
    names = _by_name(run_checks(repo, FakeProbe(), GOOD_ENV))
    assert names["instructions"].status is Status.FAIL


def test_orch_dir_not_ignored_warns(repo: Path) -> None:
    probe = FakeProbe()
    probe.responses["check-ignore -q .orch/runs"] = ProbeResult(1, "")
    names = _by_name(run_checks(repo, probe, GOOD_ENV))
    assert names[".gitignore"].status is Status.WARN


def test_tracked_dotenv_fails(repo: Path) -> None:
    (repo / ".env").write_text("X=1\n", encoding="utf-8")
    probe = FakeProbe()
    probe.responses["ls-files --error-unmatch .env"] = ProbeResult(0, ".env")
    names = _by_name(run_checks(repo, probe, GOOD_ENV))
    assert names[".env"].status is Status.FAIL


def test_unignored_dotenv_warns(repo: Path) -> None:
    (repo / ".env").write_text("X=1\n", encoding="utf-8")
    probe = FakeProbe()
    probe.responses["check-ignore -q .env"] = ProbeResult(1, "")
    names = _by_name(run_checks(repo, probe, GOOD_ENV))
    assert names[".env"].status is Status.WARN


def test_notification_channel_env_vars(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text(
        "project_name: x\ncommands: {test: python -m pytest}\n"
        "notifications: {method: [console, ntfy, telegram]}\n",
        encoding="utf-8",
    )
    (tmp_path / "AGENTS.md").write_text("", encoding="utf-8")
    env = Env(environ={**GOOD_ENV.environ, "ORCH_NTFY_URL": "https://ntfy.sh/topic-abc"})
    names = _by_name(run_checks(tmp_path, FakeProbe(), env))
    assert names["notify ntfy"].status is Status.OK
    assert names["notify telegram"].status is Status.FAIL
    assert "ORCH_TELEGRAM_BOT_TOKEN" in names["notify telegram"].detail


def test_find_repo_root_walks_up(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)
    assert find_repo_root(nested) == tmp_path.resolve()


def test_find_repo_root_falls_back_to_start(tmp_path: Path) -> None:
    assert find_repo_root(tmp_path) == tmp_path.resolve()


# --------------------------------------------------------------------------- real git + CLI


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_cli_config_check_against_real_git_repo(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git(
        "-c",
        "user.email=t@example.com",
        "-c",
        "user.name=t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "init",
    )
    (repo / ".gitignore").write_text(".orch/\n.env\n", encoding="utf-8")
    (repo / ".env").write_text("OPENAI_API_KEY=sk-dotenv-value-not-printed\n", encoding="utf-8")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-env-value-not-printed")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    result = CliRunner().invoke(app, ["config", "check", "--repo", str(repo)])
    output = result.output
    assert "[ok]   git repo" in output
    assert "[ok]   base branch" in output
    assert "[ok]   .env" in output
    assert "OPENAI_API_KEY     set (from .env)" in output or "set (from .env)" in output
    assert "not-printed" not in output
    # claude/gh/npm may or may not exist on the machine running the tests,
    # so only the exit code's consistency with the output is asserted.
    assert (result.exit_code == 1) == ("[FAIL]" in output)


def test_cli_config_check_fails_without_config(tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["config", "check", "--repo", str(tmp_path)])
    assert result.exit_code == 1
    assert "orch init" in result.output
    assert "Config check failed." in result.output

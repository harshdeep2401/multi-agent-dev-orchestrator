from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest
from typer.testing import CliRunner

from orch.checks import CheckResult, ProbeResult, Status, find_repo_root, has_failures, run_checks
from orch.cli import app
from orch.config import CONFIG_FILENAME
from orch.env import Env

from .conftest import git, needs_git

NO_KEYS = Env(environ={})
CLAUDE_OK = '{"loggedIn": true, "authMethod": "claude.ai", "apiProvider": "firstParty"}'


class FakeProbe:
    """Pretends git, gh, claude, codex and the configured commands all exist and succeed."""

    def __init__(self) -> None:
        self.programs: dict[str, str | None] = {
            "git": "/usr/bin/git",
            "gh": "/usr/bin/gh",
            "claude": "/usr/bin/claude",
            "codex": "/usr/bin/codex",
            "npm": "/usr/bin/npm",
            "python": "/usr/bin/python",
        }
        # Keyed by argv[1:] joined with spaces; anything not listed returns 0 / "".
        self.responses: dict[str, ProbeResult] = {
            "rev-parse --is-inside-work-tree": ProbeResult(0, "true"),
            "--version": ProbeResult(0, "1.2.3"),
            "auth status": ProbeResult(0, CLAUDE_OK),
            "login status": ProbeResult(0, "Logged in using ChatGPT"),
            "ls-files --error-unmatch .env": ProbeResult(1, ""),
        }
        self.calls: list[list[str]] = []

    def which(self, program: str) -> str | None:
        return self.programs.get(program)

    def run(self, argv: Sequence[str], cwd: Path) -> ProbeResult:
        self.calls.append(list(argv))
        key = " ".join(argv[1:])
        if argv[0].endswith("gh") and key == "auth status":
            return self.responses.get("gh auth status", ProbeResult(0, "Logged in"))
        return self.responses.get(key, ProbeResult(0, ""))


@pytest.fixture
def repo(tmp_path: Path, full_config_text: str) -> Path:
    (tmp_path / CONFIG_FILENAME).write_text(full_config_text, encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("# rules\n", encoding="utf-8")
    return tmp_path


def _by_name(results: list[CheckResult]) -> dict[str, CheckResult]:
    return {r.name: r for r in results}


def _write(repo: Path, config: str) -> Path:
    (repo / CONFIG_FILENAME).write_text(config, encoding="utf-8")
    (repo / "AGENTS.md").write_text("", encoding="utf-8")
    return repo


def test_all_good(repo: Path) -> None:
    results = run_checks(repo, FakeProbe(), NO_KEYS)
    assert not has_failures(results), results
    assert all(r.status is Status.OK for r in results), results
    names = _by_name(results)
    for expected in [
        CONFIG_FILENAME,
        "git repo",
        "base branch",
        "instructions",
        "claude CLI",
        "codex CLI",
        "gh CLI",
        "API keys",
        "command install",
        "command build",
        "notify console",
        "worktrees",
    ]:
        assert expected in names, expected
    assert "subscription" in names["claude CLI"].detail
    assert "ChatGPT" in names["codex CLI"].detail
    assert names["worktrees"].detail.endswith("-orch-worktrees")


def test_invalid_config_stops_early(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text("project_name: x\n", encoding="utf-8")
    probe = FakeProbe()
    results = run_checks(tmp_path, probe, NO_KEYS)
    assert [r.status for r in results] == [Status.FAIL]
    assert "commands" in results[0].detail
    assert probe.calls == []


def test_missing_config(tmp_path: Path) -> None:
    results = run_checks(tmp_path, FakeProbe(), NO_KEYS)
    assert results[0].status is Status.FAIL
    assert "orch init" in results[0].detail


def test_only_backends_in_use_are_checked(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "project_name: x\ncommands: {test: python -m pytest}\n"
        "models:\n  reviewer: {backend: claude_code, model: m}\n",
    )
    probe = FakeProbe()
    probe.programs["codex"] = None
    names = _by_name(run_checks(tmp_path, probe, NO_KEYS))
    assert "codex CLI" not in names
    assert names["claude CLI"].status is Status.OK


@pytest.mark.parametrize("cli", ["claude", "codex", "gh", "git"])
def test_missing_cli(repo: Path, cli: str) -> None:
    probe = FakeProbe()
    probe.programs[cli] = None
    results = run_checks(repo, probe, NO_KEYS)
    assert has_failures(results)
    assert any(r.status is Status.FAIL and "not found on PATH" in r.detail for r in results)


def test_windows_binary_seen_from_wsl_fails(repo: Path) -> None:
    probe = FakeProbe()
    probe.programs["codex"] = "/mnt/c/nvm4w/nodejs/codex"
    names = _by_name(run_checks(repo, probe, NO_KEYS))
    assert names["codex CLI"].status is Status.FAIL
    assert "Windows copy" in names["codex CLI"].detail
    assert ["/mnt/c/nvm4w/nodejs/codex", "--version"] not in probe.calls


def test_mnt_path_that_is_not_a_drive_is_fine(repo: Path) -> None:
    probe = FakeProbe()
    probe.programs["codex"] = "/mnt/data/bin/codex"
    names = _by_name(run_checks(repo, probe, NO_KEYS))
    assert names["codex CLI"].status is Status.OK


def test_claude_not_logged_in(repo: Path) -> None:
    probe = FakeProbe()
    probe.responses["auth status"] = ProbeResult(1, '{"loggedIn": false}')
    names = _by_name(run_checks(repo, probe, NO_KEYS))
    assert names["claude CLI"].status is Status.FAIL
    assert "/login" in names["claude CLI"].detail


def test_claude_garbage_auth_output(repo: Path) -> None:
    probe = FakeProbe()
    probe.responses["auth status"] = ProbeResult(0, "not json")
    names = _by_name(run_checks(repo, probe, NO_KEYS))
    assert names["claude CLI"].status is Status.FAIL


def test_claude_logged_in_with_api_key_warns(repo: Path) -> None:
    probe = FakeProbe()
    probe.responses["auth status"] = ProbeResult(0, '{"loggedIn": true, "authMethod": "apiKey"}')
    names = _by_name(run_checks(repo, probe, NO_KEYS))
    assert names["claude CLI"].status is Status.WARN


def test_codex_not_logged_in(repo: Path) -> None:
    probe = FakeProbe()
    probe.responses["login status"] = ProbeResult(1, "Not logged in")
    names = _by_name(run_checks(repo, probe, NO_KEYS))
    assert names["codex CLI"].status is Status.FAIL
    assert "codex login" in names["codex CLI"].detail


def test_codex_logged_in_with_api_key_warns(repo: Path) -> None:
    probe = FakeProbe()
    probe.responses["login status"] = ProbeResult(0, "Logged in using an API key - sk-...")
    names = _by_name(run_checks(repo, probe, NO_KEYS))
    assert names["codex CLI"].status is Status.WARN


def test_cli_version_failure(repo: Path) -> None:
    probe = FakeProbe()
    probe.responses["--version"] = ProbeResult(1, "boom")
    names = _by_name(run_checks(repo, probe, NO_KEYS))
    assert names["claude CLI"].status is Status.FAIL


def test_api_keys_present_warn_without_printing_values(repo: Path) -> None:
    env = Env(
        environ={"ANTHROPIC_API_KEY": "sk-ant-secretvalue123"},
        dotenv={"OPENAI_API_KEY": "sk-othersecret456"},
    )
    results = run_checks(repo, FakeProbe(), env)
    names = _by_name(results)
    assert names["API keys"].status is Status.WARN
    assert "ANTHROPIC_API_KEY (in environment)" in names["API keys"].detail
    assert "OPENAI_API_KEY (in .env)" in names["API keys"].detail
    assert all("secret" not in r.detail for r in results)
    assert not has_failures(results)


def test_gh_not_authenticated(repo: Path) -> None:
    probe = FakeProbe()
    probe.responses["gh auth status"] = ProbeResult(1, "not logged in")
    names = _by_name(run_checks(repo, probe, NO_KEYS))
    assert names["gh CLI"].status is Status.FAIL
    assert "gh auth login" in names["gh CLI"].detail


def test_missing_command_executable(repo: Path) -> None:
    probe = FakeProbe()
    probe.programs["npm"] = None
    names = _by_name(run_checks(repo, probe, NO_KEYS))
    assert names["command install"].status is Status.FAIL
    assert "'npm' not found on PATH" in names["command install"].detail


def test_repo_relative_command_path(tmp_path: Path) -> None:
    _write(tmp_path, "project_name: x\ncommands:\n  test: ./gradlew test\n  lint: ./missing.sh\n")
    (tmp_path / "gradlew").write_text("", encoding="utf-8")
    names = _by_name(run_checks(tmp_path, FakeProbe(), NO_KEYS))
    assert names["command test"].status is Status.OK
    assert names["command lint"].status is Status.FAIL
    assert "in the repo" in names["command lint"].detail


def test_not_a_git_repo(repo: Path) -> None:
    probe = FakeProbe()
    probe.responses["rev-parse --is-inside-work-tree"] = ProbeResult(128, "fatal")
    names = _by_name(run_checks(repo, probe, NO_KEYS))
    assert names["git repo"].status is Status.FAIL
    assert "base branch" not in names


def test_base_branch_only_on_remote_warns(repo: Path) -> None:
    probe = FakeProbe()
    probe.responses["rev-parse --verify --quiet refs/heads/main"] = ProbeResult(1, "")
    names = _by_name(run_checks(repo, probe, NO_KEYS))
    assert names["base branch"].status is Status.WARN


def test_base_branch_missing_fails(repo: Path) -> None:
    probe = FakeProbe()
    probe.responses["rev-parse --verify --quiet refs/heads/main"] = ProbeResult(1, "")
    probe.responses["rev-parse --verify --quiet refs/remotes/origin/main"] = ProbeResult(1, "")
    names = _by_name(run_checks(repo, probe, NO_KEYS))
    assert names["base branch"].status is Status.FAIL


def test_missing_instructions_file(repo: Path) -> None:
    (repo / "AGENTS.md").unlink()
    names = _by_name(run_checks(repo, FakeProbe(), NO_KEYS))
    assert names["instructions"].status is Status.FAIL


def test_orch_dir_not_ignored_warns(repo: Path) -> None:
    probe = FakeProbe()
    probe.responses["check-ignore -q .orch/runs"] = ProbeResult(1, "")
    names = _by_name(run_checks(repo, probe, NO_KEYS))
    assert names[".gitignore"].status is Status.WARN


def test_tracked_dotenv_fails(repo: Path) -> None:
    (repo / ".env").write_text("X=1\n", encoding="utf-8")
    probe = FakeProbe()
    probe.responses["ls-files --error-unmatch .env"] = ProbeResult(0, ".env")
    names = _by_name(run_checks(repo, probe, NO_KEYS))
    assert names[".env"].status is Status.FAIL


def test_unignored_dotenv_warns(repo: Path) -> None:
    (repo / ".env").write_text("X=1\n", encoding="utf-8")
    probe = FakeProbe()
    probe.responses["check-ignore -q .env"] = ProbeResult(1, "")
    names = _by_name(run_checks(repo, probe, NO_KEYS))
    assert names[".env"].status is Status.WARN


def test_notification_channel_env_vars(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "project_name: x\ncommands: {test: python -m pytest}\n"
        "notifications: {method: [console, ntfy, telegram]}\n",
    )
    env = Env(environ={"ORCH_NTFY_URL": "https://ntfy.sh/topic-abc"})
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


@needs_git
def test_cli_config_check_against_real_git_repo(
    git_repo: Path, full_config_text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(git_repo, full_config_text)
    git(git_repo, "add", "--all")
    git(git_repo, "commit", "--quiet", "-m", "add config")
    (git_repo / ".gitignore").write_text(".orch/\n.env\n", encoding="utf-8")
    (git_repo / ".env").write_text("OPENAI_API_KEY=sk-dotenv-value-not-printed\n", encoding="utf-8")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    result = CliRunner().invoke(app, ["config", "check", "--repo", str(git_repo)])
    output = result.output
    assert "[ok]   git repo" in output
    assert "[ok]   base branch" in output
    assert "[ok]   .env" in output
    assert "OPENAI_API_KEY (in .env)" in output
    assert "not-printed" not in output
    # claude/codex/gh/npm may or may not exist where the tests run, so only check that
    # the exit code agrees with the output.
    assert (result.exit_code == 1) == ("[FAIL]" in output)


def test_cli_config_check_fails_without_config(tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["config", "check", "--repo", str(tmp_path)])
    assert result.exit_code == 1
    assert "orch init" in result.output
    assert "Config check failed." in result.output

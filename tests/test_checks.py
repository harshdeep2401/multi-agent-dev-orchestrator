from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from typer.testing import CliRunner

from orch.checks import (
    CheckResult,
    OsKind,
    ProbeResult,
    Status,
    find_git_bash,
    find_repo_root,
    has_failures,
    run_checks,
)
from orch.cli import app
from orch.config import CONFIG_FILENAME
from orch.env import Env
from orch.user_config import UserConfig, parse_user_config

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
        # Environment of each `claude auth status`, and answers per CLAUDE_CONFIG_DIR.
        self.login_envs: list[dict[str, str]] = []
        self.account_logins: dict[str, ProbeResult] = {}
        self.kind: OsKind = "linux"
        self.environ: dict[str, str] = {}
        self.files: set[str] = set()
        self.long_paths: bool | None = True
        self.exclusions: list[str] | None = []

    def which(self, program: str) -> str | None:
        return self.programs.get(program)

    def os_kind(self) -> OsKind:
        return self.kind

    def env(self, name: str) -> str | None:
        return self.environ.get(name)

    def is_file(self, path: str) -> bool:
        return path in self.files

    def long_paths_enabled(self) -> bool | None:
        return self.long_paths

    def defender_exclusions(self) -> list[str] | None:
        return self.exclusions

    def run(
        self, argv: Sequence[str], cwd: Path, env: Mapping[str, str] | None = None
    ) -> ProbeResult:
        self.calls.append(list(argv))
        key = " ".join(argv[1:])
        if key == "auth status" and argv[0].endswith("claude"):
            self.login_envs.append(dict(env or {}))
            folder = (env or {}).get("CLAUDE_CONFIG_DIR")
            if folder in self.account_logins:
                return self.account_logins[folder]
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
        "command fast-1",
        "command full-1",
        "notify console",
        "worktrees",
    ]:
        assert expected in names, expected
    assert "subscription" in names["claude CLI"].detail
    assert "ChatGPT" in names["codex CLI"].detail
    assert names["worktrees"].detail.endswith(str(Path("orch-worktrees") / repo.name))


def test_invalid_config_stops_early(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text("project_name: x\n", encoding="utf-8")
    probe = FakeProbe()
    results = run_checks(tmp_path, probe, NO_KEYS)
    assert [r.status for r in results] == [Status.FAIL]
    assert "tests" in results[0].detail
    assert probe.calls == []


def test_missing_config(tmp_path: Path) -> None:
    results = run_checks(tmp_path, FakeProbe(), NO_KEYS)
    assert results[0].status is Status.FAIL
    assert "orch init" in results[0].detail


def test_only_backends_in_use_are_checked(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "project_name: x\ntests: {fast: {commands: [python -m pytest]}}\n"
        "roles:\n  reviewer: {backend: claude_code, model: m}\n",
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
    probe.kind = "wsl"
    probe.programs["codex"] = "/mnt/c/nvm4w/nodejs/codex"
    names = _by_name(run_checks(repo, probe, NO_KEYS))
    assert names["codex CLI"].status is Status.FAIL
    assert "Windows copy" in names["codex CLI"].detail
    assert ["/mnt/c/nvm4w/nodejs/codex", "--version"] not in probe.calls


def test_mnt_drive_path_is_fine_outside_wsl(repo: Path) -> None:
    probe = FakeProbe()  # plain Linux: /mnt/c is just a folder, not a Windows drive
    probe.programs["codex"] = "/mnt/c/tools/codex"
    names = _by_name(run_checks(repo, probe, NO_KEYS))
    assert names["codex CLI"].status is Status.OK


def test_mnt_path_that_is_not_a_drive_is_fine(repo: Path) -> None:
    probe = FakeProbe()
    probe.kind = "wsl"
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
    assert names["command fast-1"].status is Status.FAIL
    assert "'npm' not found on PATH" in names["command fast-1"].detail


def test_repo_relative_command_path(tmp_path: Path) -> None:
    _write(tmp_path, "project_name: x\ntests: {fast: {commands: [./gradlew test, ./missing.sh]}}\n")
    (tmp_path / "gradlew").write_text("", encoding="utf-8")
    names = _by_name(run_checks(tmp_path, FakeProbe(), NO_KEYS))
    assert names["command fast-1"].status is Status.OK
    assert names["command fast-2"].status is Status.FAIL
    assert "in the repo" in names["command fast-2"].detail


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


def test_notification_channel_env_vars(repo: Path) -> None:
    user = parse_user_config("telegram: {allowed_user_id: 1}\nntfy: {topic_env: MY_TOPIC}\n")
    env = Env(environ={"MY_TOPIC": "t"}, dotenv={"ORCH_TELEGRAM_TOKEN": "from-repo-dotenv"})
    names = _by_name(run_checks(repo, FakeProbe(), env, user))
    assert names["notify ntfy"].status is Status.OK
    # A target repo's .env is not where orch's own secrets come from.
    assert names["notify telegram"].status is Status.FAIL
    assert "ORCH_TELEGRAM_TOKEN" in names["notify telegram"].detail


# --------------------------------------------------------------------------- accounts


def _login(org: str, folder: Path, method: str = "claude.ai") -> ProbeResult:
    info = {
        "loggedIn": True,
        "authMethod": method,
        "orgId": org,
        "email": f"{org}@example.test",
        "configDirectory": str(folder),
    }
    return ProbeResult(0, json.dumps(info))


def _two_accounts(tmp_path: Path) -> tuple[UserConfig, Path, Path]:
    home, work = tmp_path / "claude-home", tmp_path / "claude-work"
    home.mkdir()
    work.mkdir()
    user = UserConfig.model_validate(
        {
            "accounts": {
                "claude-home": {"backend": "claude_code", "config_dir": str(home)},
                "claude-work": {"backend": "claude_code", "config_dir": str(work)},
            }
        }
    )
    return user, home, work


def _account_repo(repo: Path, account: str = "claude-work") -> Path:
    return _write(
        repo,
        "project_name: x\ntests: {fast: {commands: [python -m pytest]}}\nroles:\n"
        f"  planner: {{backend: claude_code, model: opus, account: {account}}}\n"
        f"  coder: {{backend: claude_code, model: sonnet, account: {account}}}\n"
        f"  reviewer: {{backend: claude_code, model: opus, account: {account}}}\n",
    )


def test_each_account_is_checked_in_its_own_config_dir(repo: Path, tmp_path: Path) -> None:
    user, home, work = _two_accounts(tmp_path)
    probe = FakeProbe()
    probe.account_logins = {str(home): _login("a", home), str(work): _login("b", work)}
    env = Env(environ={"CLAUDE_CONFIG_DIR": "/elsewhere", "ANTHROPIC_AUTH_TOKEN": "tok"})
    names = _by_name(run_checks(_account_repo(repo), probe, env, user))
    assert names["account claude-home"].status is Status.OK
    assert names["account claude-work"].status is Status.OK
    assert [e["CLAUDE_CONFIG_DIR"] for e in probe.login_envs] == [str(home), str(work)]
    assert all("ANTHROPIC_AUTH_TOKEN" not in e for e in probe.login_envs)
    assert "ANTHROPIC_AUTH_TOKEN" in names["API keys"].detail
    assert "example.test" not in "".join(r.detail for r in names.values())


def test_logged_out_account_fails_only_if_used(repo: Path, tmp_path: Path) -> None:
    user, home, work = _two_accounts(tmp_path)
    probe = FakeProbe()
    logged_out = ProbeResult(1, '{"loggedIn": false}')
    probe.account_logins = {str(home): logged_out, str(work): logged_out}
    names = _by_name(run_checks(_account_repo(repo), probe, NO_KEYS, user))
    assert names["account claude-work"].status is Status.FAIL
    assert "/login" in names["account claude-work"].detail
    assert names["account claude-home"].status is Status.WARN


def test_account_folder_missing(repo: Path, tmp_path: Path) -> None:
    user, home, work = _two_accounts(tmp_path)
    work.rmdir()
    probe = FakeProbe()
    probe.account_logins = {str(home): _login("a", home)}
    names = _by_name(run_checks(_account_repo(repo), probe, NO_KEYS, user))
    assert names["account claude-work"].status is Status.FAIL
    assert names["roles"].status is Status.FAIL
    assert not work.exists()  # claude is never started on a folder that isn't there


def test_config_dir_not_honoured_fails(repo: Path, tmp_path: Path) -> None:
    user, home, work = _two_accounts(tmp_path)
    probe = FakeProbe()
    probe.account_logins = {str(home): _login("a", home), str(work): _login("a", home)}
    names = _by_name(run_checks(_account_repo(repo), probe, NO_KEYS, user))
    assert names["account claude-work"].status is Status.FAIL
    assert "instead of" in names["account claude-work"].detail


def test_two_accounts_with_one_login_warn(repo: Path, tmp_path: Path) -> None:
    user, home, work = _two_accounts(tmp_path)
    probe = FakeProbe()
    probe.account_logins = {str(home): _login("a", home), str(work): _login("a", work)}
    names = _by_name(run_checks(_account_repo(repo), probe, NO_KEYS, user))
    assert names["account claude-work"].status is Status.WARN
    assert "same login as account claude-home" in names["account claude-work"].detail


def test_unknown_account_in_repo_config_fails(repo: Path) -> None:
    names = _by_name(run_checks(_account_repo(repo, "nope"), FakeProbe(), NO_KEYS))
    assert names["roles"].status is Status.FAIL
    assert "unknown account 'nope'" in names["roles"].detail


def test_invalid_user_config_fails(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = tmp_path / "user.yaml"
    bad.write_text("acounts: {}\n", encoding="utf-8")
    monkeypatch.setenv("ORCH_CONFIG", str(bad))
    names = _by_name(run_checks(repo, FakeProbe(), NO_KEYS))
    assert names["user config"].status is Status.FAIL
    assert "acounts" in names["user config"].detail


def test_missing_repo_path_warns(repo: Path, tmp_path: Path) -> None:
    user = UserConfig.model_validate({"repos": {"gone": {"path": str(tmp_path / "gone")}}})
    names = _by_name(run_checks(repo, FakeProbe(), NO_KEYS, user))
    assert names["repo gone"].status is Status.WARN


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


# --------------------------------------------------------------------------- Windows checks

GIT_EXE = r"C:\Program Files\Git\cmd\git.exe"
GIT_BASH = r"C:\Program Files\Git\bin\bash.exe"


def _windows_probe() -> FakeProbe:
    probe = FakeProbe()
    probe.kind = "windows"
    probe.programs["git"] = GIT_EXE
    probe.files.add(GIT_BASH)
    probe.exclusions = [r"D:\\"]
    return probe


@pytest.mark.parametrize(
    ("git_exe", "bash"),
    [
        (GIT_EXE, GIT_BASH),
        (r"C:\Program Files\Git\bin\git.exe", GIT_BASH),
        (r"C:\Program Files\Git\mingw64\bin\git.exe", GIT_BASH),
        (r"C:\Program Files\Git\ucrt64\bin\git.EXE", GIT_BASH),
    ],
)
def test_find_git_bash_next_to_git(git_exe: str, bash: str) -> None:
    assert find_git_bash(git_exe) == bash


def test_windows_checks_only_run_on_windows(repo: Path) -> None:
    names = _by_name(run_checks(repo, FakeProbe(), NO_KEYS))
    assert not {"Git Bash", "long paths", "Defender"} & set(names)


def test_windows_all_good(repo: Path) -> None:
    probe = _windows_probe()
    probe.exclusions = [str(Path.home().resolve())]  # default worktrees root is under it
    names = _by_name(run_checks(repo, probe, NO_KEYS))
    assert names["Git Bash"].status is Status.OK
    assert names["Git Bash"].detail == GIT_BASH
    assert names["long paths"].status is Status.OK
    assert names["Defender"].status is Status.OK, names["Defender"]


def test_git_bash_from_env_var(repo: Path) -> None:
    probe = _windows_probe()
    probe.environ["CLAUDE_CODE_GIT_BASH_PATH"] = r"D:\tools\bash.exe"
    probe.files.add(r"D:\tools\bash.exe")
    result = _by_name(run_checks(repo, probe, NO_KEYS))["Git Bash"]
    assert result.status is Status.OK
    assert "CLAUDE_CODE_GIT_BASH_PATH" in result.detail


def test_git_bash_env_var_pointing_nowhere_fails(repo: Path) -> None:
    probe = _windows_probe()
    probe.environ["CLAUDE_CODE_GIT_BASH_PATH"] = r"D:\nope\bash.exe"
    result = _by_name(run_checks(repo, probe, NO_KEYS))["Git Bash"]
    assert result.status is Status.FAIL


def test_missing_git_bash_is_a_warning(repo: Path) -> None:
    probe = _windows_probe()
    probe.files.clear()
    result = _by_name(run_checks(repo, probe, NO_KEYS))["Git Bash"]
    assert result.status is Status.WARN
    assert "PowerShell" in result.detail


@pytest.mark.parametrize("state", [False, None])
def test_long_paths_off_or_unknown_warns(repo: Path, state: bool | None) -> None:
    probe = _windows_probe()
    probe.long_paths = state
    result = _by_name(run_checks(repo, probe, NO_KEYS))["long paths"]
    assert result.status is Status.WARN
    assert "LongPathsEnabled" in result.detail


def test_defender_unreadable_warns_with_instruction(repo: Path) -> None:
    probe = _windows_probe()
    probe.exclusions = None
    result = _by_name(run_checks(repo, probe, NO_KEYS))["Defender"]
    assert result.status is Status.WARN
    assert "Add-MpPreference -ExclusionPath" in result.detail


def test_defender_scanning_worktrees_warns(repo: Path) -> None:
    probe = _windows_probe()
    probe.exclusions = [r"Z:\\elsewhere"]
    result = _by_name(run_checks(repo, probe, NO_KEYS))["Defender"]
    assert result.status is Status.WARN
    assert "is scanned" in result.detail


def test_windows_warnings_do_not_fail_the_check(repo: Path) -> None:
    probe = _windows_probe()
    probe.files.clear()
    probe.long_paths = False
    probe.exclusions = None
    assert not has_failures(run_checks(repo, probe, NO_KEYS))


def test_missing_test_secret_fails_without_printing_values(repo: Path) -> None:
    config = (repo / CONFIG_FILENAME).read_text(encoding="utf-8")
    _write(repo, config + "secrets_for_tests: [DATABASE_URL, API_TOKEN]\n")
    (repo / ".env").write_text("DATABASE_URL=postgres://secret-value\n", encoding="utf-8")
    result = _by_name(run_checks(repo, FakeProbe(), NO_KEYS))["test secrets"]
    assert result.status is Status.FAIL
    assert "API_TOKEN" in result.detail
    assert "secret-value" not in result.detail


@pytest.mark.parametrize(("value", "status"), [("long-enough", Status.OK), ("abc", Status.WARN)])
def test_test_secret_present(repo: Path, value: str, status: Status) -> None:
    config = (repo / CONFIG_FILENAME).read_text(encoding="utf-8")
    _write(repo, config + "secrets_for_tests: [API_TOKEN]\n")
    (repo / ".env").write_text(f"API_TOKEN={value}\n", encoding="utf-8")
    result = _by_name(run_checks(repo, FakeProbe(), NO_KEYS))["test secrets"]
    assert result.status is status
    assert value not in result.detail

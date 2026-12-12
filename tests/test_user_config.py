from __future__ import annotations

import sys
from pathlib import Path

import pytest

from orch.accounts import resolve_accounts
from orch.config import ConfigError, parse_config
from orch.env import child_environ
from orch.user_config import (
    UserConfig,
    load_user_config,
    parse_user_config,
    user_config_path,
    user_state_dir,
)


def _accounts(tmp_path: Path, **backends: str) -> UserConfig:
    entries = {}
    for name, backend in backends.items():
        (tmp_path / name).mkdir()
        entries[name] = {"backend": backend, "config_dir": str(tmp_path / name)}
    return UserConfig.model_validate({"accounts": entries})


def test_spec_example_parses(tmp_path: Path) -> None:
    base = tmp_path.as_posix()
    user = parse_user_config(
        f"""
accounts:
  claude-personal: {{ backend: claude_code, config_dir: "{base}/.claude-personal" }}
  claude-work:     {{ backend: claude_code, config_dir: "{base}/.claude-work" }}
  chatgpt:         {{ backend: codex,       config_dir: "{base}/.codex" }}
repos:
  my-app: {{ path: "{base}/my-app" }}
worktrees_root: "{base}/wt"
concurrency: {{ max_runs_per_claude_account: 1, max_runs_per_repo: 1, max_runs_total: 2 }}
telegram: {{ token_env: ORCH_TELEGRAM_TOKEN, allowed_user_id: 123456789 }}
ntfy: {{ topic_env: ORCH_NTFY_TOPIC }}
usage_limit: {{ retry_interval_minutes: 30 }}
retention: {{ keep_finished_runs_days: 30 }}
"""
    )
    assert list(user.accounts) == ["claude-personal", "claude-work", "chatgpt"]
    assert user.telegram is not None and user.telegram.allowed_user_id == 123456789
    assert user.worktrees_dir(tmp_path / "proj") == tmp_path / "wt" / "proj"


def test_empty_file_means_defaults() -> None:
    user = parse_user_config("")
    assert user.accounts == {}
    assert user.concurrency.max_runs_total == 2
    assert user.telegram is None
    assert user.worktrees_dir(Path("x") / "proj") == Path.home() / "orch-worktrees" / "proj"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("acounts: {}", "acounts"),
        ("accounts: {a: {backend: claude_code}}", "config_dir"),
        ("accounts: {a: {backend: claude_code, config_dir: relative/dir}}", "absolute"),
        ("accounts: {'bad name': {backend: claude_code, config_dir: ~/a}}", "letters"),
        ("accounts: {default-x: {backend: claude_code, config_dir: ~/a}}", "reserved"),
        (
            "accounts: {a: {backend: claude_code, config_dir: ~/a},"
            " A: {backend: claude_code, config_dir: ~/b}}",
            "only in case",
        ),
        (
            "accounts: {a: {backend: claude_code, config_dir: ~/a},"
            " b: {backend: claude_code, config_dir: ~/a/}}",
            "same config_dir",
        ),
        ("worktrees_root: ../wt", "absolute"),
        ("telegram: {}", "allowed_user_id"),
        ("concurrency: {max_runs_total: 0}", "max_runs_total"),
        ("accounts: {}\naccounts: {}", "duplicate key"),
    ],
)
def test_invalid_user_config(text: str, expected: str) -> None:
    with pytest.raises(ConfigError, match=expected):
        parse_user_config(text + "\n")


def test_config_and_state_locations(tmp_path: Path) -> None:
    env = {
        "APPDATA": str(tmp_path / "roaming"),
        "LOCALAPPDATA": str(tmp_path / "local"),
        "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
    }
    windows = sys.platform == "win32"
    config_base = tmp_path / ("roaming" if windows else "cfg")
    assert user_config_path(env) == config_base / "orch" / "config.yaml"
    assert user_state_dir(env) == tmp_path / ("local" if windows else "state") / "orch"
    assert user_config_path({**env, "ORCH_CONFIG": "other.yaml"}) == Path("other.yaml")


def test_load_user_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert load_user_config() == UserConfig()  # no file in the (isolated) default location
    path = tmp_path / "config.yaml"
    path.write_bytes(b"\xef\xbb\xbfusage_limit: {retry_interval_minutes: 5}\n")  # Notepad BOM
    monkeypatch.setenv("ORCH_CONFIG", str(path))
    assert load_user_config().usage_limit.retry_interval_minutes == 5
    path.unlink()
    with pytest.raises(ConfigError, match="does not exist"):
        load_user_config()


def test_resolve_accounts(tmp_path: Path) -> None:
    user = _accounts(tmp_path, work="claude_code")
    config = parse_config(
        "project_name: x\ntests: {fast: {commands: [t]}}\n"
        "roles: {planner: {backend: claude_code, model: opus, account: work}}\n"
    )
    resolved = resolve_accounts(config, user)
    assert resolved["planner"].name == "work"
    assert resolved["planner"].config_dir == str(tmp_path / "work")
    assert resolved["coder"].name == "default-claude_code"
    assert resolved["reviewer"].name == "default-claude_code"
    assert resolved["reviewer"].config_dir is None


def test_resolve_lists_every_problem(tmp_path: Path) -> None:
    user = _accounts(tmp_path, gpt="codex", work="claude_code")
    config = parse_config(
        "project_name: x\ntests: {fast: {commands: [t]}}\nroles:\n"
        "  planner: {backend: claude_code, model: m, account: missing}\n"
        "  coder: {backend: claude_code, model: m, account: gpt}\n"
        "  reviewer: {backend: codex, model: m, account: gpt}\n"
    )
    with pytest.raises(ConfigError) as info:
        resolve_accounts(config, user)
    message = str(info.value)
    assert "roles.planner.account: unknown account 'missing'" in message
    assert "is a codex account" in message
    assert "aren't supported yet" in message


def test_scrubbing_ignores_case_on_windows() -> None:
    env = child_environ(["orch_token"], base={"ORCH_TOKEN": "x", "PATH": "p"})
    assert ("ORCH_TOKEN" in env) == (sys.platform != "win32")

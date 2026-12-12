"""The user-level ``config.yaml``: accounts and other machine-specific settings (spec §4.1).

It never lives in a repo. A missing file means "all defaults": every role then uses its CLI's
default login.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated

from pydantic import AfterValidator, Field, ValidationError, field_validator, model_validator

from orch.config import (
    Backend,
    ConfigError,
    NonEmptyStr,
    StrictModel,
    format_validation_error,
    load_yaml_mapping,
)

# Overrides where the user config is read from.
CONFIG_PATH_ENV = "ORCH_CONFIG"
DEFAULT_TELEGRAM_TOKEN_ENV = "ORCH_TELEGRAM_TOKEN"  # noqa: S105 - env var name
DEFAULT_NTFY_TOPIC_ENV = "ORCH_NTFY_TOPIC"
# Ledger name of a role that names no account; configured accounts may not start with it.
DEFAULT_ACCOUNT_PREFIX = "default-"
# Account names become file names (the usage ledger), so keep them portable.
_ACCOUNT_NAME = r"^[A-Za-z0-9][A-Za-z0-9_-]*$"


def _absolute_path(value: str) -> str:
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError(f"must be an absolute path (or start with ~), got {value!r}")
    return str(path)


AbsolutePath = Annotated[NonEmptyStr, AfterValidator(_absolute_path)]


class AccountConfig(StrictModel):
    """One login of one CLI. ``config_dir`` is where that CLI keeps the login."""

    backend: Backend
    config_dir: AbsolutePath


class RepoEntry(StrictModel):
    path: AbsolutePath


class ConcurrencyConfig(StrictModel):
    max_runs_per_claude_account: int = Field(default=1, gt=0)
    max_runs_per_repo: int = Field(default=1, gt=0)
    max_runs_total: int = Field(default=2, gt=0)


class TelegramConfig(StrictModel):
    token_env: NonEmptyStr = DEFAULT_TELEGRAM_TOKEN_ENV
    # The only Telegram sender orch obeys.
    allowed_user_id: int


class NtfyConfig(StrictModel):
    topic_env: NonEmptyStr = DEFAULT_NTFY_TOPIC_ENV


class UsageLimitConfig(StrictModel):
    retry_interval_minutes: int = Field(default=30, gt=0)


class RetentionConfig(StrictModel):
    keep_finished_runs_days: int = Field(default=30, gt=0)


class UserConfig(StrictModel):
    accounts: dict[str, AccountConfig] = Field(default_factory=dict)
    # Short names used in Telegram commands.
    repos: dict[NonEmptyStr, RepoEntry] = Field(default_factory=dict)
    worktrees_root: AbsolutePath | None = None
    concurrency: ConcurrencyConfig = Field(default_factory=ConcurrencyConfig)
    telegram: TelegramConfig | None = None
    ntfy: NtfyConfig | None = None
    usage_limit: UsageLimitConfig = Field(default_factory=UsageLimitConfig)
    retention: RetentionConfig = Field(default_factory=RetentionConfig)

    @field_validator("accounts")
    @classmethod
    def _names(cls, value: dict[str, AccountConfig]) -> dict[str, AccountConfig]:
        import re

        seen: set[str] = set()
        for name in value:
            if not re.match(_ACCOUNT_NAME, name):
                raise ValueError(f"account name {name!r}: use letters, digits, '-' and '_'")
            if name.lower().startswith(DEFAULT_ACCOUNT_PREFIX):
                raise ValueError(f"account name {name!r}: {DEFAULT_ACCOUNT_PREFIX!r} is reserved")
            if name.lower() in seen:
                raise ValueError(f"account name {name!r} differs from another only in case")
            seen.add(name.lower())
        return value

    @model_validator(mode="after")
    def _one_account_per_dir(self) -> UserConfig:
        owners: dict[tuple[str, str], str] = {}
        for name, account in self.accounts.items():
            key = (account.backend, os.path.normcase(os.path.normpath(account.config_dir)))
            if key in owners:
                raise ValueError(
                    f"accounts {owners[key]!r} and {name!r} use the same config_dir; "
                    "one login is one account"
                )
            owners[key] = name
        return self

    def secret_env_vars(self) -> list[str]:
        """Env var names that may hold a notification secret, whether or not configured."""
        names = [DEFAULT_TELEGRAM_TOKEN_ENV, DEFAULT_NTFY_TOPIC_ENV]
        if self.telegram:
            names.append(self.telegram.token_env)
        if self.ntfy:
            names.append(self.ntfy.topic_env)
        return list(dict.fromkeys(names))

    def worktrees_base(self) -> Path:
        if self.worktrees_root is None:
            return Path.home() / "orch-worktrees"
        return Path(self.worktrees_root)

    def worktrees_dir(self, repo_root: Path) -> Path:
        """Where this repo's run worktrees go: ``<worktrees_root>/<repo>``."""
        return self.worktrees_base() / repo_root.name


def _base_dir(env: Mapping[str, str], windows_var: str, xdg_var: str, fallback: str) -> Path:
    value = env.get(windows_var if sys.platform == "win32" else xdg_var)
    if value:
        return Path(value) / "orch"
    if sys.platform == "win32":
        kind = "Roaming" if windows_var == "APPDATA" else "Local"
        return Path.home() / "AppData" / kind / "orch"
    return Path.home() / fallback / "orch"


def user_config_path(env: Mapping[str, str] | None = None) -> Path:
    """``%APPDATA%\\orch\\config.yaml``; elsewhere the XDG config dir. ``ORCH_CONFIG`` wins."""
    env = os.environ if env is None else env
    if override := env.get(CONFIG_PATH_ENV):
        return Path(override)
    return _base_dir(env, "APPDATA", "XDG_CONFIG_HOME", ".config") / "config.yaml"


def user_state_dir(env: Mapping[str, str] | None = None) -> Path:
    """Data shared by all runs (the usage ledger): ``%LOCALAPPDATA%\\orch`` or XDG state."""
    env = os.environ if env is None else env
    return _base_dir(env, "LOCALAPPDATA", "XDG_STATE_HOME", ".local/state")


def parse_user_config(text: str, source: str = "config.yaml") -> UserConfig:
    raw = load_yaml_mapping(text, source, allow_empty=True)
    try:
        return UserConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(format_validation_error(source, exc)) from exc


def load_user_config(path: Path | None = None) -> UserConfig:
    path = path or user_config_path()
    if not path.is_file():
        if os.environ.get(CONFIG_PATH_ENV):
            raise ConfigError(f"{CONFIG_PATH_ENV} points to {path}, which does not exist")
        return UserConfig()
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path}: cannot read file: {exc}") from exc
    return parse_user_config(text, source=str(path))

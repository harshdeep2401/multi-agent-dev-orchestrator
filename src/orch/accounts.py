"""Which login each role uses, and the environment its agent process gets."""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from orch.config import (
    API_KEY_ENV_VARS,
    AUTH_OVERRIDE_ENV_VARS,
    SESSION_ENV_VARS,
    ConfigError,
    OrchestratorConfig,
)
from orch.env import child_environ
from orch.user_config import DEFAULT_ACCOUNT_PREFIX, UserConfig

# The variable that points Claude Code at an account's login, settings and history
# (verified in its docs and against the real CLI, 2026-12-12).
CLAUDE_CONFIG_DIR_ENV = "CLAUDE_CONFIG_DIR"


@dataclass(frozen=True)
class Account:
    # Ledger name: the configured account, or "default-<backend>".
    name: str
    backend: str
    # None: leave the CLI's own default login alone.
    config_dir: str | None = None


def default_account(backend: str) -> Account:
    return Account(f"{DEFAULT_ACCOUNT_PREFIX}{backend}", backend)


def resolve_accounts(config: OrchestratorConfig, user: UserConfig) -> dict[str, Account]:
    """Role name -> account. Raises ConfigError listing every problem."""
    resolved: dict[str, Account] = {}
    problems: list[str] = []
    for role_name, role in config.roles.items():
        where = f"roles.{role_name}.account"
        if role.account is None:
            resolved[role_name] = default_account(role.backend)
            continue
        account = user.accounts.get(role.account)
        if account is None:
            known = ", ".join(user.accounts) or "none"
            problems.append(f"{where}: unknown account {role.account!r} (defined: {known})")
        elif account.backend != role.backend:
            problems.append(
                f"{where}: account {role.account!r} is a {account.backend} account, "
                f"but the role uses {role.backend}"
            )
        elif account.backend != "claude_code":
            problems.append(
                f"{where}: {account.backend} accounts aren't supported yet; remove `account` "
                "to use that CLI's default login"
            )
        elif not Path(account.config_dir).is_dir():
            problems.append(
                f"{where}: account {role.account!r} has no folder {account.config_dir} "
                "(log in first, see the README)"
            )
        else:
            resolved[role_name] = Account(role.account, account.backend, account.config_dir)
    if config.fallback_account is not None:
        other = user.accounts.get(config.fallback_account)
        if other is None or other.backend != "claude_code":
            problems.append(
                f"fallback_account: {config.fallback_account!r} is not a claude_code account "
                "of your user config"
            )
    if problems:
        raise ConfigError("\n".join(["account problem(s):", *(f"  - {p}" for p in problems)]))
    return resolved


def stripped_env_vars(user: UserConfig) -> list[str]:
    """Never passed to any child orch starts: they bill an API or are orch's own secrets."""
    return [*API_KEY_ENV_VARS, *AUTH_OVERRIDE_ENV_VARS, *SESSION_ENV_VARS, *user.secret_env_vars()]


def agent_environ(
    user: UserConfig,
    account: Account,
    base: Mapping[str, str] | None = None,
    *,
    also_remove: Iterable[str] = (),
) -> dict[str, str]:
    """Environment for one agent CLI.

    Removed: anything that would replace the subscription login or bill an API, links back to
    a parent Claude Code session, and notification secrets. A named account then sets its
    config folder.
    """
    extra: dict[str, str] = {}
    if account.config_dir is not None:
        extra[CLAUDE_CONFIG_DIR_ENV] = account.config_dir
    return child_environ(
        [*stripped_env_vars(user), *also_remove],
        base=os.environ if base is None else base,
        extra=extra,
    )

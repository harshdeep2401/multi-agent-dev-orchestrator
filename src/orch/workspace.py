"""What orch does to a run's worktree and test environment, with its guardrails.

Agents only have file tools. Everything else (test secrets, ports, deleting files, checking
what changed before a commit) is done here, in code.
"""

from __future__ import annotations

import socket
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from orch.accounts import stripped_env_vars
from orch.config import CONFIG_FILENAME, ConfigError, OrchestratorConfig
from orch.env import DOTENV_FILENAME, Env, child_environ
from orch.git_ops import Git
from orch.paths import normalize, protected_hits
from orch.repo_context import is_private_path, is_secret_path
from orch.user_config import UserConfig


def read_test_secrets(repo_root: Path, names: Iterable[str]) -> dict[str, str]:
    """``secrets_for_tests`` values, from the repo's main checkout ``.env`` and nowhere else.

    Raises ConfigError naming what is missing. Values are never printed.
    """
    dotenv = Env.load(repo_root, environ={}).dotenv
    found = {name: dotenv.get(name, "") for name in names}
    missing = [name for name, value in found.items() if not value]
    if missing:
        where = repo_root / DOTENV_FILENAME
        raise ConfigError(
            f"set {', '.join(missing)} in {where} (secrets_for_tests), then run again"
        )
    return found


def redaction_values(secrets: Mapping[str, str]) -> list[str]:
    """The secret values, plus each line of multi-line ones (keys, certificates)."""
    values = list(secrets.values())
    for value in secrets.values():
        if "\n" in value:
            values += [line.strip() for line in value.splitlines() if line.strip()]
    return values


def assign_ports(names: Iterable[str]) -> dict[str, int]:
    """A different free local port for every name."""
    ports: dict[str, int] = {}
    held: list[socket.socket] = []
    try:
        for name in names:
            sock = socket.socket()
            held.append(sock)
            sock.bind(("127.0.0.1", 0))
            ports[name] = sock.getsockname()[1]
    finally:
        for sock in held:
            sock.close()
    return ports


def command_environ(
    user: UserConfig,
    secrets: Mapping[str, str],
    ports: Mapping[str, int],
    base: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Environment for the repo's test commands: no API keys, plus this run's secrets and ports."""
    extra = {**secrets, **{name: str(port) for name, port in ports.items()}}
    return child_environ(stripped_env_vars(user), base=base, extra=extra)


def protected_changes(
    git: Git, since: str, config: OrchestratorConfig, allowed: Iterable[str] = ()
) -> dict[str, str]:
    """Changed path -> protected pattern, for everything that differs from ``since``.

    ``allowed`` are files or folders you let this run change.
    """
    hits = protected_hits(git.changed_files(since), config.effective_protected_paths)
    return {path: pattern for path, pattern in hits.items() if not is_allowed(path, allowed)}


def is_allowed(path: str, allowed: Iterable[str]) -> bool:
    wanted = path.casefold()
    return any(
        wanted == entry or wanted.startswith(f"{entry}/")
        for entry in (normalize(a.strip()).rstrip("/").casefold() for a in allowed)
        if entry
    )


def may_be_allowed(paths: Iterable[str], config: OrchestratorConfig, plan_file: str | None) -> bool:
    """orch's own config, the instructions file and the run's plan are never an agent's."""
    never = [CONFIG_FILENAME, config.instructions_file, *([plan_file] if plan_file else [])]
    fixed = {normalize(n).casefold() for n in never}
    for path in paths:
        wanted = normalize(path.strip()).rstrip("/").casefold()
        if wanted in fixed or any(n.startswith(f"{wanted}/") for n in fixed):
            return False
    return True


def files_containing(root: Path, paths: Iterable[str], values: Iterable[str]) -> list[str]:
    """Which of ``paths`` contain one of the secret ``values`` (so must not be committed)."""
    needles = [v.encode("utf-8") for v in values if len(v) >= 6]
    if not needles:
        return []
    found = []
    for path in paths:
        file = root / path
        if file.is_file() and not file.is_symlink():
            data = file.read_bytes()
            if any(needle in data for needle in needles):
                found.append(path)
    return found


@dataclass(frozen=True)
class Deletion:
    deleted: tuple[str, ...]
    # "path: why" for every request that was refused.
    refused: tuple[str, ...]


def delete_files(
    root: Path,
    requested: Iterable[str],
    config: OrchestratorConfig,
    allowed: Sequence[str] = (),
) -> Deletion:
    """Delete files the coder asked for (it has no delete tool). Refuses anything risky."""
    deleted: list[str] = []
    refused: list[str] = []
    base = root.resolve()
    for raw in requested:
        path = normalize(raw.strip())
        target = (base / path).resolve()
        if Path(raw.strip()).is_absolute() or not target.is_relative_to(base):
            refused.append(f"{raw}: outside the repository")
        elif target.is_dir():
            refused.append(f"{raw}: a folder, list its files instead")
        elif ".git" in (p.lower() for p in target.relative_to(base).parts):
            refused.append(f"{raw}: git's own files")
        elif is_secret_path(path):
            refused.append(f"{raw}: a secrets file")
        elif is_private_path(target.relative_to(base).as_posix()):
            refused.append(f"{raw}: in docs/private/")
        elif protected_hits(
            [target.relative_to(base).as_posix()], config.effective_protected_paths
        ) and not is_allowed(target.relative_to(base).as_posix(), allowed):
            refused.append(f"{raw}: protected")
        elif target.exists():
            target.unlink()
            deleted.append(path)
        # Already gone (a fix answer repeats the whole step's list): nothing to do.
    return Deletion(tuple(deleted), tuple(refused))

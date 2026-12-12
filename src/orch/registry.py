"""Which repos have runs, so a run can be found by its id from any folder or from your phone."""

from __future__ import annotations

import json
from pathlib import Path

from filelock import FileLock

from orch.state import RunState, RunStore, StateError
from orch.user_config import UserConfig, user_state_dir

LOCK_TIMEOUT_S = 30


def _file() -> Path:
    return user_state_dir() / "repos.json"


def _listed() -> list[str]:
    try:
        return [str(p) for p in json.loads(_file().read_text(encoding="utf-8"))]
    except (OSError, ValueError):
        return []


def remember(repo_root: Path) -> None:
    """Note a repo that has runs."""
    path = _file()
    path.parent.mkdir(parents=True, exist_ok=True)
    name = str(repo_root.resolve())
    with FileLock(f"{path}.lock", timeout=LOCK_TIMEOUT_S):
        known = _listed()
        if name not in known:
            path.write_text(json.dumps([*known, name], indent=2), encoding="utf-8")


def known_repos(user: UserConfig, here: Path | None = None) -> list[Path]:
    """The current repo, those in the user config, and every repo that has had a run."""
    names = [str(here)] if here else []
    names += [entry.path for entry in user.repos.values()]
    names += _listed()
    found = {Path(n).resolve(): None for n in names}
    return [repo for repo in found if RunStore(repo).root.is_dir()]


def find_run(wanted: str, user: UserConfig, here: Path | None = None) -> tuple[Path, RunState]:
    """A run by its id, or a part of it that only one run has. Raises StateError."""
    matches: list[tuple[Path, str]] = []
    for repo in known_repos(user, here):
        ids = RunStore(repo).list_ids()
        if wanted in ids:
            return repo, RunStore(repo).load(wanted)
        matches += [(repo, run_id) for run_id in ids if wanted and wanted in run_id]
    if len(matches) != 1:
        if not matches:
            raise StateError(f"no run {wanted!r}")
        shown = ", ".join(run_id for _, run_id in matches[:5])
        raise StateError(f"{wanted!r} matches {len(matches)} runs: {shown}")
    repo, run_id = matches[0]
    return repo, RunStore(repo).load(run_id)

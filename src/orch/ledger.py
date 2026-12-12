"""Usage ledger: one append-only JSONL file per account, shared by every run (spec §5.2)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from filelock import FileLock

from orch.user_config import user_state_dir

# A write is one short line; waiting longer than this means something is stuck.
LOCK_TIMEOUT_S = 30


class UsageLedger:
    def __init__(self, root: Path | None = None) -> None:
        self.root = root or user_state_dir() / "usage"

    def path(self, account: str) -> Path:
        return self.root / f"{account}.jsonl"

    def append(self, account: str, entry: Mapping[str, Any]) -> None:
        """Add one call. Locked, so parallel runs can't interleave their lines."""
        path = self.path(account)
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(dict(entry), ensure_ascii=False) + "\n"
        with (
            FileLock(f"{path}.lock", timeout=LOCK_TIMEOUT_S),
            path.open("a", encoding="utf-8", newline="\n") as f,
        ):
            f.write(line)

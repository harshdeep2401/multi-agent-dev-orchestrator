"""Which accounts are at their usage limit, shared by every orch process (spec §5.3).

One entry per limited account: nothing calls that account until ``until``. The entry stays after
that moment, until a call on the account succeeds, so a limit that is still there on the next
try isn't announced a second time.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from filelock import FileLock

from orch.state import atomic_write_json
from orch.user_config import user_state_dir

LOCK_TIMEOUT_S = 30


class UsageLimits:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or user_state_dir() / "limits.json"

    def _locked(self) -> FileLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return FileLock(f"{self.path}.lock", timeout=LOCK_TIMEOUT_S)

    def _read(self) -> dict[str, str]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return {str(k): str(v) for k, v in data.items()}
        except (OSError, ValueError, AttributeError):
            return {}  # at worst one call finds the limit again

    @contextmanager
    def _edit(self) -> Iterator[dict[str, str]]:
        with self._locked():
            data = self._read()
            before = dict(data)
            yield data
            if data != before:
                atomic_write_json(self.path, data)

    def paused(self, now: datetime) -> dict[str, datetime]:
        """Account -> when it may be tried again, for those still waiting."""
        found: dict[str, datetime] = {}
        with self._locked():
            data = self._read()
        for account, text in data.items():
            try:
                until = datetime.fromisoformat(text)
            except ValueError:
                continue
            if until > now:
                found[account] = until
        return found

    def record(self, account: str, until: datetime) -> bool:
        """Note a limit. True if it is news: the account wasn't known to be limited."""
        with self._edit() as data:
            news = account not in data
            data[account] = until.isoformat()
        return news

    def retry_now(self, account: str, now: datetime) -> None:
        """You asked to try again: stop holding calls back, without forgetting the limit."""
        with self._edit() as data:
            if account in data:
                data[account] = now.isoformat()

    def clear(self, account: str) -> bool:
        """A call on the account worked. True if it had been limited."""
        with self._edit() as data:
            return data.pop(account, None) is not None

"""One machine-wide lock for test tiers marked ``gpu: true``, shared by every run (spec §11.3)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from filelock import FileLock, Timeout

from orch.budget import BudgetExceededError
from orch.user_config import user_state_dir


def gpu_lock_path() -> Path:
    return user_state_dir() / "gpu.lock"


@contextmanager
def gpu_lock(
    timeout_s: float, echo: Callable[[str], None], path: Path | None = None
) -> Iterator[None]:
    """Hold the GPU lock, waiting at most ``timeout_s`` (the run's remaining time) for it."""
    path = path or gpu_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = FileLock(path)
    try:
        lock.acquire(blocking=False)
    except Timeout:
        echo("orch: waiting for the GPU (another run is using it) ...")
        try:
            lock.acquire(timeout=timeout_s)
        except Timeout:
            raise BudgetExceededError(
                "max_runtime_minutes reached while waiting for the GPU lock", "runtime"
            ) from None
    try:
        yield
    finally:
        lock.release()

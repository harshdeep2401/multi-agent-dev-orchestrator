"""Run state on disk: ``.orch/runs/<run-id>/``.

Every change is written atomically (temp file + rename) *before* orch acts on it, so a crash,
a closed terminal or a usage limit never loses track of a run.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from filelock import FileLock, Timeout
from pydantic import BaseModel, ConfigDict, Field

from orch.backends.base import AgentResult
from orch.git_ops import slugify
from orch.questions import Decision, Question

RUNS_DIR = Path(".orch") / "runs"
# Waits between tries to replace a file that is being read: about 1.5 s in all.
REPLACE_BACKOFF_S = (0.01, 0.05, 0.1, 0.3, 1.0)
NOTIONAL_NOTE = "Notional cost reported by the CLIs; subscriptions are not billed per call."

Phase = Literal[
    "created",
    "planning",
    "planned",
    "coding",
    "testing",
    "reviewing",
    "writing_back",
    "waiting_decision",
    "waiting_push",
    "paused_usage_limit",
    "ready_not_pushed",
    "cancelled",
    "failed",
    "done",
]

# A run in one of these is being worked on; if no process holds its lock, it was interrupted.
ACTIVE_PHASES: tuple[Phase, ...] = (
    "created",
    "planning",
    "planned",
    "coding",
    "testing",
    "reviewing",
    "writing_back",
)


class StateError(Exception):
    """A run's state is missing or unreadable."""


class RunCancelled(Exception):
    """You cancelled the run."""


class RunBusyError(StateError):
    """Another process is working on the run."""


class HistoryEntry(BaseModel):
    at: datetime
    phase: Phase
    note: str = ""


class WorkState(BaseModel):
    """What the coder has done on one piece of work, ending (if it passes) in one commit."""

    # Coder sessions used so far (first implementation plus fixes).
    attempts: int = 0
    session_id: str | None = None
    commit: str | None = None


class StepState(WorkState):
    id: int
    title: str
    status: Literal["pending", "running", "done", "skipped"] = "pending"


class FixState(WorkState):
    """A fix after all steps: for the full tier or for a review round."""

    name: str
    status: Literal["running", "done", "skipped"] = "running"
    # What it has to fix (masked), so an interrupted fix can be continued.
    problem: str = ""


class RunState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    task: str
    created_at: datetime
    updated_at: datetime
    phase: Phase = "created"
    plan_only: bool = False
    base_branch: str
    branch: str | None = None
    worktree: str | None = None
    agent_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    reported_cost_usd: float = 0.0
    error: str | None = None
    steps: list[StepState] = Field(default_factory=list)
    fixes: list[FixState] = Field(default_factory=list)
    # A run of one plan phase: the plan file, the phase, and the commit updating the plan.
    plan_file: str | None = None
    plan_phase: str | None = None
    writeback_commit: str | None = None
    # Test tier -> one line per command of its last run.
    checks: dict[str, str] = Field(default_factory=dict)
    # Reviews done, and the last one's verdict.
    review_rounds: int = 0
    verdict: str | None = None
    # Ports assigned to this run for test commands: variable name -> port.
    ports: dict[str, int] = Field(default_factory=dict)
    history: list[HistoryEntry] = Field(default_factory=list)
    # ---- where a resumed run picks up
    base_sha: str | None = None
    plan_approved: bool = False
    plan_round: int = 0
    full_done: bool = False
    review_done: bool = False
    writeback_done: bool = False
    # The question waiting for you, if any.
    pending: Question | None = None
    decisions: list[Decision] = Field(default_factory=list)
    # Accounts you agreed to replace after a usage limit: limited account -> the one used.
    account_overrides: dict[str, str] = Field(default_factory=dict)
    # Protected paths you allowed this run to change.
    allowed_paths: list[str] = Field(default_factory=list)
    # ---- limits you raised, and time that doesn't count against max_runtime_minutes
    extra_agent_calls: int = 0
    extra_runtime_minutes: int = 0
    extra_cost_usd: float = 0.0
    extra_review_rounds: int = 0
    idle_s: float = 0.0
    # ---- publishing
    pushed: bool = False
    pr_url: str | None = None


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        _replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _replace(source: str, target: Path) -> None:
    """``os.replace``, waiting out a reader: on Windows an open file can't be replaced."""
    for wait in REPLACE_BACKOFF_S:
        try:
            os.replace(source, target)
            return
        except PermissionError:
            time.sleep(wait)
    os.replace(source, target)


def atomic_write_json(path: Path, data: Any) -> None:
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n")


def make_run_id(task: str, now: datetime) -> str:
    return f"{now:%Y%m%d-%H%M%S}-{slugify(task, max_len=24)}"


class RunStore:
    """All runs of one target repo."""

    def __init__(self, repo_root: Path) -> None:
        self.repo_root = repo_root
        self.root = repo_root / RUNS_DIR

    def run_dir(self, run_id: str) -> Path:
        return self.root / run_id

    def logs_dir(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "logs"

    def path(self, run_id: str, name: str) -> Path:
        return self.run_dir(run_id) / name

    def create(self, task: str, *, base_branch: str, now: datetime, plan_only: bool) -> RunState:
        run_id = make_run_id(task, now)
        suffix = 2
        while self.run_dir(run_id).exists():
            run_id = f"{make_run_id(task, now)}-{suffix}"
            suffix += 1
        state = RunState(
            run_id=run_id,
            task=task,
            created_at=now,
            updated_at=now,
            base_branch=base_branch,
            plan_only=plan_only,
            history=[HistoryEntry(at=now, phase="created")],
        )
        self.logs_dir(run_id).mkdir(parents=True)
        self.save(state)
        return state

    def save(self, state: RunState) -> None:
        atomic_write_json(self.path(state.run_id, "state.json"), state.model_dump(mode="json"))

    def load(self, run_id: str) -> RunState:
        path = self.path(run_id, "state.json")
        try:
            return RunState.model_validate_json(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise StateError(f"no run {run_id!r} in {self.root}") from None
        except ValueError as exc:
            raise StateError(f"{path} is unreadable: {exc}") from exc

    def lock(self, run_id: str) -> FileLock:
        """Held by the one process working on the run. Raises RunBusyError if it is taken."""
        lock = FileLock(self.run_dir(run_id) / "run.lock")
        try:
            lock.acquire(timeout=0)
        except Timeout:
            raise RunBusyError(f"run {run_id} is being worked on by another process") from None
        return lock

    def is_busy(self, run_id: str) -> bool:
        try:
            self.lock(run_id).release()
        except RunBusyError:
            return True
        return False

    def request_cancel(self, run_id: str) -> None:
        """Ask the process working on the run to stop before its next call or test."""
        self.path(run_id, "cancel").write_text("", encoding="utf-8")

    def check_cancelled(self, run_id: str) -> None:
        if self.path(run_id, "cancel").exists():
            raise RunCancelled("you cancelled this run")

    def clear_cancel(self, run_id: str) -> None:
        self.path(run_id, "cancel").unlink(missing_ok=True)

    def list_ids(self) -> list[str]:
        if not self.root.is_dir():
            return []
        return sorted(p.name for p in self.root.iterdir() if (p / "state.json").is_file())

    def transition(self, state: RunState, phase: Phase, note: str, now: datetime) -> None:
        state.phase = phase
        state.updated_at = now
        state.history.append(HistoryEntry(at=now, phase=phase, note=note))
        self.save(state)

    def record_call(
        self, state: RunState, role: str, result: AgentResult, now: datetime, *, account: str
    ) -> None:
        """Count an agent call against the run and append it to calls.jsonl + cost.json."""
        state.agent_calls += 1
        state.input_tokens += result.usage.input_tokens
        state.output_tokens += result.usage.output_tokens
        state.reported_cost_usd += result.reported_cost_usd or 0.0
        state.updated_at = now
        entry = {
            "at": now.isoformat(),
            "role": role,
            "account": account,
            "backend": result.backend,
            "model": result.model,
            "ok": result.ok,
            "error": result.error,
            "usage_limited": result.usage_limited,
            "session_id": result.session_id,
            "duration_s": round(result.duration_s, 2),
            "input_tokens": result.usage.input_tokens,
            "cached_input_tokens": result.usage.cached_input_tokens,
            "output_tokens": result.usage.output_tokens,
            "reported_cost_usd": result.reported_cost_usd,
            "log": result.log_path.name,
        }
        calls = self.path(state.run_id, "calls.jsonl")
        with calls.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        atomic_write_json(
            self.path(state.run_id, "cost.json"),
            {
                "agent_calls": state.agent_calls,
                "input_tokens": state.input_tokens,
                "output_tokens": state.output_tokens,
                "reported_cost_usd": round(state.reported_cost_usd, 4),
                "note": NOTIONAL_NOTE,
            },
        )
        self.save(state)

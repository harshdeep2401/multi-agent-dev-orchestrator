"""The queue (``queue.json``) and the slots its runs take (spec §11.2, §11.3).

``queued`` holds what waits its turn, in the order it will be tried. ``active`` holds what
``orch serve`` has started and not finished: such a run keeps its slot, also while it waits
for you or for a usage limit, but not while only the push question is open. Any orch process
may edit the file (CLI, Telegram, serve).
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from filelock import FileLock
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from orch.accounts import resolve_accounts
from orch.brief import repo_path
from orch.config import ConfigError, load_config
from orch.planfile import parse_plan
from orch.questions import looks_like_secret
from orch.registry import known_repos
from orch.state import ACTIVE_PHASES, RunStore, StateError, atomic_write_json
from orch.status import phase_of
from orch.user_config import ConcurrencyConfig, UserConfig, user_state_dir

LOCK_TIMEOUT_S = 30
# A run in one of these is over.
FINISHED_PHASES = ("done", "failed", "cancelled", "ready_not_pushed")
# These hold no slot: a run at the push question has no model call left to make.
SLOT_FREE_PHASES = (*FINISHED_PHASES, "waiting_push")


class Job(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # "q1", "q2" ... never reused.
    id: str
    repo: str
    # Free text, or notes to the plan phase.
    task: str = ""
    plan_file: str | None = None
    phase: str | None = None
    docs: list[str] = Field(default_factory=list)
    added_at: datetime
    # Why the last try to start it failed; it stays queued and is tried again.
    blocked: str | None = None
    # Resume by itself after a usage limit (DECISIONS.md #46).
    auto_resume: bool = True
    # ---- once started
    # Its place in the queue, to return to if it can't start.
    queued_at: int = 0
    run_id: str | None = None
    # The Claude accounts whose slot it holds.
    accounts: list[str] = Field(default_factory=list)
    # Times its process failed without the run getting anywhere.
    failures: int = 0
    # The "continue on the fallback account?" question, once asked, and what it was about.
    fallback_question: str | None = None
    fallback_for: str | None = None
    # Accounts you agreed to replace: limited account -> the one to use.
    use_fallback: dict[str, str] = Field(default_factory=dict)

    @property
    def repo_name(self) -> str:
        return Path(self.repo).name

    def label(self) -> str:
        if self.phase:
            return f"phase {self.phase} of {self.plan_file}"
        return (self.task.splitlines() or [""])[0][:80]


class Board(BaseModel):
    model_config = ConfigDict(extra="forbid")

    next_id: int = 1
    queued: list[Job] = Field(default_factory=list)
    active: list[Job] = Field(default_factory=list)

    def find(self, job_id: str) -> Job | None:
        return next((j for j in [*self.active, *self.queued] if j.id == job_id), None)


class JobStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or user_state_dir() / "queue.json"

    def _locked(self) -> FileLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return FileLock(f"{self.path}.lock", timeout=LOCK_TIMEOUT_S)

    def read(self) -> Board:
        with self._locked():
            return self._load()

    def _load(self) -> Board:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return Board()
        try:
            return Board.model_validate(json.loads(text))
        except (ValueError, ValidationError) as exc:  # never overwritten: your tasks are in it
            raise StateError(f"{self.path} is unreadable: fix or remove it") from exc

    @contextmanager
    def edit(self) -> Iterator[Board]:
        """Read, change and write back under a lock."""
        with self._locked():
            board = self._load()
            yield board
            atomic_write_json(self.path, board.model_dump(mode="json"))

    def add(self, job: Job) -> tuple[Job, int]:
        """Queue it; returns the job with its id, and its position."""
        with self.edit() as board:
            job = job.model_copy(update={"id": f"q{board.next_id}"})
            board.next_id += 1
            board.queued.append(job)
            return job, len(board.queued)

    @staticmethod
    def _queued(board: Board, job_id: str) -> Job:
        found = next((j for j in board.queued if j.id == job_id), None)
        if found is None:
            if any(j.id == job_id for j in board.active):
                raise StateError(f"{job_id} has already started: cancel its run instead")
            raise StateError(f"no queued item {job_id!r}")
        return found

    def remove(self, job_id: str) -> Job:
        with self.edit() as board:
            job = self._queued(board, job_id)
            board.queued.remove(job)
            return job

    def move(self, job_id: str, position: int) -> int:
        """Put it at ``position`` (1 = next); returns where it ended up."""
        with self.edit() as board:
            job = self._queued(board, job_id)
            board.queued.remove(job)
            index = min(max(position, 1), len(board.queued) + 1) - 1
            board.queued.insert(index, job)
            return index + 1

    def set_auto_resume(self, wanted: str, on: bool) -> Job:
        """By queue item, or by (part of) the id of a started run."""
        with self.edit() as board:
            matches = [j for j in [*board.active, *board.queued] if j.id == wanted]
            matches = matches or [j for j in board.active if wanted and wanted in (j.run_id or "")]
            if len(matches) != 1:
                raise StateError(f"no single queued or started item {wanted!r} (see /queue)")
            matches[0].auto_resume = on
            return matches[0]

    def update(self, job: Job) -> None:
        """Save a started job's fields, if it is still there."""
        with self.edit() as board:
            board.active = [job if j.id == job.id else j for j in board.active]

    def attach_run(self, job_id: str, run_id: str) -> None:
        with self.edit() as board:
            for job in board.active:
                if job.id == job_id:
                    job.run_id = run_id
                    job.blocked = None

    def start(self, job_id: str, accounts: Sequence[str]) -> Job:
        """Move a queued job to the active ones."""
        with self.edit() as board:
            job = self._queued(board, job_id)
            job.queued_at = board.queued.index(job)
            board.queued.remove(job)
            job.accounts = list(accounts)
            board.active.append(job)
            return job

    def block(self, job_id: str, why: str) -> None:
        """It couldn't start: keep it queued, where it was, with the reason."""
        with self.edit() as board:
            job = board.find(job_id)
            if job is None:
                return
            if job in board.active:
                board.active.remove(job)
                board.queued.insert(min(job.queued_at, len(board.queued)), job)
                job.accounts, job.failures = [], 0
            job.blocked = why

    def drop(self, job_id: str) -> None:
        with self.edit() as board:
            board.queued = [j for j in board.queued if j.id != job_id]
            board.active = [j for j in board.active if j.id != job_id]


def new_job(
    root: Path,
    task: str,
    *,
    user: UserConfig,
    now: datetime,
    plan_file: str | None = None,
    phase: str | None = None,
    docs: Sequence[str] = (),
    auto_resume: bool = True,
) -> Job:
    """A job checked as far as it can be now; the run checks again when it starts."""
    config = load_config(root)
    resolve_accounts(config, user)
    task = task.strip()
    if (plan_file is None) != (phase is None):
        raise ConfigError("A plan file and a phase go together.")
    if plan_file is None and not task:
        raise ConfigError("The task is empty.")
    if looks_like_secret(task):
        raise ConfigError("The task looks like it holds a secret: it was not queued or stored.")
    if plan_file is not None and phase is not None:
        relative = repo_path(root, plan_file, "plan")
        try:
            source = (root / relative).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(f"cannot read the plan {relative}: {exc}") from exc
        phase = parse_plan(source, relative).phase(phase).id
        plan_file = relative
    return Job(
        id="",
        repo=str(root.resolve()),
        task=task,
        plan_file=plan_file,
        phase=phase,
        docs=list(docs),
        added_at=now,
        auto_resume=auto_resume,
    )


def claude_accounts(repo: Path, user: UserConfig) -> list[str]:
    """The accounts a run of this repo takes a slot on. Codex accounts have no slots."""
    accounts = resolve_accounts(load_config(repo), user)
    return sorted({a.name for a in accounts.values() if a.backend == "claude_code"})


@dataclass(frozen=True)
class Holder:
    """A run that takes a slot."""

    repo: Path
    accounts: tuple[str, ...]
    name: str


def holders(board: Board, user: UserConfig) -> list[Holder]:
    """The runs that take a slot: started jobs, and runs you started by hand that work now."""
    found: list[Holder] = []
    taken: set[tuple[Path, str]] = set()
    for job in board.active:
        repo = Path(job.repo)
        if job.run_id is not None:
            taken.add((repo.resolve(), job.run_id))
            try:
                if RunStore(repo).load(job.run_id).phase in SLOT_FREE_PHASES:
                    continue
            except StateError:
                continue
        found.append(Holder(repo.resolve(), tuple(job.accounts), job.run_id or job.id))
    for repo in known_repos(user):
        store = RunStore(repo)
        for run_id in store.list_ids():
            if (repo, run_id) in taken or not _working(store, run_id):
                continue
            try:
                accounts = claude_accounts(repo, user)
            except ConfigError:
                accounts = []
            found.append(Holder(repo, tuple(accounts), run_id))
    return found


def _working(store: RunStore, run_id: str) -> bool:
    try:
        state = store.load(run_id)
    except StateError:
        return False
    live = (*ACTIVE_PHASES, "waiting_decision")
    return not state.plan_only and state.phase in live and store.is_busy(run_id)


def waiting_reason(
    repo: Path,
    accounts: Sequence[str],
    taken: Sequence[Holder],
    limits: ConcurrencyConfig,
    paused: Mapping[str, datetime],
) -> str | None:
    """Why a job can't start now; None if it can."""
    for account in accounts:
        if account in paused:
            return f"usage limit on {account}, next try {paused[account]:%H:%M}"
    same_repo = [h for h in taken if h.repo == repo.resolve()]
    if len(same_repo) >= limits.max_runs_per_repo:
        return f"repo busy ({same_repo[0].name})"
    for account in accounts:
        using = [h for h in taken if account in h.accounts]
        if len(using) >= limits.max_runs_per_claude_account:
            return f"account {account} busy ({using[0].name})"
    if len(taken) >= limits.max_runs_total:
        return f"{len(taken)} runs already (max_runs_total)"
    return None


def _progress(job: Job) -> str:
    """A started job's run and what it is doing or waiting for."""
    if job.run_id is None:
        return "starting"
    store = RunStore(Path(job.repo))
    try:
        phase = phase_of(store, store.load(job.run_id))
    except StateError:
        phase = "unreadable"
    return f"started: {job.run_id} [{phase}]"


def queued_line(board: Board) -> str:
    """For ``status``: what hasn't become a run yet."""
    count = len(board.queued)
    return f"queued: {count} (see the queue)" if count else ""


def describe(board: Board, user: UserConfig, paused: Mapping[str, datetime]) -> list[str]:
    """What ``orch queue list`` and ``/queue`` show."""
    lines: list[str] = []
    for job in board.active:
        note = "" if job.auto_resume else "  (no auto-resume)"
        lines.append(f"{job.id}  {job.repo_name}  {_progress(job)}  {job.label()}{note}")
    taken = holders(board, user)
    for position, job in enumerate(board.queued, 1):
        try:
            accounts = claude_accounts(Path(job.repo), user)
            reason = waiting_reason(Path(job.repo), accounts, taken, user.concurrency, paused)
        except ConfigError as exc:
            reason = str(exc).splitlines()[0][:200]
        why = f"waits: {reason}" if reason else "starts next"
        if job.blocked:
            why = f"could not start: {job.blocked}"
        note = "" if job.auto_resume else "  (no auto-resume)"
        lines.append(f"{position}. {job.id}  {job.repo_name}  {job.label()}  [{why}]{note}")
    return lines or ["the queue is empty"]

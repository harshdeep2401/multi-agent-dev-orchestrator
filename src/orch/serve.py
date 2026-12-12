"""``orch serve``: the one long-running process that starts and resumes queued runs.

Each run is its own child process (``orch worker <item>``), so a crash or a kill takes only that
run, and its ``run.lock`` says whether anyone is working on it, also after a restart. The
service keeps nothing in memory that it can't read back from the queue and the run folders.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import subprocess
import sys
import threading
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import partial
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Protocol

from filelock import FileLock, Timeout

from orch.accounts import resolve_accounts
from orch.config import (
    API_KEY_ENV_VARS,
    AUTH_OVERRIDE_ENV_VARS,
    SESSION_ENV_VARS,
    ConfigError,
    load_config,
)
from orch.env import child_environ
from orch.jobs import (
    FINISHED_PHASES,
    Job,
    JobStore,
    claude_accounts,
    holders,
    waiting_reason,
)
from orch.logging_utils import redact
from orch.notify import Notice, Notifier
from orch.notify.telegram import ANSWER_PREFIX, CommandHandler, Inbox, TelegramError
from orch.proc import detached_popen_kwargs, kill_tree
from orch.questions import question_id
from orch.state import ACTIVE_PHASES, RunState, RunStore, StateError, atomic_write_json
from orch.usage_limits import UsageLimits
from orch.user_config import UserConfig, user_state_dir

# One Telegram long poll; also how often the queue and the runs are looked at.
POLL_S = 5
IDLE_S = 2.0
# After a failed Telegram call.
RETRY_S = 10.0
# A job whose process keeps failing without its run getting anywhere is given up.
MAX_FAILURES = 3
RETRY_AFTER_FAILURE = timedelta(minutes=1)
LOG_BYTES = 1_000_000
LOG_FILES = 5


class Child(Protocol):
    def poll(self) -> int | None: ...

    def kill(self) -> None: ...


# (job id, log file) -> the process working on it.
Spawner = Callable[[str, Path], Child]


class _Process:
    def __init__(self, process: subprocess.Popen[bytes]) -> None:
        self.process = process

    def poll(self) -> int | None:
        return self.process.poll()

    def kill(self) -> None:
        kill_tree(self.process)


def spawn_worker(job_id: str, log_path: Path) -> Child:
    """``orch worker <job>``. No timeout: a run may wait for you as long as it takes."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = child_environ(
        [*API_KEY_ENV_VARS, *AUTH_OVERRIDE_ENV_VARS, *SESSION_ENV_VARS],
        extra={"PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"},
    )
    with log_path.open("ab") as log:
        process = subprocess.Popen(
            [sys.executable, "-m", "orch", "worker", job_id],
            cwd=log_path.parent,  # never a repo: `-m` puts the folder on the import path
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            **detached_popen_kwargs(),  # type: ignore[call-overload]
        )
    return _Process(process)


def service_dir() -> Path:
    return user_state_dir() / "serve"


def _service_lock() -> FileLock:
    service_dir().mkdir(parents=True, exist_ok=True)
    return FileLock(service_dir() / "serve.lock")


def acquire_service_lock() -> FileLock | None:
    """Held for as long as the service runs. None if one is running already."""
    lock = _service_lock()
    try:
        lock.acquire(timeout=0)
    except Timeout:
        return None
    return lock


def service_line() -> str:
    """For ``/status``: is the service running, and since when."""
    lock = _service_lock()
    try:
        lock.acquire(timeout=0)
    except Timeout:
        try:
            info = json.loads((service_dir() / "serve.json").read_text(encoding="utf-8"))
            since = datetime.fromisoformat(info["started_at"])
        except (OSError, ValueError, KeyError, TypeError):
            return "serve: running"
        return f"serve: running since {since:%Y-%m-%d %H:%M}"
    lock.release()
    return "serve: not running"


def service_echo() -> Callable[[str], None]:
    """To the service's own rotated log, and the console if there is one. Masked."""
    service_dir().mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        service_dir() / "serve.log", maxBytes=LOG_BYTES, backupCount=LOG_FILES, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    logger = logging.getLogger("orch.serve")
    logger.handlers = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False

    def echo(line: str) -> None:
        line = redact(line)
        logger.info(line)
        if sys.stdout is not None:
            with contextlib.suppress(OSError, UnicodeError):
                print(line, flush=True)

    return echo


class Service:
    def __init__(
        self,
        user: UserConfig,
        echo: Callable[[str], None],
        *,
        notifier: Notifier,
        inbox: Inbox | None = None,
        jobs: JobStore | None = None,
        limits: UsageLimits | None = None,
        spawn: Spawner = spawn_worker,
        clock: Callable[[], datetime] = datetime.now,
    ) -> None:
        self.user = user
        self.echo = echo
        self.notifier = notifier
        self.inbox = inbox
        self.jobs = jobs or JobStore()
        self.limits = limits or UsageLimits()
        self.spawn = spawn
        self.clock = clock
        self.children: dict[str, Child] = {}
        # Jobs that were waiting for you when the service started: their question is sent again.
        self.reask: set[str] = set()
        self.not_before: dict[str, datetime] = {}

    # ------------------------------------------------------------------ the loop

    def run(self, on_command: CommandHandler, stop: threading.Event) -> None:
        self.recover()
        try:
            while not stop.is_set():
                self.tick()
                if not self._poll(on_command):
                    stop.wait(IDLE_S)
        finally:
            self.shutdown()

    def recover(self) -> None:
        """On start: ask waiting questions again; interrupted runs are picked up by ``tick``."""
        atomic_write_json(
            service_dir() / "serve.json",
            {"pid": os.getpid(), "started_at": self.clock().isoformat()},
        )
        self.reask = {job.id for job in self.jobs.read().active}

    def _poll(self, on_command: CommandHandler) -> bool:
        if self.inbox is None:
            return False
        try:
            return self.inbox.pump(POLL_S, on_command)
        except TelegramError as exc:
            self.echo(f"orch: {exc}")
        except Exception as exc:  # the service outlives a bad update or a full disk
            self.echo(f"orch: Telegram polling failed: {type(exc).__name__}: {exc}")
        threading.Event().wait(RETRY_S)
        return True

    def tick(self) -> None:
        """One look at everything: ended processes, started jobs, then the queue."""
        try:
            self._reap()
            for job in self.jobs.read().active:
                self._guarded(job, self._supervise)
            self._start_queued()
        except Exception as exc:  # report it and try again: the service must not die
            self.echo(f"orch: serve: {type(exc).__name__}: {exc}")

    def shutdown(self) -> None:
        """Stop the runs' processes. Their state is saved, so the next start resumes them."""
        for job_id, child in self.children.items():
            self.echo(f"orch: stopping {job_id}; it continues when serve starts again")
            child.kill()
        self.children.clear()

    def _guarded(self, job: Job, action: Callable[[Job], None]) -> None:
        try:
            action(job)
        except Exception as exc:  # one broken repo must not stop the others
            self.echo(f"orch: serve: {job.id}: {type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------ started jobs

    def _spawn(self, job: Job) -> None:
        if (wait := self.not_before.get(job.id)) is not None and self.clock() < wait:
            return
        log_path = service_dir() / "logs" / f"{job.id}.log"
        if job.blocked:  # tried every minute: don't say so, or let its log grow, each time
            log_path.unlink(missing_ok=True)
        else:
            what = f"run {job.run_id}" if job.run_id else job.label()
            self.echo(f"orch: {job.id}: {'resuming' if job.run_id else 'starting'} {what}")
        self.children[job.id] = self.spawn(job.id, log_path)
        self.reask.discard(job.id)

    def _state(self, job: Job) -> RunState | None:
        if job.run_id is None:
            return None
        try:
            return RunStore(Path(job.repo)).load(job.run_id)
        except StateError:
            return None

    def _drop(self, job: Job) -> None:
        self.jobs.drop(job.id)
        self.reask.discard(job.id)
        self.not_before.pop(job.id, None)
        if self.inbox is not None and job.fallback_question:
            self.inbox.close(job.fallback_question)

    def _tell(self, job: Job, text: str) -> None:
        self.echo(f"orch: {job.id}: {text}")
        self.notifier.send(Notice(job.repo_name, job.run_id or job.id, job.label(), text))

    def _reap(self) -> None:
        for job_id, child in list(self.children.items()):
            code = child.poll()
            if code is None:
                continue
            del self.children[job_id]
            job = self.jobs.read().find(job_id)
            if job is not None:
                self._guarded(job, partial(self._ended, code=code))

    def _ended(self, job: Job, code: int) -> None:
        state = self._state(job)
        if job.run_id is None:
            self._blocked(job, self._last_line(job))
        elif state is None:
            self._drop(job)
            self._tell(job, "its run folder is gone, so it was removed")
        elif state.phase in FINISHED_PHASES:
            self._drop(job)
        elif state.phase in ACTIVE_PHASES or code == 1:  # crashed, or couldn't resume
            job.failures += 1
            if job.failures < MAX_FAILURES:
                self.jobs.update(job)
                self.not_before[job.id] = self.clock() + RETRY_AFTER_FAILURE
                return
            self._drop(job)
            self._tell(
                job,
                f"failed {job.failures} times and was given up: {self._last_line(job)}. "
                f"Once fixed: orch resume {job.run_id}",
            )
        else:  # waiting for you, or for a usage limit
            job.failures = 0
            self.jobs.update(job)

    def _blocked(self, job: Job, why: str) -> None:
        """It couldn't start: keep it queued, try again soon, and say so once per reason."""
        self.jobs.block(job.id, why)
        self.not_before[job.id] = self.clock() + RETRY_AFTER_FAILURE
        if why != job.blocked:
            self._tell(
                job,
                f"could not start: {why}\nIt stays in the queue and is tried again every minute. "
                f"To drop it: /remove {job.id} or `orch queue remove {job.id}`",
            )

    def _last_line(self, job: Job) -> str:
        try:
            text = (service_dir() / "logs" / f"{job.id}.log").read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            return "no log"
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        return redact(lines[-1])[:300] if lines else "no output"

    def _supervise(self, job: Job) -> None:
        """A started job with no process of ours."""
        if job.id in self.children:
            return
        if job.run_id is None:  # the service stopped before the run was created
            self._spawn(job)
            return
        state = self._state(job)
        if state is None:
            self._drop(job)
            self._tell(job, "its run folder is gone, so it was removed")
        elif RunStore(Path(job.repo)).is_busy(job.run_id):
            return  # yours (`orch resume`), or one that outlived an earlier service
        elif state.phase in FINISHED_PHASES:
            self._drop(job)
        elif state.phase in ("waiting_decision", "waiting_push"):
            if job.id in self.reask:
                self._spawn(job)
        elif state.phase == "paused_usage_limit":
            self._paused(job, state)
        else:  # interrupted
            self._spawn(job)

    # ------------------------------------------------------------------ usage limits

    def _paused(self, job: Job, state: RunState) -> None:
        paused = self.limits.paused(self.clock())
        self._fallback(job, paused)
        # A yes not applied to the run yet resumes it, even with auto-resume off.
        agreed = any(state.account_overrides.get(k) != v for k, v in job.use_fallback.items())
        if not (agreed or job.auto_resume):
            return
        # Every account the run uses, Codex too: resuming onto a paused one would stop at once.
        used = {a.name for a in resolve_accounts(load_config(Path(job.repo)), self.user).values()}
        used = {job.use_fallback.get(name, name) for name in used}
        if used & paused.keys() or self._account_full(job):
            return
        self._spawn(job)

    def _account_full(self, job: Job) -> bool:
        """After a switch to the fallback account, another run may be working on it."""
        running = Counter(
            account
            for other in self.jobs.read().active
            if other.id != job.id and other.id in self.children and not self._at_push(other)
            for account in other.accounts
        )
        limit = self.user.concurrency.max_runs_per_claude_account
        return any(running[account] >= limit for account in job.accounts)

    def _at_push(self, job: Job) -> bool:
        """Only the push question is open, so it holds no slot."""
        state = self._state(job)
        return state is not None and state.phase == "waiting_push"

    def _fallback(self, job: Job, paused: dict[str, datetime]) -> None:
        """Ask once whether to go on with the repo's fallback account; take the answer."""
        if self.inbox is None:
            return
        other = load_config(Path(job.repo)).fallback_account
        if other is None:
            return
        if job.fallback_question is not None:
            self._fallback_answer(job, other)
            return
        limited = next((a for a in job.accounts if a in paused), None)
        if limited is None or other in paused or other not in self.user.accounts:
            return
        question = question_id()
        text = (
            f"{job.repo_name}: {job.label()}\nrun {job.run_id}\n\n"
            f"{limited} is at its usage limit (next try {paused[limited]:%H:%M}). "
            f"Continue this run on {other}?\n\n"
            f"1. Wait for {limited} (recommended): nothing to do\n"
            f"2. Continue on {other}: it uses that account's quota"
        )
        buttons = [
            (f"Wait for {limited}", f"{ANSWER_PREFIX}{question}:1"),
            (f"Continue on {other}", f"{ANSWER_PREFIX}{question}:2"),
        ]
        self.inbox.register(question)
        try:
            message = self.inbox.client.send(self.inbox.user_id, redact(text), buttons)
        except TelegramError as exc:
            self.inbox.close(question)
            self.echo(f"orch: {exc}")
            return
        self.inbox.register(question, message)
        job.fallback_question, job.fallback_for = question, limited
        self.jobs.update(job)

    def _fallback_answer(self, job: Job, other: str) -> None:
        if self.inbox is None or job.fallback_question is None or job.fallback_for is None:
            return
        found = self.inbox.take(job.fallback_question)
        if found is None:
            return
        if found.get("option") in (1, 2):
            self.inbox.close(job.fallback_question)
        if found.get("option") != 2:
            return
        job.use_fallback[job.fallback_for] = other
        job.accounts = sorted({other if a == job.fallback_for else a for a in job.accounts})
        self.jobs.update(job)
        self.not_before.pop(job.id, None)
        self.echo(f"orch: {job.id}: continuing on {other}, as you said")

    # ------------------------------------------------------------------ the queue

    def _start_queued(self) -> None:
        board = self.jobs.read()
        if not board.queued:
            return
        taken = holders(board, self.user)
        paused = self.limits.paused(self.clock())
        for job in board.queued:
            repo = Path(job.repo)
            if (wait := self.not_before.get(job.id)) is not None and self.clock() < wait:
                continue
            try:
                accounts = claude_accounts(repo, self.user)
            except ConfigError as exc:
                self._blocked(job, " ".join(str(exc).split())[:500])
                continue
            if waiting_reason(repo, accounts, taken, self.user.concurrency, paused):
                continue
            started = self.jobs.start(job.id, accounts)
            self._spawn(started)
            taken = holders(self.jobs.read(), self.user)

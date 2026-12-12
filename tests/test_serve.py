"""The queue, the service and the usage-limit pause. Agents are fakes; git is real.

The service's worker processes are stood in for by running ``orch worker`` in this process; one
test starts a real one.
"""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import orch.loop
from orch.bot import Commands
from orch.cli import app
from orch.config import ConfigError
from orch.jobs import Holder, Job, JobStore, new_job, waiting_reason
from orch.loop import cancel_run, resume_run, run_task
from orch.notify import Notifier
from orch.notify.telegram import Inbox, TelegramClient
from orch.serve import Service, acquire_service_lock, service_line, spawn_worker
from orch.state import RunState, RunStore, StateError
from orch.usage_limits import UsageLimits
from orch.user_config import ConcurrencyConfig, UserConfig, load_user_config

from .conftest import git, needs_git
from .fakes import FakeBackend, Responder, factory_for, fails, returns_plan, reviews, writes
from .test_run import config_text, plan_of, setup_repo
from .test_telegram import ME, TOKEN, FakeApi

ASK = {"question": "Which?", "options": ["a", "b"], "recommendation": "a", "why": ""}


class Ended:
    def __init__(self, code: int | None) -> None:
        self.code = code
        self.killed = False

    def poll(self) -> int | None:
        return self.code

    def kill(self) -> None:
        self.killed = True


def worker_in_process(job_id: str, log_path: Path) -> Ended:
    result = CliRunner().invoke(app, ["worker", job_id])
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(result.output, encoding="utf-8")
    return Ended(result.exit_code)


class Harness:
    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, user: UserConfig | None = None, **kwargs: Any
    ) -> None:
        self.monkeypatch = monkeypatch
        self.later = timedelta()
        self.told: list[str] = []
        self.started: list[str] = []
        notifier = Notifier(self.told.append)
        notifier.send = lambda notice, secrets=(): self.told.append(notice.text)  # type: ignore[method-assign]
        spawn = kwargs.pop("spawn", worker_in_process)

        def counted(job_id: str, log_path: Path) -> Any:
            self.started.append(job_id)
            return spawn(job_id, log_path)

        self.service = Service(
            user or load_user_config(),
            lambda _: None,
            notifier=notifier,
            spawn=counted,
            clock=lambda: datetime.now() + self.later,
            **kwargs,
        )

    def agents(self, *responders: Responder) -> FakeBackend:
        backend = FakeBackend(*responders)
        self.factory = factory_for(backend)
        self.monkeypatch.setattr(orch.loop, "make_backend", self.factory)
        return backend

    def ticks(self, count: int = 2) -> None:
        for _ in range(count):
            self.service.tick()


def add(repo: Path, task: str = "Add export", **kwargs: Any) -> str:
    job, _ = JobStore().add(
        new_job(repo, task, user=load_user_config(), now=datetime.now(), **kwargs)
    )
    return job.id


def runs(repo: Path) -> list[RunState]:
    store = RunStore(repo)
    return [store.load(run_id) for run_id in store.list_ids()]


def good_run() -> tuple[Responder, ...]:
    return returns_plan(plan_of()), writes({"app.txt": "good"}), reviews()


def queued() -> list[str]:
    return [j.id for j in JobStore().read().queued]


def active() -> list[str]:
    return [j.id for j in JobStore().read().active]


@pytest.fixture
def repo(git_repo: Path) -> Path:
    return setup_repo(git_repo, config_text())


# ------------------------------------------------------------------------ the queue


@needs_git
def test_queue_edits(repo: Path) -> None:
    first, second, third = add(repo, "one"), add(repo, "two"), add(repo, "three")
    assert (first, second, third) == ("q1", "q2", "q3")
    store = JobStore()
    assert store.move(third, 1) == 1
    assert store.move(third, 99) == 3
    store.remove(second)
    assert queued() == [first, third]
    assert add(repo, "four") == "q4"  # ids are never reused
    assert store.set_auto_resume(first, False).auto_resume is False
    with pytest.raises(StateError, match="no queued item"):
        store.remove("q9")
    store.start(first, ["default-claude_code"])
    with pytest.raises(StateError, match="already started"):
        store.remove(first)


@needs_git
def test_a_job_is_checked_before_it_is_queued(repo: Path) -> None:
    with pytest.raises(ConfigError, match="empty"):
        add(repo, "  ")
    with pytest.raises(ConfigError, match="secret"):
        add(repo, "use postgres://me:hunter2@db/x")
    with pytest.raises(ConfigError, match="go together"):
        add(repo, "x", phase="P1")
    with pytest.raises(ConfigError, match="cannot read the plan"):
        add(repo, "", plan_file="docs/plans/none.md", phase="1")
    assert queued() == []


def test_an_unreadable_queue_is_left_alone(tmp_path: Path) -> None:
    path = tmp_path / "queue.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(StateError, match="unreadable"), JobStore(path).edit():
        pass
    assert path.read_text(encoding="utf-8") == "{not json"


@pytest.mark.parametrize(
    ("accounts", "taken", "expected"),
    [
        (["work"], [], None),
        (["work"], [("a", ["other"])], "repo busy"),
        (["work"], [("b", ["work"])], "account work busy"),
        (["work"], [("b", ["home"])], None),
        (["work"], [("b", ["home"]), ("c", ["spare"])], "max_runs_total"),
        # A Codex role takes no slot, so it is not in either list.
        ([], [("b", [])], None),
    ],
)
def test_slots(
    tmp_path: Path,
    accounts: list[str],
    taken: Sequence[tuple[str, list[str]]],
    expected: str | None,
) -> None:
    holding = [Holder((tmp_path / name).resolve(), tuple(used), name) for name, used in taken]
    reason = waiting_reason(tmp_path / "a", accounts, holding, ConcurrencyConfig(), {})
    assert reason is None if expected is None else expected in str(reason)


def test_a_paused_account_blocks_its_jobs(tmp_path: Path) -> None:
    until = datetime(2026, 12, 12, 15, 30)
    reason = waiting_reason(tmp_path, ["work"], [], ConcurrencyConfig(), {"work": until})
    assert reason == "usage limit on work, next try 15:30"


def test_usage_limits_are_announced_once(tmp_path: Path) -> None:
    limits = UsageLimits(tmp_path / "limits.json")
    now = datetime(2026, 12, 12, 9)
    assert limits.record("work", now + timedelta(minutes=30))
    assert list(limits.paused(now)) == ["work"]
    assert limits.paused(now + timedelta(hours=1)) == {}
    assert not limits.record("work", now + timedelta(hours=2))  # still the same limit
    limits.retry_now("work", now)
    assert limits.paused(now) == {}
    assert limits.clear("work")
    assert not limits.clear("work")


# ------------------------------------------------------------------------ the service


@needs_git
def test_queued_runs_one_after_another(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = Harness(monkeypatch)
    harness.agents(*good_run(), *good_run())
    first, second = add(repo, "one"), add(repo, "two")

    harness.ticks(3)

    assert harness.started == [first, second]
    assert (queued(), active()) == ([], [])
    assert [s.phase for s in runs(repo)] == ["ready_not_pushed", "ready_not_pushed"]


@needs_git
def test_a_waiting_run_keeps_its_slot_until_cancelled(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = Harness(monkeypatch)
    harness.agents(returns_plan(plan_of(open_questions=[ASK])), *good_run())
    first, second = add(repo, "one"), add(repo, "two")
    harness.ticks(3)
    assert (active(), queued()) == ([first], [second])
    listed = Commands(load_user_config(), lambda _: None)("/queue")
    assert listed is not None and "repo busy" in listed[0] and "[waiting_decision]" in listed[0]
    status = Commands(load_user_config(), lambda _: None)("/status")
    assert status is not None and "queued: 1" in status[0]

    (waiting,) = runs(repo)
    cancel_run(repo, waiting.run_id)
    harness.ticks(3)
    assert (active(), queued()) == ([], [])
    assert harness.started == [first, second]


@needs_git
def test_a_restart_asks_waiting_questions_again(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = Harness(monkeypatch)
    backend = harness.agents(returns_plan(plan_of(open_questions=[ASK])))
    job = add(repo)
    harness.ticks(3)
    assert harness.started == [job]  # not started over and over while it waits

    again = Harness(monkeypatch)
    again.service.recover()
    again.ticks(3)
    assert again.started == [job]
    assert len(backend.requests) == 1  # asked again, not planned again
    assert "serve: not running" in service_line()


@needs_git
def test_an_interrupted_run_is_resumed(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = Harness(monkeypatch)
    backend = harness.agents(*good_run())
    job = add(repo)

    def interrupted(job_id: str, log_path: Path) -> Ended:
        worker_in_process(job_id, log_path)
        return Ended(None)  # never seen to end: the service is stopped first

    first = Harness(monkeypatch, spawn=interrupted)
    first.agents(returns_plan(plan_of(open_questions=[ASK])))
    first.service.tick()
    child = first.service.children[job]
    first.service.shutdown()
    assert child.killed  # type: ignore[attr-defined]

    (state,) = runs(repo)
    store = RunStore(repo)
    state.pending = None
    store.transition(state, "planned", "as if killed mid-run", datetime.now())
    store.path(state.run_id, "plan.json").unlink()

    harness.monkeypatch.setattr(orch.loop, "make_backend", factory_for(backend))
    harness.ticks(2)
    assert runs(repo)[0].phase == "ready_not_pushed"
    assert active() == []


@needs_git
def test_a_job_that_cannot_start_stays_queued(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = Harness(monkeypatch)
    harness.agents(*good_run(), *good_run())
    first, second = add(repo, "one"), add(repo, "two")
    readme = (repo / "README.md").read_bytes()
    (repo / "README.md").write_bytes(b"changed\n")  # uncommitted: a run is refused
    harness.ticks(6)

    assert (queued(), active()) == ([first, second], [])
    assert runs(repo) == []
    assert harness.started == [first, second]  # not tried again and again
    listed = Commands(load_user_config(), lambda _: None)("/queue")
    assert listed is not None and "could not start: uncommitted" in listed[0]

    harness.later += timedelta(minutes=2)
    harness.ticks(4)
    assert len(harness.told) == 2  # once per item, not once per try

    (repo / "README.md").write_bytes(readme)
    harness.later += timedelta(minutes=2)
    harness.ticks(4)
    assert (queued(), active()) == ([], [])
    assert [s.phase for s in runs(repo)] == ["ready_not_pushed", "ready_not_pushed"]


@needs_git
def test_a_broken_config_keeps_the_job_queued(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = Harness(monkeypatch)
    harness.agents(*good_run())
    job = add(repo)
    good = (repo / "orchestrator.yaml").read_bytes()
    (repo / "orchestrator.yaml").write_bytes(b"nonsense: true\n")
    harness.ticks(3)

    assert (queued(), harness.started) == ([job], [])
    assert len(harness.told) == 1 and "could not start" in harness.told[0]

    (repo / "orchestrator.yaml").write_bytes(good)
    harness.later += timedelta(minutes=2)
    harness.ticks(3)
    assert (queued(), active()) == ([], [])
    assert runs(repo)[0].phase == "ready_not_pushed"


def test_a_job_that_could_not_start_returns_to_its_place(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "queue.json")
    for task in ("one", "two", "three"):
        store.add(Job(id="", repo=str(tmp_path), task=task, added_at=datetime(2026, 12, 12)))
    store.start("q2", ["work"])
    store.block("q2", "not ready")

    board = store.read()
    assert [j.id for j in board.queued] == ["q1", "q2", "q3"] and board.active == []
    assert (board.queued[1].blocked, board.queued[1].accounts) == ("not ready", [])


@needs_git
def test_the_push_question_frees_the_slot(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = Harness(monkeypatch)
    harness.agents(returns_plan(plan_of(open_questions=[ASK])), *good_run())
    first, second = add(repo, "one"), add(repo, "two")
    harness.ticks(3)
    assert (active(), queued()) == ([first], [second])

    (state,) = runs(repo)
    state.pending = None
    RunStore(repo).transition(state, "waiting_push", "as if asked", datetime.now())
    harness.ticks(3)

    assert harness.started == [first, second]
    assert (active(), queued()) == ([first], [])  # still answerable, no longer in the way


@needs_git
def test_a_job_that_keeps_crashing_is_given_up(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = RunStore(repo)

    def crashes(job_id: str, log_path: Path) -> Ended:
        job = JobStore().read().find(job_id)
        assert job is not None
        if job.run_id is None:
            state = store.create("t", base_branch="main", now=datetime.now(), plan_only=False)
            JobStore().attach_run(job_id, state.run_id)
        return Ended(-1)

    harness = Harness(monkeypatch, spawn=crashes)
    add(repo)
    for _ in range(8):
        harness.service.tick()
        harness.later += timedelta(minutes=2)

    assert len(harness.started) == 3
    assert active() == []
    assert any("failed 3 times" in t for t in harness.told)


# ------------------------------------------------------------------------ usage limits


@needs_git
def test_a_usage_limit_pauses_and_resumes_by_itself(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = Harness(monkeypatch)
    backend = harness.agents(fails("limit reached", usage_limited=True), *good_run())
    job = add(repo)
    harness.ticks(4)

    (state,) = runs(repo)
    assert state.phase == "paused_usage_limit"
    assert active() == [job] and harness.started == [job]
    assert "default-claude_code" in UsageLimits().paused(datetime.now())

    # Half an hour later (the pause is kept in the file, so move it, not the clock).
    UsageLimits().retry_now("default-claude_code", datetime.now())
    harness.ticks(2)
    assert runs(repo)[0].phase == "ready_not_pushed"
    assert active() == [] and len(backend.requests) == 4
    assert UsageLimits().paused(datetime.now() + timedelta(days=-1)) == {}


@needs_git
def test_auto_resume_can_be_off(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = Harness(monkeypatch)
    harness.agents(fails("limit reached", usage_limited=True))
    job = add(repo, auto_resume=False)
    harness.ticks(2)
    UsageLimits().retry_now("default-claude_code", datetime.now())
    harness.ticks(3)

    assert harness.started == [job]
    assert runs(repo)[0].phase == "paused_usage_limit"


@needs_git
def test_other_runs_on_a_limited_account_pause_without_calling(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    UsageLimits().record("default-claude_code", datetime.now() + timedelta(minutes=30))
    backend = FakeBackend(returns_plan(plan_of()))
    outcome = run_task(repo, "x", echo=lambda _: None, backend_factory=factory_for(backend))
    assert outcome.state.phase == "paused_usage_limit"
    assert backend.requests == []

    # Asking to resume tries at once.
    backend.responders += [writes({"app.txt": "good"}), reviews()]
    resumed = resume_run(
        repo, outcome.state.run_id, echo=lambda _: None, backend_factory=factory_for(backend)
    )
    assert resumed.ok, resumed.reason


@needs_git
@pytest.mark.parametrize("answer", ["1", "2"])
def test_the_fallback_account_is_used_only_on_your_yes(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    for name in ("main-login", "spare-login"):
        (tmp_path / name).mkdir()
    config = tmp_path / "user.yaml"
    config.write_text(
        json.dumps(
            {
                "accounts": {
                    "work": {"backend": "claude_code", "config_dir": str(tmp_path / "main-login")},
                    "home": {"backend": "claude_code", "config_dir": str(tmp_path / "spare-login")},
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ORCH_CONFIG", str(config))
    roles = ", ".join(
        f"{r}: {{backend: claude_code, model: m, account: work}}"
        for r in ("planner", "coder", "reviewer")
    )
    extra = f"roles: {{{roles}}}\nfallback_account: home\n"
    repo = setup_repo(git_repo, config_text(extra=extra))

    api = FakeApi()
    inbox = Inbox(tmp_path / "tg", TelegramClient(TOKEN, api), ME, lambda _: None)
    harness = Harness(monkeypatch, inbox=inbox)
    harness.agents(fails("limit reached", usage_limited=True), *good_run())
    add(repo)
    harness.ticks(4)

    (text,) = api.sent()
    assert "Continue this run on home?" in text
    pressed = next(p for m, p in api.calls if m == "sendMessage")["reply_markup"]
    api.press(pressed["inline_keyboard"][int(answer) - 1][0]["callback_data"])
    inbox.pump(0)
    harness.ticks(3)

    (state,) = runs(repo)
    if answer == "1":
        assert state.phase == "paused_usage_limit" and state.account_overrides == {}
    else:
        assert state.phase == "ready_not_pushed", state.error
        assert state.account_overrides == {"work": "home"}
        assert harness.factory.seen[-1][1]["CLAUDE_CONFIG_DIR"] == str(tmp_path / "spare-login")  # type: ignore[attr-defined]
    assert len(api.sent()) == 1  # asked once


@needs_git
def test_an_unknown_fallback_account_is_a_config_error(git_repo: Path) -> None:
    repo = setup_repo(git_repo, config_text(extra="fallback_account: nobody\n"))
    with pytest.raises(ConfigError, match="fallback_account"):
        add(repo)


# ------------------------------------------------------------------------ Telegram and CLI


@needs_git
def test_queue_commands_from_the_phone(repo: Path) -> None:
    user = UserConfig.model_validate({"repos": {"demo": {"path": str(repo)}}})
    commands = Commands(user, lambda _: None)

    def say(text: str) -> str:
        reply = commands(text)
        assert reply is not None
        return reply[0]

    assert "Queued q1 (number 1): demo: add dark mode" in say("/task demo add dark mode")
    assert "is not running" in say("/task demo another")
    assert "Unknown repo" in say(f"/task {repo.name}x do it")
    assert "go on" not in say("/phase demo docs/none.md 1")
    assert say("/move q2 1") == "q2 is now number 1."
    assert say("/autoresume q2 off") == "q2: auto-resume off."
    listed = say("/queue")
    assert listed.index("q2") < listed.index("q1") and "no auto-resume" in listed
    assert say("/remove q1") == "Removed q1."
    assert "no queued item" in say("/remove q1")
    assert "Usage" in say("/task demo")
    assert "Usage" in say("/move q2 soon")
    assert "serve: not running" in say("/status")


@needs_git
def test_queue_commands_on_the_cli(repo: Path) -> None:
    runner = CliRunner()

    def call(*args: str) -> str:
        result = runner.invoke(app, ["queue", *args])
        assert result.exit_code == 0, result.output
        return result.output

    assert "queued q1" in call("add", "first", "--repo", str(repo))
    assert "queued q2" in call("add", "second", "--no-auto-resume", "--repo", str(repo))
    assert "now number 1" in call("move", "q2", "1")
    assert "auto-resume on" in call("auto-resume", "q2", "on")
    assert "starts next" in call("list")
    assert "removed q1" in call("remove", "q1")
    assert runner.invoke(app, ["queue", "remove", "q1"]).exit_code == 1
    assert runner.invoke(app, ["queue", "auto-resume", "q2", "maybe"]).exit_code == 1


def test_only_one_service() -> None:
    lock = acquire_service_lock()
    assert lock is not None
    try:
        assert service_line().startswith("serve: running")
        result = CliRunner().invoke(app, ["serve"])
        assert result.exit_code == 1 and "already running" in result.output
    finally:
        lock.release()


def test_a_real_worker_process_starts(tmp_path: Path) -> None:
    log = tmp_path / "logs" / "q7.log"
    child = spawn_worker("q7", log)
    deadline = time.monotonic() + 60
    while child.poll() is None and time.monotonic() < deadline:
        time.sleep(0.1)
    assert child.poll() == 1
    assert "no queue item q7" in log.read_text(encoding="utf-8", errors="replace")


@needs_git
def test_the_worker_leaves_your_checkout_alone(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = Harness(monkeypatch)
    harness.agents(*good_run())
    head = git(repo, "rev-parse", "HEAD")
    add(repo)
    harness.ticks(2)
    assert git(repo, "rev-parse", "HEAD") == head
    assert git(repo, "status", "--porcelain") == ""


@needs_git
def test_a_paused_codex_reviewer_is_waited_for(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    roles = "roles: {reviewer: {backend: codex, model: m}}\n"
    repo = setup_repo(git_repo, config_text(extra=roles))
    UsageLimits().record("default-codex", datetime.now() + timedelta(minutes=30))
    harness = Harness(monkeypatch)
    harness.agents(returns_plan(plan_of()), writes({"app.txt": "good"}), reviews())
    job = add(repo)
    harness.ticks(4)
    assert harness.started == [job]  # not restarted over and over while Codex is paused

    UsageLimits().retry_now("default-codex", datetime.now())
    harness.ticks(2)
    assert runs(repo)[0].phase == "ready_not_pushed"

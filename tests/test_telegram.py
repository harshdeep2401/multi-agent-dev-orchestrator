"""The gate's channels and the bot commands, against a fake Bot API. Nothing goes out."""

from __future__ import annotations

import json
import queue
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import orch.loop
from orch.bot import Commands
from orch.cli import app
from orch.gate import Console, Context, Gate
from orch.loop import run_task
from orch.notify import Notice, Notifier, make_notifier
from orch.notify.telegram import Inbox, Reply, TelegramClient, TelegramError
from orch.questions import TEXT_KEY, Option, Question, looks_like_secret, parse_reply
from orch.state import RunBusyError, RunStore
from orch.user_config import UserConfig, parse_user_config

from .conftest import needs_git
from .fakes import FakeBackend, factory_for, returns_plan
from .test_run import NOW, config_text, plan_of, setup_repo

ME = 42
TOKEN = "123456789:fake-token-fake-token-fake-token"  # noqa: S105 - not a real one


class FakeApi:
    """The Bot API: records what is sent, serves queued updates."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.updates: list[dict[str, Any]] = []
        self.next_id = 100
        self.on_send: list[Any] = []

    def __call__(self, url: str, body: bytes, timeout_s: float) -> bytes:
        assert url.startswith(f"https://api.telegram.org/bot{TOKEN}/")
        method, params = url.rsplit("/", 1)[1], json.loads(body)
        self.calls.append((method, params))
        result: Any = True
        if method == "sendMessage":
            self.next_id += 1
            result = {"message_id": self.next_id}
            if self.on_send:
                self.on_send.pop(0)(params, self.next_id)
        elif method == "getUpdates":
            result = [u for u in self.updates if u["update_id"] >= params["offset"]]
        return json.dumps({"ok": True, "result": result}).encode()

    def sent(self) -> list[str]:
        return [p["text"] for m, p in self.calls if m == "sendMessage"]

    def press(self, data: str, sender: int = ME) -> None:
        self.updates.append(
            {
                "update_id": len(self.updates) + 1,
                "callback_query": {
                    "id": "cb",
                    "data": data,
                    "from": {"id": sender},
                    "message": {"message_id": 1, "chat": {"id": sender}},
                },
            }
        )

    def say(self, text: str, *, reply_to: int = 0, sender: int = ME, date: float = 1000) -> None:
        message: dict[str, Any] = {
            "message_id": 500 + len(self.updates),
            "from": {"id": sender},
            "chat": {"id": sender},
            "date": date,
            "text": text,
        }
        if reply_to:
            message["reply_to_message"] = {"message_id": reply_to}
        self.updates.append({"update_id": len(self.updates) + 1, "message": message})


def make_inbox(tmp_path: Path, api: FakeApi, log: list[str]) -> Inbox:
    client = TelegramClient(TOKEN, api)
    return Inbox(tmp_path / "tg", client, ME, log.append, now=lambda: 1000.0)


def question(free_text: bool = True) -> Question:
    return Question(
        id="abcd1234",
        kind="retries",
        text="Step 1 still fails. What now?",
        options=[Option(key="retry", label="Try again"), Option(key="stop", label="Stop")],
        free_text=free_text,
        facts=["changed: app.py"],
    )


CONTEXT = Context("myapp", "20261212-090000-x", "P2 Export")


def gate_with(tmp_path: Path, api: FakeApi, log: list[str]) -> Gate:
    notifier = Notifier(log.append, telegram=TelegramClient(TOKEN, api), chat_id=ME)
    return Gate(log.append, notifier, inbox=make_inbox(tmp_path, api, log), sleep=lambda _: None)


# ----------------------------------------------------------------------- asking


def test_a_button_answers_its_question(tmp_path: Path) -> None:
    api = FakeApi()
    log: list[str] = []
    api.on_send.append(lambda params, _: api.press("q:abcd1234:2"))
    answer = gate_with(tmp_path, api, log).ask(question(), CONTEXT)

    assert answer is not None and (answer.key, answer.via) == ("stop", "telegram")
    _, sent = api.calls[0]
    assert sent["chat_id"] == ME
    assert "myapp: P2 Export" in sent["text"] and "run 20261212-090000-x" in sent["text"]
    assert "1. Try again (recommended)" in sent["text"]
    buttons = [row[0]["callback_data"] for row in sent["reply_markup"]["inline_keyboard"]]
    assert buttons == ["q:abcd1234:1", "q:abcd1234:2"]
    assert not list((tmp_path / "tg" / "pending").glob("*"))


def test_a_typed_answer_must_reply_to_the_question(tmp_path: Path) -> None:
    api = FakeApi()
    log: list[str] = []

    def answers(params: dict[str, Any], message_id: int) -> None:
        api.say("not a reply")
        api.say("use the old name", reply_to=message_id)

    api.on_send.append(answers)
    answer = gate_with(tmp_path, api, log).ask(question(), CONTEXT)

    assert answer is not None and (answer.key, answer.text) == (TEXT_KEY, "use the old name")
    assert any("reply to its message" in text for text in api.sent())


def test_only_you_are_obeyed_and_secrets_are_refused(tmp_path: Path) -> None:
    api = FakeApi()
    log: list[str] = []

    def answers(params: dict[str, Any], message_id: int) -> None:
        api.press("q:abcd1234:2", sender=7)
        api.say("postgres://admin:hunter2@db/x", reply_to=message_id)
        api.press("q:abcd1234:1")

    api.on_send.append(answers)
    answer = gate_with(tmp_path, api, log).ask(question(), CONTEXT)

    assert answer is not None and answer.key == "retry"
    assert any("ignored a Telegram update from user 7" in line for line in log)
    assert any("looks like a secret" in text for text in api.sent())
    kept = [p.read_text() for p in (tmp_path / "tg").rglob("*") if p.is_file()]
    assert not any("hunter2" in text for text in kept)


def test_buttons_only_question_rejects_text(tmp_path: Path) -> None:
    api = FakeApi()
    log: list[str] = []

    def answers(params: dict[str, Any], message_id: int) -> None:
        api.say("whatever", reply_to=message_id)

    def then_press(params: dict[str, Any], message_id: int) -> None:
        api.press("q:abcd1234:1")

    api.on_send += [answers, then_press]
    answer = gate_with(tmp_path, api, log).ask(question(free_text=False), CONTEXT)
    assert answer is not None and answer.key == "retry"
    assert "Please answer this one with its buttons." in api.sent()


def test_secrets_of_the_run_are_masked_in_messages(tmp_path: Path) -> None:
    api = FakeApi()
    log: list[str] = []
    asked = question().model_copy(update={"facts": ["Last problem: s3cret-value broke"]})
    api.on_send.append(lambda params, _: api.press("q:abcd1234:1"))
    context = Context("r", "i", "s", secrets=("s3cret-value",))
    gate_with(tmp_path, api, log).ask(asked, context)
    assert not any("s3cret-value" in text for text in api.sent())


def test_terminal_answers_and_nobody_to_ask() -> None:
    lines: queue.Queue[str] = queue.Queue()
    log: list[str] = []
    console = Console(read=lines.get)

    def echo(text: str) -> None:
        log.append(text)
        if "type a number" in text and len([x for x in log if "type a number" in x]) == 1:
            lines.put("9x")  # not an option and buttons-only: asked for again
            lines.put("2")

    gate = Gate(echo, Notifier(echo), console=console, sleep=lambda _: None)
    answer = gate.ask(question(free_text=False), CONTEXT)
    assert answer is not None and (answer.key, answer.via) == ("stop", "terminal")
    assert Gate(echo, Notifier(echo)).ask(question(), CONTEXT) is None


def test_parse_reply_and_secret_shapes() -> None:
    asked = question()
    assert parse_reply(asked, " 2 ", "t").key == "stop"  # type: ignore[union-attr]
    assert parse_reply(asked, "7", "t").key == TEXT_KEY  # type: ignore[union-attr]
    assert parse_reply(asked, "  ", "t") is None
    assert looks_like_secret("sk-ant-abcdefgh12345678")
    assert not looks_like_secret("see https://example.com/a@b")


# ----------------------------------------------------------------------- alerts


def test_alerts_go_to_telegram_and_ntfy_masked() -> None:
    api = FakeApi()
    log: list[str] = []
    posted: list[tuple[str, dict[str, str]]] = []
    telegram = TelegramClient(TOKEN, api)

    def ntfy(url: str, body: bytes, timeout_s: float) -> bytes:
        posted.append((url, json.loads(body)))
        return b'{"id": "x"}'

    notifier = Notifier(
        log.append, telegram=telegram, chat_id=ME, ntfy_topic="my-topic-abc", transport=ntfy
    )
    notifier.send(Notice("app", "run1", "P1 Über", f"Failed: {TOKEN} my-topic-abc hush-hush"),
                  ["hush-hush"])  # fmt: skip

    url, payload = posted[0]
    assert (url, payload["topic"]) == ("https://ntfy.sh", "my-topic-abc")
    assert payload["title"] == "app: P1 Über"
    for text in (api.sent()[0], payload["message"]):
        assert "run run1" in text
        assert not any(s in text for s in (TOKEN, "my-topic-abc", "hush-hush"))


def test_a_failing_channel_never_raises_or_shows_its_secret() -> None:
    def down(url: str, body: bytes, timeout_s: float) -> bytes:
        raise OSError(f"cannot reach {url}")

    log: list[str] = []
    notifier = Notifier(
        log.append, telegram=TelegramClient(TOKEN, down), chat_id=ME,
        ntfy_topic="https://push.example/secret-topic", transport=down,
    )  # fmt: skip
    notifier.send(Notice("a", "b", "c", "d"))
    assert len(log) == 2
    assert not any(TOKEN in line or "secret-topic" in line for line in log)
    with pytest.raises(TelegramError) as caught:
        TelegramClient(TOKEN, down).call("getMe", {})
    assert TOKEN not in str(caught.value)


def test_make_notifier_reads_only_the_environment() -> None:
    user = parse_user_config("telegram: {allowed_user_id: 5}\nntfy: {}\n")
    log: list[str] = []
    off = make_notifier(user, log.append, env={})
    assert off.telegram is None and not off.ntfy_topic and len(log) == 2
    on = make_notifier(user, log.append, env={"ORCH_TELEGRAM_TOKEN": TOKEN, "ORCH_NTFY_TOPIC": "t"})
    assert on.telegram is not None and (on.chat_id, on.ntfy_topic) == (5, "t")


# ----------------------------------------------------------------------- commands


def test_old_commands_are_not_carried_out(tmp_path: Path) -> None:
    api = FakeApi()
    log: list[str] = []
    ran: list[str] = []

    def record(text: str) -> Reply:
        ran.append(text)
        return "done", ()

    inbox = make_inbox(tmp_path, api, log)
    api.say("/push x", date=1)
    api.say("/status")
    inbox.pump(0, record)
    assert ran == ["/status"]
    assert api.sent()[0].startswith("Too old")
    inbox.pump(0, record)  # seen updates aren't handled twice
    assert ran == ["/status"]


@needs_git
def test_status_and_cancel_from_the_phone(git_repo: Path) -> None:
    repo = setup_repo(git_repo, config_text())
    ask = {"question": "Which?", "options": ["a", "b"], "recommendation": "a", "why": ""}
    outcome = run_task(
        repo, "Add export", echo=lambda _: None, clock=lambda: NOW,
        backend_factory=factory_for(FakeBackend(returns_plan(plan_of(open_questions=[ask])))),
    )  # fmt: skip
    run_id = outcome.state.run_id
    commands = Commands(UserConfig(), lambda _: None)  # found without being told the repo

    listed = commands("/status")
    assert listed is not None and run_id in listed[0] and "waiting_decision" in listed[0]
    detail = commands("/status@orch_bot add-export")
    assert detail is not None and "waiting for: Which?" in detail[0]
    assert f"orch resume {run_id}" in detail[0]

    confirm = commands("/cancel add-export")
    assert confirm is not None
    assert [data for _, data in confirm[1]] == [f"c:y:{run_id}", f"c:n:{run_id}"]
    assert all(len(data.encode()) <= 64 for _, data in confirm[1])
    assert commands(f"c:n:{run_id}") == ("Not cancelled.", ())
    assert RunStore(repo).load(run_id).phase == "waiting_decision"
    cancelled = commands(f"c:y:{run_id}")
    assert cancelled is not None and "cancelled" in cancelled[0]
    assert RunStore(repo).load(run_id).phase == "cancelled"

    for text, expected in [
        ("/help", "/push <run>"),
        ("/push nope", "no run"),
        ("/push", "Which run?"),
        (f"/push {run_id}", "only a finished"),
        ("/queue", "Unknown command"),
    ]:
        reply = commands(text)
        assert reply is not None and expected in reply[0], text


def test_one_process_per_run(tmp_path: Path) -> None:
    store = RunStore(tmp_path)
    state = store.create("t", base_branch="main", now=NOW, plan_only=False)
    assert not store.is_busy(state.run_id)
    held = store.lock(state.run_id)
    assert store.is_busy(state.run_id)
    with pytest.raises(RunBusyError):
        store.lock(state.run_id)
    held.release()
    assert not store.is_busy(state.run_id)


@needs_git
def test_resume_cancel_and_bot_commands(git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = setup_repo(git_repo, config_text())
    ask = {"question": "Which?", "options": ["a", "b"], "recommendation": "a", "why": ""}
    backend = FakeBackend(returns_plan(plan_of(open_questions=[ask])))
    monkeypatch.setattr(orch.loop, "make_backend", factory_for(backend))
    runner = CliRunner()
    first = runner.invoke(app, ["run", "add app", "--repo", str(repo)])
    assert first.exit_code == 3, first.output
    (run_id,) = RunStore(repo).list_ids()
    assert f"orch resume {run_id}" in first.output

    # With nobody at a terminal it stops again, without planning again.
    again = runner.invoke(app, ["resume", run_id, "--repo", str(repo)])
    assert again.exit_code == 3, again.output
    assert "Which?" in again.output and len(backend.requests) == 1

    kept = runner.invoke(app, ["cancel", run_id, "--repo", str(repo)], input="n\n")
    assert kept.exit_code == 1
    done = runner.invoke(app, ["cancel", run_id, "--yes", "--repo", str(repo)])
    assert "cancelled" in done.output
    assert runner.invoke(app, ["resume", "nope", "--repo", str(repo)]).exit_code == 1

    no_telegram = runner.invoke(app, ["bot", "--repo", str(repo)])
    assert no_telegram.exit_code == 1 and "telegram" in no_telegram.output
    assert Commands(UserConfig(), lambda _: None)("c:") is not None  # reported, not raised

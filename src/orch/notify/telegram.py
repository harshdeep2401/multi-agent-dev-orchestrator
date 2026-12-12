"""The Telegram Bot API over HTTPS, and the one inbox every orch process shares.

Checked against https://core.telegram.org/bots/api (2026-12-12). The bot token is part of the
request URL, so no error message ever includes the URL.

Telegram lets only one caller use ``getUpdates`` at a time, so the processes of one user share
an inbox folder: whoever holds the lock polls, and files each answer under its question's id.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from orch.logging_utils import redact
from orch.questions import looks_like_secret

API_URL = "https://api.telegram.org"
# The API's limits: characters in a message, and bytes of a button's payload.
MAX_MESSAGE_CHARS = 4096
MAX_CALLBACK_BYTES = 64
MAX_BUTTON_CHARS = 60
# On top of the long-poll wait, for the request itself.
REQUEST_TIMEOUT_S = 20
# A command sent longer ago than this (nobody was listening) is not carried out.
COMMAND_MAX_AGE_S = 15 * 60
# Button payload of an answer: "q:<question id>:<option number>".
ANSWER_PREFIX = "q:"

# (label, payload) per button, one button per row.
Buttons = Sequence[tuple[str, str]]
Reply = tuple[str, Buttons]
# Gets a command ("/status") or a command button's payload, returns what to send back.
CommandHandler = Callable[[str], Reply | None]
# (url, JSON body, timeout) -> response body.
Transport = Callable[[str, bytes, float], bytes]


class TelegramError(Exception):
    """A Bot API call failed."""


def http_post(url: str, body: bytes, timeout_s: float) -> bytes:
    request = urllib.request.Request(  # noqa: S310 - https URLs built by orch
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:  # noqa: S310
            return bytes(response.read())
    except urllib.error.HTTPError as exc:
        return bytes(exc.read())  # the API explains its errors in the body


class TelegramClient:
    def __init__(self, token: str, transport: Transport = http_post) -> None:
        self.token = token
        self.transport = transport

    def call(self, method: str, params: dict[str, Any], wait_s: float = 0) -> Any:
        url = f"{API_URL}/bot{self.token}/{method}"
        try:
            raw = self.transport(
                url, json.dumps(params).encode("utf-8"), wait_s + REQUEST_TIMEOUT_S
            )
            answer = json.loads(raw)
            if answer.get("ok"):
                return answer.get("result")
            problem = str(answer.get("description", "no description"))
        except (OSError, ValueError, AttributeError) as exc:
            problem = f"{type(exc).__name__}: {exc}"
        raise TelegramError(f"Telegram {method} failed: {redact(problem, [self.token])}")

    def send(self, chat_id: int, text: str, buttons: Buttons = ()) -> int:
        """Send a message; returns its id."""
        params: dict[str, Any] = {"chat_id": chat_id, "text": text[:MAX_MESSAGE_CHARS]}
        if buttons:
            rows = []
            for label, data in buttons:
                if len(data.encode("utf-8")) > MAX_CALLBACK_BYTES:
                    raise TelegramError(f"button payload too long: {data!r}")
                rows.append([{"text": label[:MAX_BUTTON_CHARS], "callback_data": data}])
            params["reply_markup"] = {"inline_keyboard": rows}
        result = self.call("sendMessage", params)
        return int(result["message_id"])

    def updates(self, offset: int, wait_s: int) -> list[dict[str, Any]]:
        params = {
            "offset": offset,
            "timeout": wait_s,
            "allowed_updates": ["message", "callback_query"],
        }
        return list(self.call("getUpdates", params, wait_s=wait_s))


class Inbox:
    """Updates from your chat, shared by every orch process of this user."""

    def __init__(
        self,
        root: Path,
        client: TelegramClient,
        allowed_user_id: int,
        echo: Callable[[str], None],
        *,
        secrets: Sequence[str] = (),
        now: Callable[[], float] = time.time,
    ) -> None:
        self.root = root
        self.client = client
        self.user_id = allowed_user_id
        self.echo = echo
        self.secrets = (client.token, *secrets)
        self.now = now

    # ------------------------------------------------------------- questions

    def _pending(self, question_id: str) -> Path:
        return self.root / "pending" / f"{question_id}.json"

    def _answer(self, question_id: str) -> Path:
        return self.root / "answers" / f"{question_id}.json"

    def register(self, question_id: str, message_id: int | None = None) -> None:
        """An open question: its buttons, or a reply to one of its messages, answer it."""
        path = self._pending(question_id)
        known = self._read(path) or {"messages": []}
        added = [] if message_id is None else [message_id]
        self._write(path, {"messages": [*known["messages"], *added]})

    def take(self, question_id: str) -> dict[str, Any] | None:
        """The answer filed for this question: {"option": n} or {"text": ...}."""
        path = self._answer(question_id)
        found = self._read(path)
        path.unlink(missing_ok=True)
        return found

    def close(self, question_id: str) -> None:
        self._pending(question_id).unlink(missing_ok=True)
        self._answer(question_id).unlink(missing_ok=True)

    @staticmethod
    def _read(path: Path) -> dict[str, Any] | None:
        try:
            return dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return None

    @staticmethod
    def _write(path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data), encoding="utf-8")
        temporary.replace(path)

    # --------------------------------------------------------------- polling

    def pump(self, wait_s: int, on_command: CommandHandler | None = None) -> bool:
        """One ``getUpdates``, if no other process is polling. False if one is."""
        self.root.mkdir(parents=True, exist_ok=True)
        lock = FileLock(self.root / "poll.lock")
        try:
            lock.acquire(timeout=0)
        except Timeout:
            return False
        try:
            offset_file = self.root / "offset"
            stored = self._read(offset_file) or {"offset": 0}
            for update in self.client.updates(int(stored["offset"]), wait_s):
                # Saved first: a command is carried out at most once.
                self._write(offset_file, {"offset": int(update["update_id"]) + 1})
                try:
                    self._handle(update, on_command)
                except TelegramError as exc:
                    self.echo(f"orch: {exc}")
        finally:
            lock.release()
        return True

    def _handle(self, update: dict[str, Any], on_command: CommandHandler | None) -> None:
        button = update.get("callback_query")
        message = button.get("message") if button else update.get("message")
        sender = (button or message or {}).get("from", {}).get("id")
        chat = (message or {}).get("chat", {})
        # Only you, and only in your private chat with the bot.
        if sender != self.user_id or chat.get("id") != self.user_id:
            self.echo(f"orch: ignored a Telegram update from user {sender}")
            return
        if button:
            self._button(button, on_command)
        elif message:
            self._message(message, on_command)

    def _button(self, button: dict[str, Any], on_command: CommandHandler | None) -> None:
        data = str(button.get("data", ""))
        note = "OK"
        if data.startswith(ANSWER_PREFIX):
            question_id, _, number = data.removeprefix(ANSWER_PREFIX).partition(":")
            if number.isdigit() and self._is_open(question_id):
                self._write(self._answer(question_id), {"option": int(number)})
                note = "Recorded"
            else:
                note = "That question is closed"
        elif on_command is not None:
            self._respond(on_command(data))
        self.client.call("answerCallbackQuery", {"callback_query_id": button["id"], "text": note})

    def _is_open(self, question_id: str) -> bool:
        return question_id.isalnum() and self._pending(question_id).is_file()

    def _message(self, message: dict[str, Any], on_command: CommandHandler | None) -> None:
        text = str(message.get("text", "")).strip()
        if looks_like_secret(text, self.secrets):
            self.client.send(
                self.user_id,
                "That looks like a secret, so I did not use or store it. Rotate it: it has been "
                "sent through a chat. Set values in the .env file on the PC.",
            )
            return
        if text.startswith("/"):
            if self.now() - float(message.get("date", 0)) > COMMAND_MAX_AGE_S:
                self.client.send(self.user_id, f"Too old, send it again: {text[:100]}")
            elif on_command is not None:
                self._respond(on_command(text))
            return
        replied = message.get("reply_to_message", {}).get("message_id")
        question_id = self._question_for(replied)
        if question_id and text:
            self._write(self._answer(question_id), {"text": text})
        else:
            self.client.send(
                self.user_id, "To answer a question, reply to its message. Commands: /help"
            )

    def _question_for(self, message_id: object) -> str | None:
        for path in (self.root / "pending").glob("*.json"):
            if message_id in (self._read(path) or {}).get("messages", []):
                return path.stem
        return None

    def _respond(self, reply: Reply | None) -> None:
        if reply is not None:
            text, buttons = reply
            self.client.send(self.user_id, redact(text, self.secrets), buttons)

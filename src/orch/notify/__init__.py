"""Alerts that need no answer. Every one names its run, and is masked before it leaves.

Channels: the console (always), Telegram and ntfy (when the user config names them and their
environment variable is set). A channel that fails is reported and never stops a run.
Questions that need an answer go through ``orch.gate``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from orch.logging_utils import redact
from orch.notify.telegram import TelegramClient, TelegramError, Transport, http_post
from orch.user_config import UserConfig

NTFY_URL = "https://ntfy.sh"
# ntfy turns longer messages into attachments.
MAX_NTFY_CHARS = 4000


@dataclass(frozen=True)
class Notice:
    # Which repo and run: only a channel decides where that goes.
    repo: str
    run_id: str
    # The phase or task.
    subject: str
    # Summaries, file names, counts and links only: never code, diffs or logs.
    text: str

    def title(self) -> str:
        return f"{self.repo}: {self.subject}"

    def body(self) -> str:
        return f"{self.text}\nrun {self.run_id}"


class Notifier:
    def __init__(
        self,
        echo: Callable[[str], None],
        *,
        telegram: TelegramClient | None = None,
        chat_id: int = 0,
        ntfy_topic: str = "",
        transport: Transport = http_post,
    ) -> None:
        self.echo = echo
        self.telegram = telegram
        self.chat_id = chat_id
        self.ntfy_topic = ntfy_topic
        self.transport = transport

    def secrets(self) -> list[str]:
        """The channels' own secrets, so they are masked too."""
        token = self.telegram.token if self.telegram else ""
        return [v for v in (token, self.ntfy_topic) if v]

    def send(self, notice: Notice, secrets: Iterable[str] = ()) -> None:
        """To every channel but the console, which has already said it."""
        masked = [*secrets, *self.secrets()]
        title = redact(notice.title(), masked)
        body = redact(notice.body(), masked)
        if self.telegram:
            try:
                self.telegram.send(self.chat_id, f"{title}\n{body}")
            except TelegramError as exc:
                self.echo(f"orch: {exc}")
        if self.ntfy_topic:
            self._ntfy(title, body)

    def _ntfy(self, title: str, body: str) -> None:
        # The topic may be a full URL (your own server). Published as JSON, so any title works.
        server, topic = NTFY_URL, self.ntfy_topic
        if topic.startswith(("https://", "http://")):
            server, _, topic = topic.rstrip("/").rpartition("/")
        payload = {"topic": topic, "title": title, "message": body[:MAX_NTFY_CHARS]}
        try:
            answer = json.loads(self.transport(server, json.dumps(payload).encode("utf-8"), 20))
            if "error" in answer:
                self.echo(f"orch: ntfy refused the alert: {redact(str(answer['error']), [topic])}")
        except (OSError, ValueError, TypeError) as exc:
            # The error text may hold the topic, which is a secret.
            self.echo(f"orch: ntfy alert failed ({type(exc).__name__})")


def make_notifier(
    user: UserConfig, echo: Callable[[str], None], env: Mapping[str, str] | None = None
) -> Notifier:
    """The channels of the user config. Secrets come from the environment, never a repo."""
    env = os.environ if env is None else env
    telegram: TelegramClient | None = None
    if user.telegram:
        token = env.get(user.telegram.token_env, "")
        if token:
            telegram = TelegramClient(token)
        else:
            echo(f"orch: Telegram is off: {user.telegram.token_env} is not set")
    topic = env.get(user.ntfy.topic_env, "") if user.ntfy else ""
    if user.ntfy and not topic:
        echo(f"orch: ntfy is off: {user.ntfy.topic_env} is not set")
    return Notifier(
        echo,
        telegram=telegram,
        chat_id=user.telegram.allowed_user_id if user.telegram else 0,
        ntfy_topic=topic,
    )

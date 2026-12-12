"""Asking you: in the terminal, on Telegram, or both, whichever answers first.

``ask`` returns None when there is nobody to ask (no terminal and no Telegram); the run then
stops with its question saved, and ``orch resume`` asks it again.
"""

from __future__ import annotations

import queue
import sys
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from orch.logging_utils import redact
from orch.notify import Notice, Notifier
from orch.notify.telegram import ANSWER_PREFIX, CommandHandler, Inbox, TelegramError
from orch.questions import TEXT_KEY, Answer, Question, looks_like_secret, parse_reply
from orch.user_config import user_state_dir

# Long-poll length; short with a terminal open, so a typed answer is picked up quickly.
POLL_WITH_CONSOLE_S = 2
POLL_ALONE_S = 25
# After a failed Telegram call, or while another process is polling.
RETRY_S = 10.0
IDLE_S = 0.5

REFUSED_NOTE = (
    "orch: that looks like a secret, so it was not used or stored. Rotate it if it was real."
)


@dataclass(frozen=True)
class Context:
    """Which run is asking."""

    repo: str
    run_id: str
    subject: str
    # Masked in everything sent, and refused in answers.
    secrets: tuple[str, ...] = ()
    # Raises if the run has been cancelled.
    check_cancelled: Callable[[], None] = field(default=lambda: None)


class Asker(Protocol):
    def ask(self, question: Question, context: Context) -> Answer | None: ...


class Console:
    """Lines typed in the terminal, read on a background thread so Telegram can be polled too."""

    def __init__(self, read: Callable[[], str] = input) -> None:
        self.read = read
        self.lines: queue.Queue[str] = queue.Queue()
        self.closed = False
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Begin reading; drops anything typed before the question was shown."""
        while not self.lines.empty():
            self.lines.get_nowait()
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def _run(self) -> None:
        while True:
            try:
                self.lines.put(self.read())
            except (EOFError, OSError):
                self.closed = True
                return

    def poll(self) -> str | None:
        try:
            return self.lines.get_nowait()
        except queue.Empty:
            return None


def interactive_console() -> Console | None:
    """A console, if there is a person at a terminal."""
    if sys.stdin is None or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    return Console()


def render_console(question: Question) -> list[str]:
    lines = [f"orch: your decision: {question.text}"]
    if question.why:
        lines.append(f"      why: {question.why}")
    lines += [f"      {fact}" for fact in question.facts]
    for number, option in enumerate(question.options, 1):
        mark = " (recommended)" if number == 1 else ""
        detail = f": {option.detail}" if option.detail else ""
        lines.append(f"  {number}. {option.label}{mark}{detail}")
    own = ", or your own answer" if question.free_text else ""
    lines.append(f"orch: type a number{own}, then Enter")
    return lines


def render_message(question: Question, context: Context) -> str:
    """Enough to decide from a phone (spec §9.1)."""
    lines = [f"{context.repo}: {context.subject}", f"run {context.run_id}", "", question.text]
    if question.why:
        lines.append(f"Why: {question.why}")
    lines += ["", *(f"- {fact}" for fact in question.facts)]
    for number, option in enumerate(question.options, 1):
        mark = " (recommended)" if number == 1 else ""
        detail = f": {option.detail}" if option.detail else ""
        lines.append(f"{number}. {option.label}{mark}{detail}")
    if question.free_text:
        lines += ["", "Or reply to this message with your own answer."]
    return "\n".join(lines)


class Gate:
    def __init__(
        self,
        echo: Callable[[str], None],
        notifier: Notifier,
        *,
        console: Console | None = None,
        inbox: Inbox | None = None,
        on_command: CommandHandler | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.echo = echo
        self.notifier = notifier
        self.console = console
        self.inbox = inbox
        self.on_command = on_command
        self.sleep = sleep

    def ask(self, question: Question, context: Context) -> Answer | None:
        sent = self._send(question, context)
        self._alert(question, context, sent)
        if not sent and self.console is None:
            return None
        if self.console is not None:
            self.console.start()
            for line in render_console(question):
                self.echo(redact(line, context.secrets))
        elif sent:
            self.echo(f"orch: waiting for your answer on Telegram: {question.text}")
        answer = self._wait(question, context, sent)
        if self.inbox is not None:
            self.inbox.close(question.id)
        if answer is not None:
            self.echo(f"orch: answered ({answer.via}): {answer.text}")
        return answer

    def _send(self, question: Question, context: Context) -> bool:
        if self.inbox is None:
            return False
        buttons = [
            (option.label, f"{ANSWER_PREFIX}{question.id}:{n}")
            for n, option in enumerate(question.options, 1)
        ]
        masked = [*context.secrets, *self.notifier.secrets()]
        text = redact(render_message(question, context), masked)
        self.inbox.register(question.id)
        try:
            message_id = self.inbox.client.send(self.inbox.user_id, text, buttons)
        except TelegramError as exc:
            self.echo(f"orch: {exc}")
            return False
        self.inbox.register(question.id, message_id)
        return True

    def _alert(self, question: Question, context: Context, sent: bool) -> None:
        """The one-way channels hear that a run is waiting."""
        if not self.notifier.ntfy_topic:
            return
        Notifier(
            self.echo, ntfy_topic=self.notifier.ntfy_topic, transport=self.notifier.transport
        ).send(
            Notice(context.repo, context.run_id, context.subject, f"Needs you: {question.text}"),
            context.secrets,
        )

    def _wait(self, question: Question, context: Context, sent: bool) -> Answer | None:
        inbox = self.inbox if sent else None
        while True:
            context.check_cancelled()
            if self.console is not None:
                answer = self._from_console(question, context)
                if answer is not None:
                    return answer
                if self.console.closed and inbox is None:
                    return None
            if inbox is None:
                self.sleep(IDLE_S)
                continue
            try:
                polled = inbox.pump(
                    POLL_WITH_CONSOLE_S if self.console else POLL_ALONE_S, self.on_command
                )
            except TelegramError as exc:
                self.echo(f"orch: {exc}")
                self.sleep(RETRY_S)
                continue
            answer = self._from_inbox(question, context, inbox)
            if answer is not None:
                return answer
            if not polled:
                self.sleep(IDLE_S)

    def _from_console(self, question: Question, context: Context) -> Answer | None:
        line = self.console.poll() if self.console else None
        if line is None:
            return None
        if looks_like_secret(line, context.secrets):
            self.echo(REFUSED_NOTE)
            return None
        answer = parse_reply(question, line, "terminal")
        if answer is None:
            self.echo(f"orch: type a number from 1 to {len(question.options)}")
        return answer

    def _from_inbox(self, question: Question, context: Context, inbox: Inbox) -> Answer | None:
        found = inbox.take(question.id)
        if found is None:
            return None
        if "option" in found:
            number = found["option"]
            if not 1 <= number <= len(question.options):
                return None
            option = question.options[number - 1]
            return Answer(key=option.key, text=option.label, via="telegram")
        text = str(found.get("text", ""))
        if looks_like_secret(text, context.secrets):
            self._say(inbox, REFUSED_NOTE)
            return None
        answer = parse_reply(question, text, "telegram")
        if answer is None:
            self._say(inbox, "Please answer this one with its buttons.")
        elif answer.key == TEXT_KEY:
            self._say(inbox, f"Recorded: {answer.text[:200]}")
        return answer

    def _say(self, inbox: Inbox, text: str) -> None:
        try:
            inbox.client.send(inbox.user_id, text)
        except TelegramError as exc:
            self.echo(f"orch: {exc}")


def telegram_root() -> Path:
    return user_state_dir() / "telegram"


def make_gate(
    echo: Callable[[str], None],
    notifier: Notifier,
    on_command: CommandHandler | None = None,
    secrets: Iterable[str] = (),
) -> Gate:
    inbox = None
    if notifier.telegram is not None:
        inbox = Inbox(
            telegram_root(),
            notifier.telegram,
            notifier.chat_id,
            echo,
            secrets=[*notifier.secrets(), *secrets],
        )
    return Gate(echo, notifier, console=interactive_console(), inbox=inbox, on_command=on_command)

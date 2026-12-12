"""What orch asks you, what you answered, and what of it is kept. Plain data, no I/O."""

from __future__ import annotations

import re
import secrets
from collections.abc import Iterable, Sequence
from datetime import datetime

from pydantic import BaseModel, ConfigDict

from orch.logging_utils import redact

# An answer in your own words, not one of the options.
TEXT_KEY = "text"

# Credentials with no fixed shape: a password inside a URL.
_URL_PASSWORD = re.compile(r"\w+://[^/\s:@]+:[^/\s@]+@")


class Option(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    key: str
    label: str
    # What happens if it is chosen, in one line.
    detail: str = ""


class Question(BaseModel):
    """One decision. ``options[0]`` is the recommendation."""

    model_config = ConfigDict(extra="forbid")

    id: str
    kind: str
    # What it is about, e.g. the step's label; with ``kind`` and ``text`` it identifies it.
    topic: str = ""
    text: str
    why: str = ""
    options: list[Option]
    free_text: bool = True
    # File names, counts, issue titles. Never code, diffs or logs: this goes to your phone.
    facts: list[str] = []
    # Why the run stopped, if the question can't be asked now.
    stop_reason: str = ""

    def same_as(self, other: Question) -> bool:
        return (self.kind, self.topic, self.text) == (other.kind, other.topic, other.text)

    def option(self, key: str) -> Option | None:
        return next((o for o in self.options if o.key == key), None)


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    # An option's key, or TEXT_KEY.
    key: str
    text: str = ""
    # "terminal" or "telegram".
    via: str = ""


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    at: datetime
    kind: str
    question: str
    answer: str
    why: str = ""
    # Recorded in the plan's Decisions table (limits and the push gate are not).
    keep: bool = True
    # The plan or review round the question came from.
    round: int = 0


def question_id() -> str:
    """Short and unguessable: it goes into a Telegram button's 64-byte payload."""
    return secrets.token_hex(4)


def looks_like_secret(text: str, known: Iterable[str] = ()) -> bool:
    return redact(text, known) != text or bool(_URL_PASSWORD.search(text))


def parse_reply(question: Question, reply: str, via: str) -> Answer | None:
    """A typed reply: an option's number, or your own words. None if it can't be used."""
    text = reply.strip()
    if not text:
        return None
    if text.isdigit() and 1 <= int(text) <= len(question.options):
        option = question.options[int(text) - 1]
        return Answer(key=option.key, text=option.label, via=via)
    if not question.free_text:
        return None
    return Answer(key=TEXT_KEY, text=text, via=via)


def render_decisions(decisions: Sequence[Decision]) -> str:
    """For the agents' prompts: what you have settled during this run."""
    if not decisions:
        return ""
    lines = [f"- {d.question} -> {d.answer}" for d in decisions if d.keep]
    if not lines:
        return ""
    return "\n\n## Decisions the user made during this run (settled)\n" + "\n".join(lines)

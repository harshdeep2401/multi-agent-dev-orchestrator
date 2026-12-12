"""Every question orch can ask: its options (recommendation first) and what each one does."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence

from orch.budget import BudgetExceededError
from orch.plan import OpenQuestion
from orch.questions import Option, Question, question_id

MAX_FACT_CHARS = 200
MAX_FACTS = 12

STOP = Option(key="stop", label="Stop the run", detail="branch and worktree are kept")


def _facts(facts: Iterable[str]) -> list[str]:
    shown = [" ".join(f.split())[:MAX_FACT_CHARS] for f in facts if f.strip()]
    if len(shown) <= MAX_FACTS:
        return shown
    return [*shown[:MAX_FACTS], f"... and {len(shown) - MAX_FACTS} more"]


def _make(
    kind: str,
    text: str,
    options: list[Option],
    *,
    topic: str = "",
    why: str = "",
    facts: Iterable[str] = (),
    free_text: bool = True,
    stop_reason: str = "",
) -> Question:
    return Question(
        id=question_id(),
        kind=kind,
        topic=topic,
        text=text,
        why=why,
        options=options,
        free_text=free_text,
        facts=_facts(facts),
        stop_reason=stop_reason or text,
    )


def open_question(
    asked: OpenQuestion, *, kind: str, topic: str = "", stop_reason: str = ""
) -> Question:
    """A planner's or reviewer's question, with its recommendation moved to the front."""
    wanted = asked.recommendation.strip().casefold()
    first = next((o for o in asked.options if o.strip().casefold() == wanted), None)
    ordered = [first or asked.recommendation, *(o for o in asked.options if o != first)]
    options = [Option(key=f"o{n}", label=text) for n, text in enumerate(ordered, 1)]
    return _make(kind, asked.question, options, topic=topic, why=asked.why, stop_reason=stop_reason)


def protected_in_plan(files: Sequence[str], *, allowable: bool, topic: str) -> Question:
    shown = ", ".join(files)
    options = [Option(key="replan", label="Plan again without them", detail="one planner call")]
    if allowable:
        options.append(
            Option(key="allow", label="Allow this run to change them", detail="for this run only")
        )
    return _make(
        "protected_plan",
        f"The plan would change protected paths ({shown}). What now?",
        [*options, STOP],
        topic=topic,
        stop_reason=f"the plan would change protected paths ({shown})",
    )


def protected_change(name: str, hits: Mapping[str, str], *, allowable: bool) -> Question:
    paths = ", ".join(hits)
    options = [
        Option(key="undo", label="Undo those changes", detail="put the files back and go on")
    ]
    if allowable:
        options.append(
            Option(key="allow", label="Keep them", detail="this run may change these files")
        )
    shown = ", ".join(f"{path} (matches {pattern})" for path, pattern in hits.items())
    return _make(
        "protected_change",
        f"{name} changed protected paths: {paths}. What now?",
        [*options, STOP],
        topic=name,
        facts=[f"{path} matches {pattern}" for path, pattern in hits.items()],
        stop_reason=f"{name} changed protected paths: {shown}; nothing was committed",
    )


def retries(name: str, label: str, attempts: int, problem: str, files: Sequence[str]) -> Question:
    last = (problem or "no details").splitlines()[0]
    return _make(
        "retries",
        f"{name} still fails after {attempts} attempt(s). What now?",
        [
            Option(key="retry", label="Try again", detail="reply with a hint to pass it on"),
            Option(key="skip", label="Skip it", detail="discard its uncommitted changes, go on"),
            STOP,
        ],
        topic=label,
        facts=[f"Last problem: {last}", *(f"changed: {f}" for f in files)],
        stop_reason=(
            f"{name} still fails after {attempts} attempt(s); nothing of it was committed. "
            f"Last problem: {last}"
        ),
    )


def review_limit(titles: Sequence[str], rounds: int, total: int) -> Question:
    joined = "; ".join(titles)
    return _make(
        "review_limit",
        f"The reviewer still requests changes after {rounds} fix round(s). What now?",
        [
            Option(key="more", label="One more fix round", detail="coder, tests, a new review"),
            Option(key="accept", label="Accept it as it is", detail="the PR lists the issues"),
            STOP,
        ],
        topic=f"round{total}",
        facts=titles,
        stop_reason=(f"the reviewer still requests changes after {rounds} fix round(s): {joined}"),
    )


def limit(exc: BudgetExceededError, more: str) -> Question:
    return _make(
        "limit",
        f"A limit was reached: {exc}. What now?",
        [STOP, Option(key="more", label=f"Allow {more} more", detail="and carry on")],
        topic=exc.limit,
        free_text=False,
        stop_reason=str(exc),
    )


def push(branch: str, facts: Iterable[str]) -> Question:
    return _make(
        "push",
        "Branch ready. Push it and open the PR?",
        [
            Option(key="push", label="Push and open the PR", detail="nothing is merged"),
            Option(key="later", label="Not now", detail="`orch push` or /push later"),
        ],
        topic=branch,
        facts=facts,
        free_text=False,
    )

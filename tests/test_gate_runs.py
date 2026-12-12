"""The gate inside a run: every question, what each answer does, and resume. Git is real."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from orch.gate import Context
from orch.loop import RunOutcome, cancel_run, resume_run, run_task
from orch.questions import TEXT_KEY, Answer, Question
from orch.state import RunStore, StateError

from .conftest import git, needs_git, py_cmd
from .fakes import FakeBackend, factory_for, fails, returns_plan, reviews, writes
from .test_run import CHECK, NOW, config_text, log_of, plan_of, setup_repo, worktree

pytestmark = needs_git

QUESTION = {"question": "Which format?", "options": ["b", "a"], "recommendation": "a", "why": "w"}


class Asker:
    """Answers each question with the next key (or own text); None means nobody answers."""

    def __init__(self, *answers: str | None) -> None:
        self.answers = list(answers)
        self.asked: list[Question] = []

    def ask(self, question: Question, context: Context) -> Answer | None:
        self.asked.append(question)
        assert self.answers, f"unexpected question: {question.text}"
        wanted = self.answers.pop(0)
        if wanted is None:
            return None
        option = question.option(wanted)
        if option is None:
            return Answer(key=TEXT_KEY, text=wanted, via="test")
        return Answer(key=option.key, text=option.label, via="test")


@pytest.fixture
def repo(git_repo: Path) -> Path:
    return setup_repo(git_repo, config_text())


def run(repo: Path, backend: FakeBackend, asker: Asker | None = None) -> RunOutcome:
    return run_task(
        repo, "Add CSV export", echo=lambda _: None, clock=lambda: NOW,
        backend_factory=factory_for(backend), asker=asker,
    )  # fmt: skip


def resume(
    repo: Path, outcome: RunOutcome, backend: FakeBackend, asker: Asker | None = None
) -> RunOutcome:
    return resume_run(
        repo, outcome.state.run_id, echo=lambda _: None, clock=lambda: NOW,
        backend_factory=factory_for(backend), asker=asker,
    )  # fmt: skip


def decisions(outcome: RunOutcome) -> list[tuple[str, str]]:
    return [(d.kind, d.answer) for d in outcome.state.decisions]


# ------------------------------------------------------------------ the plan gate


def test_answers_go_into_a_new_plan_and_the_coder(repo: Path) -> None:
    backend = FakeBackend(
        returns_plan(plan_of(open_questions=[QUESTION])),
        returns_plan(plan_of()),
        writes({"app.txt": "good"}),
        reviews(),
    )
    asker = Asker("o2")
    outcome = run(repo, backend, asker)

    assert outcome.ok, outcome.reason
    # The recommendation is offered first.
    assert [o.label for o in asker.asked[0].options] == ["a", "b"]
    assert "Which format? -> b" in backend.requests[1].prompt
    assert "Which format? -> b" in backend.requests[2].prompt
    assert decisions(outcome) == [("question", "b")]
    text = RunStore(repo).path(outcome.state.run_id, "decisions.md").read_text(encoding="utf-8")
    assert "Which format?" in text and "answer: b" in text


def test_unanswered_question_is_asked_again_on_resume(repo: Path) -> None:
    first = run(repo, FakeBackend(returns_plan(plan_of(open_questions=[QUESTION]))), Asker(None))
    assert first.state.phase == "waiting_decision"
    assert first.state.pending is not None

    asker = Asker("o1")
    backend = FakeBackend(returns_plan(plan_of()), writes({"app.txt": "good"}), reviews())
    second = resume(repo, first, backend, asker)

    assert second.ok, second.reason
    assert asker.asked[0].id == first.state.pending.id  # an old button still counts
    assert second.state.pending is None
    # The saved plan was used to ask; only the new plan cost a call.
    assert len(backend.requests) == 3


def test_protected_plan_can_be_allowed(repo: Path) -> None:
    steps = [{**plan_of()["steps"][0], "files": ["ci/build.yml"]}]
    backend = FakeBackend(
        returns_plan(plan_of(steps=steps)),
        writes({"app.txt": "good", "ci/build.yml": "x"}),
        reviews(),
    )
    outcome = run(repo, backend, Asker("allow"))
    assert outcome.ok, outcome.reason
    assert outcome.state.allowed_paths == ["ci/build.yml"]
    assert "allowed this run to change: `ci/build.yml`" in backend.requests[1].prompt


def test_protected_plan_can_be_planned_again(repo: Path) -> None:
    steps = [{**plan_of()["steps"][0], "files": ["ci/build.yml"]}]
    backend = FakeBackend(
        returns_plan(plan_of(steps=steps)),
        returns_plan(plan_of()),
        writes({"app.txt": "good"}),
        reviews(),
    )
    outcome = run(repo, backend, Asker("replan"))
    assert outcome.ok, outcome.reason
    assert "Plan again without them" in backend.requests[1].prompt


def test_orchs_own_files_can_never_be_allowed(repo: Path) -> None:
    steps = [{**plan_of()["steps"][0], "files": ["AGENTS.md"]}]
    asker = Asker("stop")
    outcome = run(repo, FakeBackend(returns_plan(plan_of(steps=steps))), asker)
    assert [o.key for o in asker.asked[0].options] == ["replan", "stop"]
    assert outcome.state.phase == "cancelled"


# ------------------------------------------------------------------ protected changes


def test_protected_change_can_be_undone(repo: Path) -> None:
    backend = FakeBackend(
        returns_plan(plan_of()),
        writes({"app.txt": "good", "ci/build.yml": "x", "AGENTS.md": "mine"}),
        writes({}),
        reviews(),
    )
    asker = Asker("undo")
    outcome = run(repo, backend, asker)

    assert outcome.ok, outcome.reason
    assert [o.key for o in asker.asked[0].options] == ["undo", "stop"]  # AGENTS.md among them
    assert not (worktree(outcome) / "ci" / "build.yml").exists()
    assert (worktree(outcome) / "AGENTS.md").read_text() == "Keep functions small.\n"
    assert "They have been put back" in backend.requests[2].prompt


def test_protected_change_can_be_kept(repo: Path) -> None:
    backend = FakeBackend(
        returns_plan(plan_of()), writes({"app.txt": "good", "ci/build.yml": "x"}), reviews()
    )
    outcome = run(repo, backend, Asker("allow"))
    assert outcome.ok, outcome.reason
    assert "ci/build.yml" in git(worktree(outcome), "show", "--stat", "HEAD")
    assert decisions(outcome)[0][0] == "protected_change"


# ------------------------------------------------------------------ retries used up


def one_try(git_repo: Path, extra: str = "") -> Path:
    limits = "limits: {max_fix_attempts_per_step: 0}\n"
    return setup_repo(git_repo, config_text(extra=limits + extra))


def test_retry_with_a_hint(git_repo: Path) -> None:
    repo = one_try(git_repo)
    backend = FakeBackend(
        returns_plan(plan_of()), writes({"app.txt": "bad"}), writes({"app.txt": "good"}), reviews()
    )
    asker = Asker("write the word good")
    outcome = run(repo, backend, asker)

    assert outcome.ok, outcome.reason
    retry = backend.requests[2]
    assert "# A hint from the user\nwrite the word good" in retry.prompt
    assert retry.resume_session_id == "session-step1-coder-1"
    assert any("Last problem" in fact for fact in asker.asked[0].facts)
    assert outcome.state.steps[0].attempts == 2


def test_skipping_a_step_discards_it_and_keeps_a_copy(git_repo: Path) -> None:
    repo = one_try(git_repo)
    backend = FakeBackend(
        returns_plan(plan_of(2)),
        writes({"app.txt": "bad", "extra.txt": "dropped"}),
        writes({"app.txt": "good"}),
        reviews(),
    )
    outcome = run(repo, backend, Asker("skip"))

    assert outcome.ok, outcome.reason
    assert [s.status for s in outcome.state.steps] == ["skipped", "done"]
    assert outcome.skipped == ["step 1"]
    assert not (worktree(outcome) / "extra.txt").exists()
    logs = RunStore(repo).logs_dir(outcome.state.run_id)
    assert "+dropped" in (logs / "discarded-step1.diff").read_text(encoding="utf-8")
    assert "failed" not in outcome.state.checks["fast"]


def test_unanswered_retries_are_asked_again_without_coding(git_repo: Path) -> None:
    repo = one_try(git_repo)
    first = run(repo, FakeBackend(returns_plan(plan_of()), writes({"app.txt": "bad"})))
    assert first.state.phase == "waiting_decision"

    asker = Asker("retry")
    backend = FakeBackend(writes({"app.txt": "good"}), reviews())
    second = resume(repo, first, backend, asker)

    assert second.ok, second.reason
    assert asker.asked[0].kind == "retries"
    assert backend.requests[0].resume_session_id == "session-step1-coder-1"


# ------------------------------------------------------------------ full tier


FULL = "import pathlib,sys; sys.exit(not pathlib.Path('full.txt').exists())"


def with_full(git_repo: Path) -> Path:
    tests = {"fast": {"commands": [py_cmd(CHECK)]}, "full": {"commands": [py_cmd(FULL)]}}
    import json

    text = f"project_name: demo\ntests: {json.dumps(tests)}\n"
    return setup_repo(git_repo, text + "limits: {max_fix_attempts_per_step: 1}\n")


def test_skipped_full_fix_is_not_run_again(git_repo: Path) -> None:
    repo = with_full(git_repo)
    backend = FakeBackend(
        returns_plan(plan_of()), writes({"app.txt": "good"}), writes({"other": "x"}), reviews()
    )
    outcome = run(repo, backend, Asker("skip"))

    assert outcome.ok, outcome.reason
    assert outcome.skipped == ["full fix"]
    assert "failed (exit 1)" in outcome.state.checks["full"]
    assert "some failed and the user chose to go on" in backend.requests[3].prompt


# ------------------------------------------------------------------ the review


def review_once(git_repo: Path) -> Path:
    return setup_repo(git_repo, config_text(extra="limits: {max_review_rounds: 0}\n"))


def test_review_issues_can_be_accepted(git_repo: Path) -> None:
    repo = review_once(git_repo)
    backend = FakeBackend(
        returns_plan(plan_of()),
        writes({"app.txt": "good"}),
        reviews("request_changes", "Naming"),
    )
    outcome = run(repo, backend, Asker("accept"))
    assert outcome.ok, outcome.reason
    assert outcome.state.verdict == "request_changes"
    assert decisions(outcome) == [("review_limit", "Accept it as it is")]


def test_one_more_review_round(git_repo: Path) -> None:
    repo = review_once(git_repo)
    backend = FakeBackend(
        returns_plan(plan_of()),
        writes({"app.txt": "good"}),
        reviews("request_changes", "Naming"),
        writes({"more.txt": "x"}),
        reviews(),
    )
    outcome = run(repo, backend, Asker("more"))
    assert outcome.ok, outcome.reason
    assert outcome.state.review_rounds == 2


def test_unanswered_review_is_not_reviewed_again(git_repo: Path) -> None:
    repo = review_once(git_repo)
    first = run(
        repo,
        FakeBackend(
            returns_plan(plan_of()),
            writes({"app.txt": "good"}),
            reviews("request_changes", "Naming"),
        ),
    )
    assert first.state.phase == "waiting_decision"

    backend = FakeBackend()  # accepting needs no agent at all
    second = resume(repo, first, backend, Asker("accept"))
    assert second.ok, second.reason
    assert second.review is not None and second.review.issues[0].title == "Naming"


def test_reviewers_question_then_a_new_review(repo: Path) -> None:
    backend = FakeBackend(
        returns_plan(plan_of()),
        writes({"app.txt": "good"}),
        reviews(questions=("Keep the old flag?",)),
        reviews(),
    )
    outcome = run(repo, backend, Asker("o1"))
    assert outcome.ok, outcome.reason
    assert "Keep the old flag? -> a" in backend.requests[3].prompt


def test_a_repeated_reviewer_question_does_not_loop(repo: Path) -> None:
    backend = FakeBackend(
        returns_plan(plan_of()),
        writes({"app.txt": "good"}),
        reviews(questions=("Keep the old flag?",)),
        reviews(questions=("Keep the old flag?",)),
    )
    outcome = run(repo, backend, Asker("o1"))
    assert outcome.ok, outcome.reason
    assert outcome.state.review_rounds == 2


# ------------------------------------------------------------------ limits and resume


def test_allow_more_agent_calls(git_repo: Path) -> None:
    repo = setup_repo(git_repo, config_text(extra="limits: {max_agent_calls: 2}\n"))
    backend = FakeBackend(returns_plan(plan_of()), writes({"app.txt": "good"}), reviews())
    asker = Asker("more")
    outcome = run(repo, backend, asker)
    assert outcome.ok, outcome.reason
    assert outcome.state.extra_agent_calls == 2
    assert asker.asked[0].options[0].key == "stop"  # stopping is what's recommended


def test_waiting_does_not_use_up_the_runtime(git_repo: Path) -> None:
    repo = setup_repo(git_repo, config_text(extra="limits: {max_runtime_minutes: 10}\n"))
    now = [NOW]

    class Slow(Asker):
        def ask(self, question: Question, context: Context) -> Answer | None:
            now[0] += timedelta(hours=5)
            return super().ask(question, context)

    backend = FakeBackend(
        returns_plan(plan_of(open_questions=[QUESTION])),
        returns_plan(plan_of()),
        writes({"app.txt": "good"}),
        reviews(),
    )
    outcome = run_task(
        repo, "t", echo=lambda _: None, clock=lambda: now[0],
        backend_factory=factory_for(backend), asker=Slow("o1"),
    )  # fmt: skip
    assert outcome.ok, outcome.reason


def test_resume_after_a_usage_limit(repo: Path) -> None:
    first = run(
        repo,
        FakeBackend(
            returns_plan(plan_of(2)),
            writes({"app.txt": "good"}),
            fails("limit reached", usage_limited=True),
        ),
    )
    assert first.state.phase == "paused_usage_limit"
    assert len(log_of(repo, first)) == 1

    backend = FakeBackend(writes({"more.txt": "x"}), reviews())
    later: datetime = NOW + timedelta(hours=5)
    second = resume_run(
        repo, first.state.run_id, echo=lambda _: None, clock=lambda: later,
        backend_factory=factory_for(backend),
    )  # fmt: skip

    assert second.ok, second.reason
    assert len(log_of(repo, second)) == 2
    # Step 1 was not redone, and the five hours don't count as runtime.
    assert backend.requests[0].label.startswith("step2-")
    assert second.state.idle_s == timedelta(hours=5).total_seconds()


def test_resume_of_an_interrupted_step_continues_its_session(repo: Path) -> None:
    def interrupted(request: Any) -> Any:
        writes({"app.txt": "good"})(request)
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run(repo, FakeBackend(returns_plan(plan_of()), interrupted))
    store = RunStore(repo)
    (run_id,) = store.list_ids()
    state = store.load(run_id)
    assert state.phase == "coding" and not store.is_busy(run_id)

    backend = FakeBackend(writes({}), reviews())
    outcome = resume_run(
        repo, run_id, echo=lambda _: None, clock=lambda: NOW,
        backend_factory=factory_for(backend),
    )  # fmt: skip
    assert outcome.ok, outcome.reason
    assert len(log_of(repo, outcome)) == 1


def test_interrupted_review_fix_is_finished_before_reviewing(repo: Path) -> None:
    first = run(
        repo,
        FakeBackend(
            returns_plan(plan_of()),
            writes({"app.txt": "good"}),
            reviews("request_changes", "Naming"),
            fails("limit", usage_limited=True),
        ),
    )
    assert first.state.phase == "paused_usage_limit"

    backend = FakeBackend(writes({"more.txt": "x"}), reviews())
    second = resume(repo, first, backend)
    assert second.ok, second.reason
    assert backend.requests[0].label == "review1-coder-2"
    assert "Naming" in backend.requests[0].prompt
    assert [f.status for f in second.state.fixes] == ["done"]
    assert len(log_of(repo, second)) == 2


def test_cancel_a_stopped_run(repo: Path) -> None:
    outcome = run(repo, FakeBackend(returns_plan(plan_of(open_questions=[QUESTION]))))
    assert "cancelled" in cancel_run(repo, outcome.state.run_id)
    state = RunStore(repo).load(outcome.state.run_id)
    assert state.phase == "cancelled" and state.pending is None
    assert worktree(outcome).is_dir()


def test_cancel_stops_a_working_run_before_its_next_call(repo: Path) -> None:
    store = RunStore(repo)

    def cancels(request: Any) -> Any:
        (run_id,) = store.list_ids()
        assert "will stop" in cancel_run(repo, run_id)
        return writes({"app.txt": "good"})(request)

    outcome = run(repo, FakeBackend(returns_plan(plan_of()), cancels))
    assert outcome.state.phase == "cancelled"


def test_finished_run_is_not_resumed(git_repo: Path) -> None:
    repo = setup_repo(git_repo, config_text(py_cmd("pass")))
    outcome = run(repo, FakeBackend(returns_plan(plan_of()), writes({})))
    assert outcome.state.phase == "done"
    with pytest.raises(StateError, match="finished"):
        resume(repo, outcome, FakeBackend())

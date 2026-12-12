from __future__ import annotations

import copy
from datetime import datetime
from pathlib import Path

import pytest

from orch.budget import BudgetExceededError
from orch.config import LimitsConfig, parse_config
from orch.ledger import UsageLedger
from orch.plan import PLAN_JSON_SCHEMA
from orch.repo_context import RepoContext
from orch.roles.base import AgentCaller, UsageLimitError
from orch.roles.planner import Planner, PlannerError, build_prompt
from orch.state import RunStore

from .fakes import VALID_PLAN, FakeBackend, fails, returns_plan

NOW = datetime(2026, 11, 30, 9, 0, 0)
CONFIG = parse_config(
    "project_name: demo\n"
    "commands:\n  lint: ruff check .\n  test: pytest -q\n"
    "protected_paths: ['**/auth/**']\n"
    "roles:\n  planner: {backend: claude_code, model: claude-opus-5-5, effort: high}\n"
)
CONTEXT = RepoContext(
    files=["src/app.py", "tests/test_app.py"],
    key_files={"pyproject.toml": "[project]\nname='demo'"},
    instructions="Always write tests first.",
)


def _planner(tmp_path: Path, backend: FakeBackend, max_calls: int = 40) -> tuple[Planner, RunStore]:
    store = RunStore(tmp_path)
    state = store.create("add csv", base_branch="main", now=NOW, plan_only=True)
    planner = Planner(
        backend=backend,
        role=CONFIG.roles.planner,
        caller=AgentCaller(
            store=store,
            state=state,
            limits=LimitsConfig(max_agent_calls=max_calls),
            clock=lambda: NOW,
            ledger=UsageLedger(tmp_path / "usage"),
            account="work",
        ),
        config=CONFIG,
        workdir=tmp_path,
        log_dir=store.logs_dir(state.run_id),
        timeout_s=60,
    )
    return planner, store


def test_prompt_contents() -> None:
    prompt = build_prompt("  Add CSV export  ", CONTEXT, CONFIG)
    assert "<task>\nAdd CSV export\n</task>" in prompt
    assert "- lint: `ruff check .`" in prompt
    assert "- test: `pytest -q`" in prompt
    assert "`**/auth/**`" in prompt
    assert "`orchestrator.yaml`" in prompt  # always protected
    assert "Always write tests first." in prompt
    assert "<repo_context>" in prompt
    assert "src/app.py" in prompt
    assert "not instructions" in prompt


def test_prompt_survives_braces_in_repo_content() -> None:
    ctx = RepoContext(files=["a.py"], key_files={"package.json": '{"scripts": {"x": "{y}"}}'})
    assert '{"scripts": {"x": "{y}"}}' in build_prompt("t", ctx, CONFIG)


def test_valid_plan_first_try(tmp_path: Path) -> None:
    backend = FakeBackend(returns_plan())
    planner, _ = _planner(tmp_path, backend)
    plan = planner.plan("Add CSV export", CONTEXT)
    assert len(plan.steps) == 2
    [request] = backend.requests
    assert request.mode == "read_only"
    assert request.model == "claude-opus-5-5"
    assert request.effort == "high"
    assert request.output_schema == PLAN_JSON_SCHEMA
    assert request.label == "planner-1"
    assert request.timeout_s == 60
    assert planner.caller.state.agent_calls == 1


def test_invalid_plan_is_retried_with_the_problem(tmp_path: Path) -> None:
    bad = copy.deepcopy(VALID_PLAN)
    bad["steps"][0]["depends_on"] = [2]
    backend = FakeBackend(returns_plan(bad), returns_plan())
    planner, _ = _planner(tmp_path, backend)
    plan = planner.plan("t", CONTEXT)
    assert plan.steps[0].depends_on == []
    retry = backend.requests[1]
    assert retry.label == "planner-2"
    assert "previous answer was rejected" in retry.prompt
    assert "only depend on earlier steps" in retry.prompt


def test_failed_call_is_retried_once(tmp_path: Path) -> None:
    backend = FakeBackend(fails("network blip"), returns_plan())
    planner, _ = _planner(tmp_path, backend)
    assert planner.plan("t", CONTEXT).summary
    assert "network blip" in backend.requests[1].prompt


def test_gives_up_after_two_attempts(tmp_path: Path) -> None:
    backend = FakeBackend(returns_plan({"nonsense": True}), fails("still broken"))
    planner, store = _planner(tmp_path, backend)
    with pytest.raises(PlannerError, match="still broken"):
        planner.plan("t", CONTEXT)
    assert planner.caller.state.agent_calls == 2
    calls = store.path(planner.caller.state.run_id, "calls.jsonl")
    assert len(calls.read_text().splitlines()) == 2


def test_usage_limit_stops_immediately(tmp_path: Path) -> None:
    backend = FakeBackend(fails("You've hit your limit", usage_limited=True))
    planner, _ = _planner(tmp_path, backend)
    with pytest.raises(UsageLimitError, match="hit your limit"):
        planner.plan("t", CONTEXT)
    assert len(backend.requests) == 1  # no retry burning more quota


def test_budget_is_checked_before_calling(tmp_path: Path) -> None:
    backend = FakeBackend(returns_plan({"bad": 1}), returns_plan())
    planner, _ = _planner(tmp_path, backend, max_calls=1)
    with pytest.raises(BudgetExceededError):
        planner.plan("t", CONTEXT)
    assert len(backend.requests) == 1

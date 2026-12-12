from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from orch.backends.base import AgentRequest
from orch.budget import BudgetExceededError, check_can_call
from orch.config import LimitsConfig
from orch.state import RunStore, StateError, atomic_write_text, make_run_id

from .fakes import agent_result

NOW = datetime(2026, 11, 30, 9, 0, 0)


def test_run_id() -> None:
    assert (
        make_run_id("Add CSV export to reports page!", NOW) == "20261130-090000-add-csv-export-to"
    )


def test_create_save_load(tmp_path: Path) -> None:
    store = RunStore(tmp_path)
    state = store.create("Add CSV export", base_branch="main", now=NOW, plan_only=True)
    assert store.run_dir(state.run_id) == tmp_path / ".orch" / "runs" / state.run_id
    assert store.logs_dir(state.run_id).is_dir()
    loaded = store.load(state.run_id)
    assert loaded == state
    assert loaded.phase == "created"
    assert loaded.plan_only
    assert store.list_ids() == [state.run_id]


def test_same_second_runs_get_unique_ids(tmp_path: Path) -> None:
    store = RunStore(tmp_path)
    a = store.create("t", base_branch="main", now=NOW, plan_only=True)
    b = store.create("t", base_branch="main", now=NOW, plan_only=True)
    assert a.run_id != b.run_id
    assert b.run_id.endswith("-2")


def test_transition_appends_history(tmp_path: Path) -> None:
    store = RunStore(tmp_path)
    state = store.create("t", base_branch="main", now=NOW, plan_only=True)
    later = NOW + timedelta(minutes=1)
    store.transition(state, "planning", "opus", later)
    loaded = store.load(state.run_id)
    assert loaded.phase == "planning"
    assert loaded.updated_at == later
    assert [(h.phase, h.note) for h in loaded.history] == [("created", ""), ("planning", "opus")]


def test_record_call(tmp_path: Path) -> None:
    store = RunStore(tmp_path)
    state = store.create("t", base_branch="main", now=NOW, plan_only=True)
    request = AgentRequest(
        prompt="p", model="m", workdir=tmp_path, mode="read_only",
        log_dir=store.logs_dir(state.run_id), label="planner-1", timeout_s=1,
    )  # fmt: skip
    store.record_call(state, "planner", agent_result(request, cost=0.25), NOW, account="work")
    store.record_call(
        state, "planner", agent_result(request, ok=False, error="x", cost=None), NOW, account="work"
    )

    loaded = store.load(state.run_id)
    assert loaded.agent_calls == 2
    assert loaded.input_tokens == 200
    assert loaded.output_tokens == 40
    assert loaded.reported_cost_usd == pytest.approx(0.25)
    lines = store.path(state.run_id, "calls.jsonl").read_text().splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    assert first["role"] == "planner"
    assert first["session_id"] == "session-planner-1"
    assert first["cached_input_tokens"] == 10
    assert json.loads(lines[1])["error"] == "x"
    cost = json.loads(store.path(state.run_id, "cost.json").read_text())
    assert cost["agent_calls"] == 2
    assert "not billed" in cost["note"]


def test_load_missing_and_corrupt(tmp_path: Path) -> None:
    store = RunStore(tmp_path)
    with pytest.raises(StateError, match="no run"):
        store.load("nope")
    state = store.create("t", base_branch="main", now=NOW, plan_only=True)
    store.path(state.run_id, "state.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(StateError, match="unreadable"):
        store.load(state.run_id)


def test_list_ids_without_runs(tmp_path: Path) -> None:
    assert RunStore(tmp_path).list_ids() == []


def test_atomic_write_leaves_no_temp_files(tmp_path: Path) -> None:
    target = tmp_path / "a" / "b.txt"
    atomic_write_text(target, "one")
    atomic_write_text(target, "two")
    assert target.read_text() == "two"
    assert [p.name for p in target.parent.iterdir()] == ["b.txt"]


def test_budget_agent_calls(tmp_path: Path) -> None:
    state = RunStore(tmp_path).create("t", base_branch="main", now=NOW, plan_only=True)
    limits = LimitsConfig(max_agent_calls=2)
    check_can_call(state, limits)
    state.agent_calls = 2
    with pytest.raises(BudgetExceededError, match="max_agent_calls reached"):
        check_can_call(state, limits)


def test_budget_notional_cost(tmp_path: Path) -> None:
    state = RunStore(tmp_path).create("t", base_branch="main", now=NOW, plan_only=True)
    check_can_call(state, LimitsConfig())  # no cost cap by default
    state.reported_cost_usd = 5.0
    check_can_call(state, LimitsConfig())
    with pytest.raises(BudgetExceededError, match="notional"):
        check_can_call(state, LimitsConfig(max_notional_cost_usd=5))


def test_a_write_waits_out_a_reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows refuses to replace an open file; the service reads state while runs write it."""
    real, refusals = os.replace, [PermissionError("in use"), PermissionError("in use")]

    def busy(source: str, target: Path) -> None:
        if refusals:
            raise refusals.pop()
        real(source, target)

    monkeypatch.setattr(os, "replace", busy)
    atomic_write_text(tmp_path / "state.json", "new")
    assert (tmp_path / "state.json").read_text() == "new"
    assert not refusals

"""What ``orch status`` and ``/status`` show."""

from __future__ import annotations

from pathlib import Path

from orch.state import ACTIVE_PHASES, RunState, RunStore, StateError

# Runs listed at once, newest last.
MAX_LISTED = 15


def phase_of(store: RunStore, state: RunState) -> str:
    if state.phase in ACTIVE_PHASES and not store.is_busy(state.run_id):
        return f"interrupted ({state.phase})"
    return state.phase


def _progress(state: RunState) -> str:
    if not state.steps:
        return ""
    over = sum(s.status in ("done", "skipped") for s in state.steps)
    return f"{over}/{len(state.steps)} steps"


def line(repo: Path, state: RunState) -> str:
    shown = [state.run_id, repo.name, phase_of(RunStore(repo), state), _progress(state)]
    return "  ".join(s for s in shown if s)


def overview(repos: list[Path]) -> list[str]:
    runs: list[tuple[str, str]] = []
    for repo in repos:
        store = RunStore(repo)
        for run_id in store.list_ids():
            try:
                state = store.load(run_id)
            except StateError:
                runs.append((run_id, f"{run_id}  {repo.name}  unreadable"))
                continue
            if not state.plan_only:
                runs.append((state.run_id, line(repo, state)))
    return [text for _, text in sorted(runs)[-MAX_LISTED:]] or ["no runs"]


def next_action(state: RunState) -> str:
    if state.phase == "done":
        return ""
    if state.phase == "ready_not_pushed":
        return f"orch push {state.run_id}"
    return f"orch resume {state.run_id}"


def detail(repo: Path, state: RunState) -> list[str]:
    store = RunStore(repo)
    lines = [
        f"run {state.run_id}  {repo.name}",
        f"task: {state.task.splitlines()[0]}",
        f"state: {phase_of(store, state)}",
    ]
    if state.branch:
        lines.append(f"branch: {state.branch}")
    lines += [f"  {s.id}. {s.title} [{s.status}]" for s in state.steps]
    lines += [f"{tier}: {'; '.join(s.splitlines())}" for tier, s in state.checks.items()]
    if state.verdict:
        lines.append(f"review: {state.verdict}, {state.review_rounds} round(s)")
    lines.append(
        f"usage: {state.agent_calls} agent calls, {state.input_tokens} in / "
        f"{state.output_tokens} out tokens, ${state.reported_cost_usd:.2f} notional"
    )
    if state.pending:
        lines.append(f"waiting for: {state.pending.text}")
    elif state.error:
        lines.append(f"stopped: {state.error.splitlines()[0][:300]}")
    if state.pr_url:
        lines.append(f"PR: {state.pr_url}")
    action = next_action(state)
    if action and not state.plan_only and not store.is_busy(state.run_id):
        lines.append(f"next: {action}")
    return lines

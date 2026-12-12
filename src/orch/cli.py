"""``orch`` command-line entrypoint."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, NoReturn

import typer

from orch import __version__
from orch.checks import Status, find_repo_root, has_failures, run_checks
from orch.config import ConfigError, load_config
from orch.loop import run_plan_only
from orch.state import RunStore

app = typer.Typer(
    name="orch",
    help="Plan, code, test and review a task on a git branch, then open a PR.",
    no_args_is_help=True,
    add_completion=False,
)
config_app = typer.Typer(help="Inspect and validate the config files.", no_args_is_help=True)
app.add_typer(config_app, name="config")

RepoOption = Annotated[
    Path,
    typer.Option(
        "--repo",
        "-C",
        help="Target repository (defaults to the git repo containing the current directory).",
        exists=True,
        file_okay=False,
        dir_okay=True,
    ),
]

_STATUS_LABEL = {Status.OK: "[ok]  ", Status.WARN: "[warn]", Status.FAIL: "[FAIL]"}


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


def _not_implemented(command: str, milestone: int) -> NoReturn:
    typer.echo(f"`orch {command}` is not implemented yet (milestone {milestone}).", err=True)
    raise typer.Exit(code=2)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"orch {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version", callback=_version_callback, is_eager=True, help="Show version and exit."
        ),
    ] = False,
) -> None:
    """Multi-agent dev orchestrator."""


@app.command()
def init(repo: RepoOption = Path(".")) -> None:
    """Scaffold orchestrator.yaml and an AGENTS.md template in the current repo."""
    _not_implemented("init", 7)


@app.command()
def run(
    task: Annotated[str, typer.Argument(help="What you want done, in plain language.")],
    plan_only: Annotated[
        bool, typer.Option("--plan-only", help="Run the planner only; make no code changes.")
    ] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Alias of --plan-only: plan, change nothing.")
    ] = False,
    repo: RepoOption = Path("."),
) -> None:
    """Run the full loop for TASK: plan, code, test, review, open a PR."""
    if not (plan_only or dry_run):
        _not_implemented("run (full loop)", 4)
    root = find_repo_root(repo)
    try:
        config = load_config(root)
    except ConfigError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from None
    if not task.strip():
        typer.echo("The task is empty.", err=True)
        raise typer.Exit(code=1)

    try:
        outcome = run_plan_only(root, task, echo=typer.echo, config=config)
    except ConfigError as exc:  # user config or account problem; nothing was started
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from None
    run_dir = RunStore(root).run_dir(outcome.state.run_id)
    if outcome.plan is None:
        typer.echo(f"orch: planning failed: {outcome.error}", err=True)
        typer.echo(f"orch: logs in {run_dir / 'logs'}", err=True)
        raise typer.Exit(code=1)

    plan = outcome.plan
    typer.echo(
        f"orch: plan ready: {_count(len(plan.steps), 'step')}, "
        f"{_count(len(plan.open_questions), 'open question')}"
    )
    for step in plan.steps:
        flag = "  [protected paths]" if step.id in outcome.protected else ""
        typer.echo(f"  {step.id}. {step.title}{flag}")
    for n, question in enumerate(plan.open_questions, 1):
        typer.echo(f"  ? {n}. {question.question} (recommended: {question.recommendation})")
    if outcome.needs_decision:
        typer.echo("orch: this plan needs your decision before coding (asked from milestone 6).")
    typer.echo(f"orch: full plan: {run_dir / 'plan.md'}")


@app.command()
def resume(run_id: Annotated[str, typer.Argument(help="Run to continue.")]) -> None:
    """Continue a run that stopped at a decision gate."""
    _not_implemented("resume", 6)


@app.command()
def status(
    run_id: Annotated[str | None, typer.Argument(help="Show one run in detail.")] = None,
) -> None:
    """Show runs, their state and cost so far."""
    _not_implemented("status", 6)


@config_app.command("check")
def config_check(repo: RepoOption = Path(".")) -> None:
    """Validate both config files and check commands, CLIs and account logins."""
    root = find_repo_root(repo)
    results = run_checks(root)
    width = max(len(r.name) for r in results)
    for r in results:
        line = f"{_STATUS_LABEL[r.status]} {r.name.ljust(width)}  {r.detail}".rstrip()
        typer.echo(line, err=r.status is Status.FAIL)
    failed = has_failures(results)
    typer.echo("\nConfig check failed." if failed else "\nConfig check passed.")
    raise typer.Exit(code=1 if failed else 0)

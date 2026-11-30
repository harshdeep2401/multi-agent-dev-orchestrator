"""``orch`` command-line entrypoint."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, NoReturn

import typer

from orch import __version__
from orch.checks import Status, find_repo_root, has_failures, run_checks

app = typer.Typer(
    name="orch",
    help="Plan, code, test and review a task on a git branch, then open a PR.",
    no_args_is_help=True,
    add_completion=False,
)
config_app = typer.Typer(help="Inspect and validate orchestrator.yaml.", no_args_is_help=True)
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
    _not_implemented("run", 3 if (plan_only or dry_run) else 4)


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
    """Validate orchestrator.yaml and check that commands, API keys and CLIs exist."""
    root = find_repo_root(repo)
    results = run_checks(root)
    width = max(len(r.name) for r in results)
    for r in results:
        line = f"{_STATUS_LABEL[r.status]} {r.name.ljust(width)}  {r.detail}".rstrip()
        typer.echo(line, err=r.status is Status.FAIL)
    failed = has_failures(results)
    typer.echo("\nConfig check failed." if failed else "\nConfig check passed.")
    raise typer.Exit(code=1 if failed else 0)

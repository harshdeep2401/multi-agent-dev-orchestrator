"""``orch`` command-line entrypoint."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, NoReturn

import typer

from orch import __version__
from orch.brief import find_documents, repo_path
from orch.checks import Status, find_repo_root, has_failures, run_checks
from orch.config import ConfigError, OrchestratorConfig, load_config
from orch.git_ops import Git, GitError
from orch.loop import RunOutcome, run_plan_draft, run_plan_only, run_task
from orch.planfile import FINISHED, parse_plan
from orch.roles.reviewer import Review
from orch.state import RunStore

app = typer.Typer(
    name="orch",
    help="Plan, code, test and review a task on a git branch, then open a PR.",
    no_args_is_help=True,
    add_completion=False,
)
config_app = typer.Typer(help="Inspect and validate the config files.", no_args_is_help=True)
app.add_typer(config_app, name="config")
plan_app = typer.Typer(help="Draft and check plan files.", no_args_is_help=True)
app.add_typer(plan_app, name="plan")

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

# The run is waiting for you (a decision or a usage limit), as opposed to having failed.
EXIT_STOPPED = 3

DocOption = Annotated[
    list[str] | None,
    typer.Option("--doc", help="A document (or folder) to give the planner. Repeatable."),
]

_STATUS_LABEL = {Status.OK: "[ok]  ", Status.WARN: "[warn]", Status.FAIL: "[FAIL]"}


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


def _not_implemented(command: str, milestone: int) -> NoReturn:
    typer.echo(f"`orch {command}` is not implemented yet (milestone {milestone}).", err=True)
    raise typer.Exit(code=2)


def _in_repo(root: Path, name: str) -> str:
    """A path as typed: from the repo root, else from the current directory."""
    if not (root / name).exists() and Path(name).exists():
        return str(Path(name).resolve())
    return name


def _fail(message: object) -> NoReturn:
    typer.echo(str(message), err=True)
    raise typer.Exit(code=1)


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
    _not_implemented("init", 11)


@app.command()
def run(
    task: Annotated[
        str,
        typer.Argument(help="What you want done. With --plan: optional notes for the phase."),
    ] = "",
    plan_file: Annotated[
        str | None, typer.Option("--plan", help="A plan file; runs one of its phases.")
    ] = None,
    phase: Annotated[
        str | None, typer.Option("--phase", help="The phase to run, e.g. P2 (or 2).")
    ] = None,
    doc: DocOption = None,
    plan_only: Annotated[
        bool, typer.Option("--plan-only", help="Run the planner only; make no code changes.")
    ] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Alias of --plan-only: plan, change nothing.")
    ] = False,
    repo: RepoOption = Path("."),
) -> None:
    """Plan TASK (or one plan phase), then code, test and review it on a new orch/ branch.

    The PR is not built yet: nothing is pushed.
    """
    root = find_repo_root(repo)
    try:
        config = load_config(root)
    except ConfigError as exc:
        _fail(exc)
    plan_file = _in_repo(root, plan_file) if plan_file else None
    docs = [_in_repo(root, d) for d in doc or []]
    if not (plan_only or dry_run):
        _full_run(root, task, config, plan_file, phase, docs)
        return

    try:
        outcome = run_plan_only(
            root,
            task,
            plan_file=plan_file,
            phase=phase,
            docs=docs,
            echo=typer.echo,
            config=config,
        )
    except (ConfigError, GitError) as exc:  # config, plan or account problem; nothing started
        _fail(exc)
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
        typer.echo("orch: this plan needs your decision before coding.")
    typer.echo(f"orch: full plan: {run_dir / 'plan.md'}")


def _full_run(
    root: Path,
    task: str,
    config: OrchestratorConfig,
    plan_file: str | None,
    phase: str | None,
    docs: list[str],
) -> None:
    try:
        outcome = run_task(
            root,
            task,
            plan_file=plan_file,
            phase=phase,
            docs=docs,
            echo=typer.echo,
            config=config,
        )
    except (ConfigError, GitError) as exc:  # the repo isn't ready; nothing was started
        _fail(exc)
    state = outcome.state
    run_dir = RunStore(root).run_dir(state.run_id)
    if not outcome.ok:
        typer.echo(f"orch: stopped ({state.phase}): {outcome.reason}", err=True)
        _show_what_is_open(outcome)
        if state.worktree:
            typer.echo(f"orch: worktree kept: {state.worktree} ({state.branch})", err=True)
        typer.echo(f"orch: logs in {run_dir}", err=True)
        raise typer.Exit(code=1 if state.phase == "failed" else EXIT_STOPPED)

    typer.echo(
        f"orch: done: {_count(len(outcome.commits), 'commit')} on {state.branch} "
        f"({_count(state.agent_calls, 'agent call')})"
    )
    typer.echo(f"orch: worktree: {state.worktree}")
    if state.writeback_commit:
        typer.echo(f"orch: {state.plan_file} updated: its Handoff lists what was not checked")
    if outcome.review is None:
        typer.echo("orch: nothing was committed, so there was nothing to review.")
    else:
        typer.echo(f"orch: review: approved after {_count(state.review_rounds, 'round')}")
        _show_issues(outcome.review)
    typer.echo("orch: not done: push and PR (not built yet); check the branch yourself.")
    for item in config.tests.manual:
        typer.echo(f"orch: not done (manual): {item}")


def _show_issues(review: Review, *, err: bool = False) -> None:
    for issue in review.issues:
        typer.echo(f"  - [{issue.severity}] {issue.title} {issue.where()}".rstrip(), err=err)


def _show_what_is_open(outcome: RunOutcome) -> None:
    """The questions and review issues behind a stopped run."""
    questions = list(outcome.plan.open_questions) if outcome.plan else []
    if outcome.review is not None:
        questions += outcome.review.needs_human_decision
        if outcome.review.verdict == "request_changes":
            _show_issues(outcome.review, err=True)
    for n, question in enumerate(questions, 1):
        typer.echo(f"  ? {n}. {question.question}", err=True)
        for option in question.options:
            typer.echo(f"       - {option}", err=True)
        typer.echo(f"       recommended: {question.recommendation}", err=True)


@plan_app.command("check")
def plan_check(
    file: Annotated[str, typer.Argument(help="The plan file.")], repo: RepoOption = Path(".")
) -> None:
    """Check a plan file against the format `orch run --plan` reads."""
    root = find_repo_root(repo)
    try:
        path = repo_path(root, _in_repo(root, file), "plan")
        plan = parse_plan((root / path).read_text(encoding="utf-8"), path)
        find_documents(root, plan.docs, committed=None)
    except (ConfigError, OSError, UnicodeDecodeError) as exc:
        _fail(exc)
    typer.echo(f"orch: {path}: ok, {_count(len(plan.phases), 'phase')}")
    for item in plan.phases.values():
        blockers = plan.blockers(item)
        if not blockers:
            state = "ready"
        elif item.status in FINISHED or item.status == "parked":
            state = item.status
        else:
            state = "waiting"
        typer.echo(f"  {item.id}. {item.title} [{state}]")
        for blocker in blockers:
            if not blocker.startswith(f"{item.id} is marked"):
                typer.echo(f"       waits: {blocker}")
    base = _base_branch(root)
    if base and not Git(root).succeeds("diff", "--quiet", base, "--", path, *plan.docs):
        typer.echo(f"orch: note: differs from {base}; a run reads what is committed there")
    elif base and not Git(root).succeeds("cat-file", "-e", f"{base}:{path}"):
        typer.echo(f"orch: note: not committed on {base}; commit it before running a phase")


def _base_branch(root: Path) -> str | None:
    """For the "is it committed?" note; None without a usable config and branch."""
    try:
        base = load_config(root).base_branch
        return base if Git(root).branch_exists(base) else None
    except (ConfigError, GitError):
        return None


@plan_app.command("new")
def plan_new(
    topic: Annotated[str, typer.Argument(help="What the plan is for, in a few words.")],
    doc: DocOption = None,
    note: Annotated[
        str, typer.Option("--note", help="Anything else the planner should know or consider.")
    ] = "",
    repo: RepoOption = Path("."),
) -> None:
    """Draft a plan file from your documents, for you to edit and commit."""
    root = find_repo_root(repo)
    try:
        outcome = run_plan_draft(
            root,
            topic,
            docs=[_in_repo(root, d) for d in doc or []],
            note=note,
            echo=typer.echo,
        )
    except (ConfigError, GitError) as exc:
        _fail(exc)
    if outcome.path is None:
        _fail(f"orch: drafting failed: {outcome.error}")
    typer.echo(f"orch: draft written: {outcome.path} (not committed)")
    typer.echo(
        "orch: next: answer its open questions, edit the phases, "
        f"`orch plan check {outcome.path}`, then commit it."
    )


@app.command()
def resume(run_id: Annotated[str, typer.Argument(help="Run to continue.")]) -> None:
    """Continue a run that stopped at a decision gate."""
    _not_implemented("resume", 9)


@app.command()
def status(
    run_id: Annotated[str | None, typer.Argument(help="Show one run in detail.")] = None,
) -> None:
    """Show runs, their state and cost so far."""
    _not_implemented("status", 9)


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

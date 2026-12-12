"""``orch`` command-line entrypoint."""

from __future__ import annotations

import signal
import threading
from datetime import datetime
from pathlib import Path
from typing import Annotated, NoReturn

import typer

from orch import __version__, status
from orch.bot import Commands
from orch.brief import find_documents, repo_path
from orch.checks import Status, find_repo_root, has_failures, run_checks
from orch.config import ConfigError, OrchestratorConfig, load_config
from orch.gate import Gate, make_gate, telegram_root
from orch.git_ops import Git, GitError
from orch.jobs import JobStore, describe, new_job, queued_line
from orch.logging_utils import redact
from orch.loop import (
    RunOutcome,
    cancel_run,
    push_run,
    resume_run,
    run_plan_draft,
    run_plan_only,
    run_task,
)
from orch.notify import Notifier, make_notifier
from orch.notify.telegram import Inbox
from orch.planfile import FINISHED, parse_plan
from orch.registry import find_run, known_repos
from orch.roles.reviewer import Review
from orch.serve import (
    Service,
    acquire_service_lock,
    service_echo,
    service_line,
)
from orch.state import RunStore, StateError
from orch.usage_limits import UsageLimits
from orch.user_config import UserConfig, load_user_config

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
queue_app = typer.Typer(help="Tasks waiting for `orch serve`.", no_args_is_help=True)
app.add_typer(queue_app, name="queue")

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

    Asks you in the terminal (and on Telegram) when it needs you, and before it pushes.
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


def _channels(user: UserConfig, here: Path) -> tuple[Gate, Notifier]:
    """Who answers a run's questions and hears its alerts."""
    notifier = make_notifier(user, typer.echo)
    return make_gate(typer.echo, notifier, Commands(user, typer.echo, here)), notifier


def _interrupted() -> NoReturn:
    typer.echo(
        "\norch: interrupted. `orch status` lists runs; `orch resume <run>` goes on.", err=True
    )
    raise typer.Exit(code=EXIT_STOPPED)


def _full_run(
    root: Path,
    task: str,
    config: OrchestratorConfig,
    plan_file: str | None,
    phase: str | None,
    docs: list[str],
) -> None:
    try:
        user = load_user_config()
        gate, notifier = _channels(user, root)
        outcome = run_task(
            root,
            task,
            plan_file=plan_file,
            phase=phase,
            docs=docs,
            echo=typer.echo,
            config=config,
            user_config=user,
            asker=gate,
            notifier=notifier,
        )
    except (ConfigError, GitError, StateError) as exc:  # the repo isn't ready; nothing started
        _fail(exc)
    except KeyboardInterrupt:
        _interrupted()
    _report(root, config, outcome)


def _report(root: Path, config: OrchestratorConfig, outcome: RunOutcome) -> None:
    state = outcome.state
    run_dir = RunStore(root).run_dir(state.run_id)
    if not outcome.ok:
        typer.echo(f"orch: stopped ({state.phase}): {outcome.reason}", err=True)
        _show_what_is_open(outcome)
        if state.worktree:
            typer.echo(f"orch: worktree kept: {state.worktree} ({state.branch})", err=True)
        typer.echo(f"orch: logs in {run_dir}", err=True)
        if state.phase != "failed":
            typer.echo(f"orch: to go on: orch resume {state.run_id}", err=True)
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
        verdict = "approved" if state.verdict == "approve" else "accepted with open issues"
        typer.echo(f"orch: review: {verdict} after {_count(state.review_rounds, 'round')}")
        _show_issues(outcome.review)
    if state.pr_url:
        typer.echo(f"orch: PR: {state.pr_url}")
    elif state.phase == "ready_not_pushed":
        typer.echo(f"orch: not pushed; when you want the PR: orch push {state.run_id}")
    for item in outcome.skipped:
        typer.echo(f"orch: not done (skipped): {item}")
    for item in config.tests.manual:
        typer.echo(f"orch: not done (manual): {item}")


def _show_issues(review: Review, *, err: bool = False) -> None:
    for issue in review.issues:
        typer.echo(f"  - [{issue.severity}] {issue.title} {issue.where()}".rstrip(), err=err)


def _show_what_is_open(outcome: RunOutcome) -> None:
    """The waiting question and the review issues behind a stopped run."""
    if outcome.review is not None and outcome.review.verdict == "request_changes":
        _show_issues(outcome.review, err=True)
    question = outcome.state.pending
    if question is None:
        return
    typer.echo(f"  ? {question.text}", err=True)
    for option in question.options:
        typer.echo(f"       - {option.label}", err=True)
    typer.echo(f"       recommended: {question.options[0].label}", err=True)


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


def _find(run_id: str, repo: Path) -> tuple[Path, str]:
    """A run of this repo or any other that has had one; a unique part of its id is enough."""
    try:
        root, state = find_run(run_id, load_user_config(), find_repo_root(repo))
    except (ConfigError, StateError) as exc:
        _fail(exc)
    return root, state.run_id


@app.command()
def resume(
    run_id: Annotated[str, typer.Argument(help="Run to continue.")], repo: RepoOption = Path(".")
) -> None:
    """Continue a run that stopped: at a question, a limit, or an interruption."""
    root, run_id = _find(run_id, repo)
    try:
        config = load_config(root)
        user = load_user_config()
        gate, notifier = _channels(user, root)
        outcome = resume_run(
            root,
            run_id,
            echo=typer.echo,
            user_config=user,
            asker=gate,
            notifier=notifier,
        )
    except (ConfigError, GitError, StateError) as exc:
        _fail(exc)
    except KeyboardInterrupt:
        _interrupted()
    _report(root, config, outcome)


@app.command("status")
def show_status(
    run_id: Annotated[str | None, typer.Argument(help="Show one run in detail.")] = None,
    repo: RepoOption = Path("."),
) -> None:
    """Show runs, their state and usage so far."""
    if run_id is None:
        try:
            runs = status.overview(known_repos(load_user_config(), find_repo_root(repo)))
            lines = [service_line(), *runs, queued_line(JobStore().read())]
            lines = [line for line in lines if line]
        except (ConfigError, StateError) as exc:
            _fail(exc)
    else:
        root, full_id = _find(run_id, repo)
        lines = status.detail(root, RunStore(root).load(full_id))
    for line in lines:
        typer.echo(line)


@app.command()
def push(
    run_id: Annotated[str, typer.Argument(help="Run to push.")], repo: RepoOption = Path(".")
) -> None:
    """Push a finished run's branch and open its PR."""
    root, run_id = _find(run_id, repo)
    try:
        user = load_user_config()
        result = push_run(
            root,
            run_id,
            echo=typer.echo,
            user_config=user,
            notifier=make_notifier(user, typer.echo),
        )
    except (ConfigError, GitError, StateError) as exc:
        _fail(exc)
    if result.startswith("not pushed"):
        raise typer.Exit(code=1)  # publishing has already said why
    typer.echo(f"orch: {result}")


@app.command()
def cancel(
    run_id: Annotated[str, typer.Argument(help="Run to cancel.")],
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask to confirm.")] = False,
    repo: RepoOption = Path("."),
) -> None:
    """Cancel a run. Its branch and worktree are kept."""
    root, run_id = _find(run_id, repo)
    if not yes:
        typer.confirm(f"Cancel run {run_id}?", abort=True)
    try:
        typer.echo(f"orch: {cancel_run(root, run_id)}")
    except StateError as exc:
        _fail(exc)


def _queue_fail(exc: Exception) -> NoReturn:
    _fail(f"orch: {exc}")


@queue_app.command("add")
def queue_add(
    task: Annotated[
        str, typer.Argument(help="What you want done. With --plan: optional notes.")
    ] = "",
    plan_file: Annotated[str | None, typer.Option("--plan", help="A plan file.")] = None,
    phase: Annotated[str | None, typer.Option("--phase", help="The phase, e.g. P2.")] = None,
    doc: DocOption = None,
    no_auto_resume: Annotated[
        bool, typer.Option("--no-auto-resume", help="Stay paused after a usage limit.")
    ] = False,
    repo: RepoOption = Path("."),
) -> None:
    """Queue a task or a plan phase for `orch serve`."""
    root = find_repo_root(repo)
    try:
        job = new_job(
            root,
            task,
            user=load_user_config(),
            now=datetime.now(),
            plan_file=_in_repo(root, plan_file) if plan_file else None,
            phase=phase,
            docs=[_in_repo(root, d) for d in doc or []],
            auto_resume=not no_auto_resume,
        )
        job, position = JobStore().add(job)
    except (ConfigError, StateError) as exc:
        _queue_fail(exc)
    typer.echo(f"orch: queued {job.id} (number {position}): {job.label()}")
    typer.echo(f"orch: {service_line()}")


@queue_app.command("list")
def queue_list() -> None:
    """Show what runs, what waits and why."""
    try:
        paused = UsageLimits().paused(datetime.now())
        lines = describe(JobStore().read(), load_user_config(), paused)
    except (ConfigError, StateError) as exc:
        _queue_fail(exc)
    for line in [service_line(), *lines]:
        typer.echo(line)


@queue_app.command("remove")
def queue_remove(item: Annotated[str, typer.Argument(help="Queue item, e.g. q3.")]) -> None:
    """Remove a queued item."""
    try:
        typer.echo(f"orch: removed {JobStore().remove(item).id}")
    except StateError as exc:
        _queue_fail(exc)


@queue_app.command("move")
def queue_move(
    item: Annotated[str, typer.Argument(help="Queue item.")],
    position: Annotated[int, typer.Argument(help="Its new place; 1 is next.")],
) -> None:
    """Reorder the queue."""
    try:
        typer.echo(f"orch: {item} is now number {JobStore().move(item, position)}")
    except StateError as exc:
        _queue_fail(exc)


@queue_app.command("auto-resume")
def queue_auto_resume(
    item: Annotated[str, typer.Argument(help="Queue item, or a started run.")],
    setting: Annotated[str, typer.Argument(help="on or off.")],
) -> None:
    """Whether it resumes by itself after a usage limit."""
    if setting not in ("on", "off"):
        _fail("orch: say on or off")
    try:
        job = JobStore().set_auto_resume(item, setting == "on")
    except StateError as exc:
        _queue_fail(exc)
    typer.echo(f"orch: {job.id}: auto-resume {setting}")


def _stop_on_signal(*_: object) -> None:
    raise KeyboardInterrupt


@app.command()
def serve() -> None:
    """Run the queue and answer Telegram, until stopped. One per user."""
    try:
        user = load_user_config()
    except ConfigError as exc:
        _fail(exc)
    lock = acquire_service_lock()
    if lock is None:
        _fail("orch: serve is already running")
    echo = service_echo()
    notifier = make_notifier(user, echo)
    inbox = None
    if notifier.telegram is not None:
        inbox = Inbox(
            telegram_root(),
            notifier.telegram,
            notifier.chat_id,
            echo,
            secrets=notifier.secrets(),
        )
    for name in ("SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _stop_on_signal)
    service = Service(user, echo, notifier=notifier, inbox=inbox)
    echo(f"orch: serving{'' if inbox else ' without Telegram'} (Ctrl+C to stop)")
    try:
        service.run(Commands(user, echo), threading.Event())
    except KeyboardInterrupt:
        echo("orch: stopped")
    finally:
        lock.release()


@app.command(hidden=True)
def worker(job_id: Annotated[str, typer.Argument()]) -> None:
    """One queued run, started by `orch serve`."""
    try:
        jobs = JobStore()
        job = jobs.read().find(job_id)
        if job is None:
            _fail(f"orch: no queue item {job_id}")
        root = Path(job.repo)
        config = load_config(root)
        user = load_user_config()

        def echo(line: str) -> None:
            typer.echo(redact(line))

        notifier = make_notifier(user, echo)
        gate = make_gate(echo, notifier, Commands(user, echo, root))
        if job.run_id is None:
            outcome = run_task(
                root,
                job.task,
                plan_file=job.plan_file,
                phase=job.phase,
                docs=job.docs,
                echo=echo,
                config=config,
                user_config=user,
                asker=gate,
                notifier=notifier,
                on_start=lambda run_id: jobs.attach_run(job_id, run_id),
            )
        else:
            outcome = resume_run(
                root,
                job.run_id,
                echo=echo,
                user_config=user,
                asker=gate,
                notifier=notifier,
                account_overrides=job.use_fallback,
                automatic=True,
            )
    except (ConfigError, GitError, StateError) as exc:
        _fail(" ".join(str(exc).split()))
    _report(root, config, outcome)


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

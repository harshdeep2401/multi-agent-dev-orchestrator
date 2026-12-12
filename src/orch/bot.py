"""The Telegram commands.

They are answered by whichever orch process is polling: ``orch serve``, or a run waiting at a
gate. Queue commands only edit ``queue.json``; the service acts on it.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from orch import status
from orch.config import ConfigError
from orch.git_ops import GitError, GuardrailError
from orch.jobs import JobStore, describe, new_job, queued_line
from orch.loop import cancel_run, push_run
from orch.notify.telegram import Buttons, Reply
from orch.registry import find_run, known_repos
from orch.serve import service_line
from orch.state import StateError
from orch.usage_limits import UsageLimits
from orch.user_config import UserConfig

HELP = """\
/task <repo> <text>  queue a task
/phase <repo> <plan-file> <n> [notes]  queue one phase of a plan
/queue         what runs and what waits, and why
/remove <item>  remove a queued item
/move <item> <position>  reorder the queue
/autoresume <item|run> on|off  after a usage limit
/status [run]  runs and their state, or one in detail
/cancel <run>  cancel a run (asks to confirm; keeps its branch)
/push <run>    push and open the PR of a run that is ready
/help          this list
<run> is a run's id, or any part of it that only one run has.
To answer a question, tap a button or reply to its message."""


class Commands:
    def __init__(
        self, user: UserConfig, echo: Callable[[str], None], here: Path | None = None
    ) -> None:
        self.user = user
        self.echo = echo
        self.here = here

    def __call__(self, text: str) -> Reply | None:
        try:
            return self._run(text)
        # Nothing a message says may stop the run that happens to be polling.
        except (ConfigError, GitError, GuardrailError, StateError, OSError, ValueError) as exc:
            return str(exc)[:1000], ()

    def _run(self, text: str) -> Reply | None:
        if text.startswith("c:"):
            _, choice, run_id = text.split(":", 2)
            if choice != "y":
                return "Not cancelled.", ()
            return self._cancel(run_id)
        command, _, argument = text.partition(" ")
        # "/status@my_bot" is how Telegram writes a command picked from its menu.
        command, argument = command.partition("@")[0].lower(), argument.strip()
        self.echo(f"orch: Telegram command {command}")
        if command in ("/help", "/start"):
            return HELP, ()
        if command == "/status":
            return self._status(argument), ()
        if command in ("/task", "/phase", "/queue", "/remove", "/move", "/autoresume"):
            return self._queue(command, argument.split(maxsplit=1)), ()
        if command in ("/cancel", "/push"):
            if not argument:
                return f"Which run? {command} <run> (see /status)", ()
            repo, state = find_run(argument, self.user, self.here)
            if command == "/push":
                return push_run(repo, state.run_id, echo=self.echo, user_config=self.user), ()
            buttons: Buttons = [
                ("Yes, cancel it", f"c:y:{state.run_id}"),
                ("No", f"c:n:{state.run_id}"),
            ]
            return f"Cancel {status.line(repo, state)}?", buttons
        return f"Unknown command {command[:30]}.\n{HELP}", ()

    def _status(self, argument: str) -> str:
        if not argument:
            runs = status.overview(known_repos(self.user, self.here))
            queued = queued_line(JobStore().read())
            return "\n".join(line for line in [service_line(), *runs, queued] if line)
        repo, state = find_run(argument, self.user, self.here)
        return "\n".join(status.detail(repo, state))

    def _queue(self, command: str, words: list[str]) -> str:
        jobs = JobStore()
        if command == "/queue":
            paused = UsageLimits().paused(datetime.now())
            return "\n".join(describe(jobs.read(), self.user, paused))
        first, rest = (words[0], words[1] if len(words) > 1 else "") if words else ("", "")
        if command == "/remove" and first:
            return f"Removed {jobs.remove(first).id}."
        if command == "/move" and first and rest.isdigit():
            return f"{first} is now number {jobs.move(first, int(rest))}."
        if command == "/autoresume" and first and rest in ("on", "off"):
            job = jobs.set_auto_resume(first, rest == "on")
            return f"{job.id}: auto-resume {rest}."
        if command == "/task" and rest:
            return self._add(first, rest)
        if command == "/phase":
            parts = rest.split(maxsplit=2)
            if len(parts) >= 2:
                notes = parts[2] if len(parts) > 2 else ""
                return self._add(first, notes, plan_file=parts[0], phase=parts[1])
        return f"Usage: see /help for {command}."

    def _add(
        self, repo: str, task: str, *, plan_file: str | None = None, phase: str | None = None
    ) -> str:
        # Only repos you named in your user config can be worked on from the phone.
        entry = self.user.repos.get(repo)
        if entry is None:
            known = ", ".join(self.user.repos) or "none; add `repos:` to your user config"
            return f"Unknown repo {repo[:30]}. Known: {known}"
        job = new_job(
            Path(entry.path),
            task,
            user=self.user,
            now=datetime.now(),
            plan_file=plan_file,
            phase=phase,
        )
        job, position = JobStore().add(job)
        running = service_line()
        note = "" if "not running" not in running else "\n`orch serve` is not running: it waits."
        return f"Queued {job.id} (number {position}): {repo}: {job.label()}{note}"

    def _cancel(self, run_id: str) -> Reply:
        repo, state = find_run(run_id, self.user, self.here)
        return cancel_run(repo, state.run_id), ()

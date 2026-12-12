"""The Telegram commands: /status, /cancel, /push, /help (queue commands: milestone 10).

They are answered by whichever orch process is polling: a run waiting at a gate, or
``orch bot``.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from orch import status
from orch.config import ConfigError
from orch.git_ops import GitError, GuardrailError
from orch.loop import cancel_run, push_run
from orch.notify.telegram import Buttons, Reply
from orch.registry import find_run, known_repos
from orch.state import StateError
from orch.user_config import UserConfig

HELP = """\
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
            return "\n".join(status.overview(known_repos(self.user, self.here)))
        repo, state = find_run(argument, self.user, self.here)
        return "\n".join(status.detail(repo, state))

    def _cancel(self, run_id: str) -> Reply:
        repo, state = find_run(run_id, self.user, self.here)
        return cancel_run(repo, state.run_id), ()

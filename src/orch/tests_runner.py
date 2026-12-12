"""Run the target repo's configured commands in order; stop at the first failure."""

from __future__ import annotations

import re
import shlex
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from orch.logging_utils import redact, redact_file
from orch.proc import CommandNotFoundError, read_log, run_process
from orch.truncation import DEFAULT_MAX_CHARS, truncate_output

# Exit code reported when a command's program doesn't exist (same as a POSIX shell).
NOT_FOUND_EXIT = 127

# Set for every command unless the given env overrides them:
# - CI: test tools skip watch mode and interactive prompts.
# - PYTHONDONTWRITEBYTECODE: no __pycache__ in the worktree. Stale .pyc files can make a fixed
#   module still fail (same size + same mtime second), and they would get committed.
COMMAND_ENV_DEFAULTS: dict[str, str] = {"CI": "1", "PYTHONDONTWRITEBYTECODE": "1"}


# "61 passed", "2 failed" (pytest, jest, vitest) and "61 passing" (mocha).
_TEST_COUNT = re.compile(r"\b(\d+) (passed|failed|skipped|passing|failing|pending)\b")


# unittest: "Ran 61 tests in 0.2s".
_UNITTEST_COUNT = re.compile(r"^Ran (\d+) tests? in ")


def test_counts(output: str) -> str:
    """The counts of the last line reporting any, e.g. "61 passed, 2 skipped"; "" if none."""
    for line in reversed(output.splitlines()):
        ran = _UNITTEST_COUNT.match(line)
        if ran:
            return f"{ran[1]} tests"
        found = _TEST_COUNT.findall(line)
        if found:
            return ", ".join(f"{number} {word}" for number, word in found)
    return ""


test_counts.__test__ = False  # type: ignore[attr-defined]  # not a pytest test


@dataclass(frozen=True)
class CommandOutcome:
    name: str
    command: str
    returncode: int
    duration_s: float
    timed_out: bool
    log_path: Path
    # Cleaned and truncated output, ready to show to a model.
    excerpt: str

    @property
    def passed(self) -> bool:
        return self.returncode == 0 and not self.timed_out

    def status_word(self) -> str:
        if self.timed_out:
            return "timed out"
        if self.passed:
            return "passed"
        return f"failed (exit {self.returncode})"


@dataclass(frozen=True)
class TestResult:
    outcomes: tuple[CommandOutcome, ...]
    # Commands not run because an earlier one failed.
    skipped: tuple[str, ...] = ()

    __test__ = False  # not a pytest test class

    @property
    def passed(self) -> bool:
        return all(o.passed for o in self.outcomes) and not self.skipped

    @property
    def failed(self) -> CommandOutcome | None:
        return next((o for o in self.outcomes if not o.passed), None)

    def summary(self) -> str:
        """One line per command, for logs, the PR body and the reviewer."""
        lines = []
        for o in self.outcomes:
            counts = test_counts(o.excerpt)
            shown = f" ({counts})" if counts else ""
            lines.append(f"{o.name}: {o.status_word()} in {o.duration_s:.1f}s{shown}")
        lines += [f"{name}: skipped" for name in self.skipped]
        return "\n".join(lines)

    def feedback(self) -> str:
        """What the coder sees after a failure: which command, and its trimmed output."""
        failed = self.failed
        if failed is None:
            return "All commands passed."
        return (
            f"Command `{failed.name}` ({failed.command}) {failed.status_word()}.\n"
            f"Output (trimmed):\n{failed.excerpt}"
        )


class TestRunner(Protocol):
    def run(self, commands: Mapping[str, str], workdir: Path, label: str = "") -> TestResult: ...


class SubprocessTestRunner:
    """Runs each command without a shell, one log file each, within one timeout for the run.

    ``secrets`` are masked in the log files and excerpts, so they never reach a model.
    """

    __test__ = False

    def __init__(
        self,
        *,
        env: Mapping[str, str],
        log_dir: Path,
        timeout_s: float,
        max_excerpt_chars: int = DEFAULT_MAX_CHARS,
        secrets: Iterable[str] = (),
    ) -> None:
        self.env = {**COMMAND_ENV_DEFAULTS, **env}
        self.log_dir = log_dir
        self.timeout_s = timeout_s
        self.max_excerpt_chars = max_excerpt_chars
        self.secrets = tuple(secrets)

    def run(self, commands: Mapping[str, str], workdir: Path, label: str = "") -> TestResult:
        """Run ``commands`` (name -> command line) in order in ``workdir``.

        ``label`` prefixes the log file names, e.g. ``"step2-attempt1-"``.
        """
        outcomes: list[CommandOutcome] = []
        names = list(commands)
        deadline = time.monotonic() + self.timeout_s
        for index, name in enumerate(names):
            remaining = max(deadline - time.monotonic(), 0.0)
            outcome = self._run_one(index, name, commands[name], workdir, label, remaining)
            outcomes.append(outcome)
            if not outcome.passed:
                return TestResult(tuple(outcomes), skipped=tuple(names[index + 1 :]))
        return TestResult(tuple(outcomes))

    def _run_one(
        self,
        index: int,
        name: str,
        command: str,
        workdir: Path,
        label: str,
        timeout_s: float,
    ) -> CommandOutcome:
        safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in name)
        log_path = self.log_dir / f"{label}{index + 1:02d}-{safe_name}.log"
        argv = shlex.split(command)
        try:
            result = run_process(
                argv, cwd=workdir, env=self.env, timeout_s=timeout_s, log_path=log_path
            )
        except CommandNotFoundError as exc:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(f"{exc}\n", encoding="utf-8")
            return CommandOutcome(
                name, command, NOT_FOUND_EXIT, 0.0, False, log_path, excerpt=str(exc)
            )
        finally:
            # Also on Ctrl+C: never leave an unmasked secret on disk.
            if log_path.exists():
                redact_file(log_path, self.secrets)
        text = redact(read_log(log_path), self.secrets)
        if result.timed_out:
            text += f"\n[orch: killed after {self.timeout_s:.0f}s timeout]"
        return CommandOutcome(
            name=name,
            command=command,
            returncode=result.returncode,
            duration_s=result.duration_s,
            timed_out=result.timed_out,
            log_path=log_path,
            excerpt=truncate_output(text, self.max_excerpt_chars),
        )

"""Run a child process without a shell: output to a log file, a hard timeout, tree kill.

Used for the target repo's commands and for agent CLIs. Output goes straight to a file (not
memory) so huge outputs are safe and the log can be followed live.

Windows: programs are resolved with ``shutil.which`` (so ``npm`` finds ``npm.cmd``), and a
timeout kills the whole tree with psutil (DECISIONS.md #47). POSIX uses process groups.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO

import psutil

# After a timeout: polite stop, then this long before a hard kill.
KILL_GRACE_S = 5.0


class CommandNotFoundError(Exception):
    """The program to run doesn't exist (on PATH, or at the given path)."""


@dataclass(frozen=True)
class ProcResult:
    argv: tuple[str, ...]
    returncode: int
    duration_s: float
    timed_out: bool
    log_path: Path


def resolve_executable(program: str, cwd: Path, env: Mapping[str, str]) -> str:
    """Full path of ``program``: relative paths are resolved against ``cwd``, names via PATH."""
    if "/" in program or "\\" in program:
        # Absolute, but symlinks are not followed: a virtualenv's python is a link, and run
        # through its target it would lose the environment's packages.
        candidate = (cwd / program).absolute()
        for path in (candidate, *_windows_variants(candidate)):
            if path.is_file():
                return str(path)
        raise CommandNotFoundError(f"{program!r} not found in {cwd}")
    found = shutil.which(program, path=env.get("PATH"))
    if found is None:
        raise CommandNotFoundError(f"{program!r} not found on PATH")
    return found


def _windows_variants(path: Path) -> list[Path]:
    """On Windows, ``node_modules/.bin/tsc`` is really ``tsc.cmd``: try each PATHEXT suffix."""
    if sys.platform != "win32" or path.suffix:
        return []
    exts = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";")
    return [path.with_name(path.name + ext.lower()) for ext in exts if ext]


def _popen_kwargs() -> dict[str, object]:
    # Own process group/session, so a timeout kills the whole tree (npm -> node -> jest ...).
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def detached_popen_kwargs() -> dict[str, object]:
    """For a child that outlives one call: its own process group, so Ctrl+C here misses it."""
    return _popen_kwargs()


def kill_tree(proc: subprocess.Popen[bytes]) -> None:
    """Stop a child and everything it started, and wait for it."""
    _kill_tree(proc)
    proc.wait()


def _kill_tree(proc: subprocess.Popen[bytes]) -> None:
    if sys.platform == "win32":
        _kill_tree_psutil(proc.pid)
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=KILL_GRACE_S)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            return


def _kill_tree_psutil(pid: int) -> None:
    """Terminate ``pid`` and all its descendants, then kill whatever is left after a grace."""
    try:
        root = psutil.Process(pid)
        # Collect the tree first: once the root dies, its children can't be found from it.
        procs = [*root.children(recursive=True), root]
    except psutil.NoSuchProcess:
        return
    for p in procs:
        with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
            p.terminate()
    _, alive = psutil.wait_procs(procs, timeout=KILL_GRACE_S)
    for p in alive:
        with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
            p.kill()
    psutil.wait_procs(alive, timeout=KILL_GRACE_S)


def run_process(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout_s: float,
    log_path: Path,
    stdin_text: str | None = None,
    stderr_path: Path | None = None,
) -> ProcResult:
    """Run ``argv`` in ``cwd``; stdout and stderr go (interleaved) to ``log_path``.

    With ``stderr_path``, stderr goes there instead (agents print machine-readable JSON on
    stdout and warnings on stderr). Raises CommandNotFoundError if the program doesn't exist.
    Never raises on a non-zero exit.
    """
    if not argv:
        raise ValueError("empty argv")
    executable = resolve_executable(argv[0], cwd, env)
    full_argv = (executable, *argv[1:])
    log_path.parent.mkdir(parents=True, exist_ok=True)

    start = time.monotonic()
    timed_out = False
    with contextlib.ExitStack() as stack:
        log = stack.enter_context(log_path.open("wb"))
        err: IO[bytes] | int = subprocess.STDOUT
        if stderr_path is not None:
            stderr_path.parent.mkdir(parents=True, exist_ok=True)
            err = stack.enter_context(stderr_path.open("wb"))
        proc = subprocess.Popen(
            full_argv,
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=log,
            stderr=err,
            **_popen_kwargs(),  # type: ignore[call-overload]
        )
        try:
            if stdin_text is not None and proc.stdin is not None:
                try:
                    proc.stdin.write(stdin_text.encode("utf-8"))
                    proc.stdin.close()
                except BrokenPipeError:
                    pass
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_tree(proc)
            proc.wait()
        except BaseException:
            # Ctrl+C or any other interruption: never leave the child tree running.
            _kill_tree(proc)
            proc.wait()
            raise
    return ProcResult(
        argv=tuple(argv),
        returncode=proc.returncode,
        duration_s=time.monotonic() - start,
        timed_out=timed_out,
        log_path=log_path,
    )


def read_log(path: Path, max_bytes: int = 4_000_000) -> str:
    """Read a log for summarising: whole file if small, else the head and the (larger) tail."""
    size = path.stat().st_size
    with path.open("rb") as f:
        if size <= max_bytes:
            data = f.read()
        else:
            head = f.read(max_bytes // 4)
            f.seek(size - (max_bytes - len(head)))
            data = head + b"\n[... middle of log skipped ...]\n" + f.read()
    return data.decode("utf-8", errors="replace")

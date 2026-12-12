from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

from orch.env import child_environ
from orch.proc import CommandNotFoundError, read_log, resolve_executable, run_process
from orch.tests_runner import NOT_FOUND_EXIT, SubprocessTestRunner

from .conftest import py_cmd


def _runner(tmp_path: Path, timeout_s: float = 60, max_chars: int = 12_000) -> SubprocessTestRunner:
    return SubprocessTestRunner(
        env=dict(os.environ),
        log_dir=tmp_path / "logs",
        timeout_s=timeout_s,
        max_excerpt_chars=max_chars,
    )


def test_all_commands_pass_in_order(tmp_path: Path) -> None:
    order = tmp_path / "order.txt"
    commands = {
        name: py_cmd(f"open({str(order)!r}, 'a').write({name!r} + '\\n')")
        for name in ["install", "lint", "test"]
    }
    result = _runner(tmp_path).run(commands, tmp_path)
    assert result.passed
    assert result.failed is None
    assert order.read_text().split() == ["install", "lint", "test"]
    assert [o.name for o in result.outcomes] == ["install", "lint", "test"]
    assert "install: passed" in result.summary()
    assert result.feedback() == "All commands passed."


def test_stops_at_first_failure_and_skips_the_rest(tmp_path: Path) -> None:
    commands = {
        "lint": py_cmd("print('lint ok')"),
        "test": py_cmd("import sys; print('AssertionError: 1 != 2'); sys.exit(3)"),
        "build": py_cmd("open('built', 'w')"),
    }
    result = _runner(tmp_path).run(commands, tmp_path)
    assert not result.passed
    assert result.failed is not None
    assert result.failed.name == "test"
    assert result.failed.returncode == 3
    assert result.skipped == ("build",)
    assert not (tmp_path / "built").exists()
    assert "build: skipped" in result.summary()
    assert "test: failed (exit 3)" in result.summary()
    feedback = result.feedback()
    assert "Command `test`" in feedback
    assert "AssertionError: 1 != 2" in feedback


def test_commands_run_in_workdir(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    result = _runner(tmp_path).run({"pwd": py_cmd("import os; print(os.getcwd())")}, work)
    assert (
        str(work.resolve()) in result.outcomes[0].excerpt or str(work) in result.outcomes[0].excerpt
    )


def test_stdout_and_stderr_are_both_captured(tmp_path: Path) -> None:
    code = "import sys; print('to-stdout'); print('to-stderr', file=sys.stderr); sys.exit(1)"
    result = _runner(tmp_path).run({"t": py_cmd(code)}, tmp_path)
    excerpt = result.outcomes[0].excerpt
    assert "to-stdout" in excerpt
    assert "to-stderr" in excerpt


def test_full_log_is_kept_but_excerpt_is_trimmed(tmp_path: Path) -> None:
    code = (
        "import sys\n"
        "for i in range(20000): print(f'noise line {i}')\n"
        "print('Error: the real problem')\n"
        "for i in range(20000): print(f'more noise {i}')\n"
        "sys.exit(1)"
    )
    result = _runner(tmp_path, max_chars=3000).run({"test": py_cmd(code)}, tmp_path, label="s1-")
    outcome = result.outcomes[0]
    assert outcome.log_path.name == "s1-01-test.log"
    assert "noise line 19999" in read_log(outcome.log_path)  # full output on disk
    assert len(outcome.excerpt) <= 3000
    assert "Error: the real problem" in outcome.excerpt
    assert "more noise 19999" in outcome.excerpt  # tail kept


def test_timeout_kills_the_command(tmp_path: Path) -> None:
    start = time.monotonic()
    code = "import time; print('starting', flush=True); time.sleep(60)"
    result = _runner(tmp_path, timeout_s=1).run(
        {"slow": py_cmd(code), "next": py_cmd("")}, tmp_path
    )
    assert time.monotonic() - start < 30
    outcome = result.outcomes[0]
    assert outcome.timed_out
    assert not outcome.passed
    assert outcome.status_word() == "timed out"
    assert "killed after 1s timeout" in outcome.excerpt
    assert result.skipped == ("next",)


def test_timeout_kills_grandchildren_too(tmp_path: Path) -> None:
    marker = tmp_path / "grandchild-survived"
    grandchild = f"import time; time.sleep(4); open({str(marker)!r}, 'w')"
    code = (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {grandchild!r}])\n"
        "time.sleep(60)"
    )
    _runner(tmp_path, timeout_s=1).run({"t": py_cmd(code)}, tmp_path)
    time.sleep(5)
    assert not marker.exists()


def test_missing_program_is_a_failure_not_a_crash(tmp_path: Path) -> None:
    result = _runner(tmp_path).run({"lint": "definitely-not-a-real-tool-xyz --check"}, tmp_path)
    outcome = result.outcomes[0]
    assert outcome.returncode == NOT_FOUND_EXIT
    assert "not found on PATH" in outcome.excerpt
    assert outcome.log_path.exists()


def test_stdin_is_closed_so_prompts_cannot_hang(tmp_path: Path) -> None:
    code = "import sys; data = sys.stdin.read(); print('got', repr(data))"
    result = _runner(tmp_path, timeout_s=10).run({"t": py_cmd(code)}, tmp_path)
    assert result.passed
    assert "got ''" in result.outcomes[0].excerpt


def test_command_names_are_safe_file_names(tmp_path: Path) -> None:
    result = _runner(tmp_path).run({"e2e/smoke test": py_cmd("")}, tmp_path)
    assert result.outcomes[0].log_path.name == "01-e2e_smoke_test.log"


def test_child_env_drops_secrets(tmp_path: Path) -> None:
    env = child_environ(
        ["ANTHROPIC_API_KEY", "ORCH_NTFY_URL"],
        base={**os.environ, "ANTHROPIC_API_KEY": "sk-ant-x", "ORCH_NTFY_URL": "u", "KEEP": "1"},
        extra={"CI": "1"},
    )
    code = (
        "import os; print(sorted(k for k in ['ANTHROPIC_API_KEY','ORCH_NTFY_URL','KEEP','CI'] "
        "if k in os.environ))"
    )
    runner = SubprocessTestRunner(env=env, log_dir=tmp_path / "logs", timeout_s=30)
    result = runner.run({"t": py_cmd(code)}, tmp_path)
    assert "['CI', 'KEEP']" in result.outcomes[0].excerpt


def test_commands_get_ci_and_no_bytecode_defaults(tmp_path: Path) -> None:
    (tmp_path / "calc.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
    code = (
        "import os, calc; "
        "print('CI=' + os.environ['CI'], 'NOPYC=' + os.environ['PYTHONDONTWRITEBYTECODE'])"
    )
    env = {k: v for k, v in os.environ.items() if k not in {"CI", "PYTHONDONTWRITEBYTECODE"}}
    runner = SubprocessTestRunner(env=env, log_dir=tmp_path / "logs", timeout_s=30)
    result = runner.run({"t": py_cmd(code)}, tmp_path)
    assert "CI=1 NOPYC=1" in result.outcomes[0].excerpt
    assert not (tmp_path / "__pycache__").exists()


def test_same_size_same_second_fix_is_picked_up(tmp_path: Path) -> None:
    """Regression: a stale .pyc made a fixed module keep failing in the smoke test."""
    module = tmp_path / "calc.py"
    module.write_text("def add(a, b): return a - b\n", encoding="utf-8")
    stamp = module.stat().st_mtime
    commands = {"test": py_cmd("import calc; assert calc.add(2, 2) == 4")}
    runner = SubprocessTestRunner(env=dict(os.environ), log_dir=tmp_path / "logs", timeout_s=30)
    assert not runner.run(commands, tmp_path).passed
    module.write_text("def add(a, b): return a + b\n", encoding="utf-8")  # same size
    os.utime(module, (stamp, stamp))  # same mtime
    assert runner.run(commands, tmp_path).passed


def test_caller_env_overrides_defaults(tmp_path: Path) -> None:
    runner = SubprocessTestRunner(
        env={**os.environ, "CI": "custom"}, log_dir=tmp_path / "logs", timeout_s=30
    )
    result = runner.run({"t": py_cmd("import os; print(os.environ['CI'])")}, tmp_path)
    assert "custom" in result.outcomes[0].excerpt


def test_resolve_executable_relative_path(tmp_path: Path) -> None:
    script = tmp_path / "tool.sh"
    script.write_text("", encoding="utf-8")
    assert resolve_executable("./tool.sh", tmp_path, os.environ) == str(script.resolve())
    with pytest.raises(CommandNotFoundError, match="not found in"):
        resolve_executable("./missing.sh", tmp_path, os.environ)


def test_run_process_with_stdin(tmp_path: Path) -> None:
    result = run_process(
        [sys.executable, "-c", "import sys; print(sys.stdin.read().upper())"],
        cwd=tmp_path,
        env=os.environ,
        timeout_s=30,
        log_path=tmp_path / "p.log",
        stdin_text="hello agent",
    )
    assert result.returncode == 0
    assert "HELLO AGENT" in read_log(result.log_path)


def test_read_log_large_file_keeps_head_and_tail(tmp_path: Path) -> None:
    log = tmp_path / "big.log"
    log.write_bytes(b"HEAD\n" + b"x" * 1000 + b"\nTAIL\n")
    text = read_log(log, max_bytes=200)
    assert text.startswith("HEAD")
    assert text.rstrip().endswith("TAIL")
    assert "skipped" in text


@pytest.mark.skipif(sys.platform == "win32", reason="creating symlinks needs extra rights")
def test_resolve_executable_keeps_symlinks(tmp_path: Path) -> None:
    target = tmp_path / "base-python"
    target.write_text("", encoding="utf-8")
    link = tmp_path / "venv-python"
    link.symlink_to(target)
    assert resolve_executable("./venv-python", tmp_path, os.environ) == str(link)


@pytest.mark.skipif(sys.platform != "win32", reason="PATHEXT lookup is Windows-only")
def test_resolve_executable_finds_cmd_shim(tmp_path: Path) -> None:
    shim = tmp_path / "node_modules" / ".bin" / "tsc.cmd"
    shim.parent.mkdir(parents=True)
    shim.write_text("@echo off\n", encoding="utf-8")
    found = resolve_executable("node_modules/.bin/tsc", tmp_path, os.environ)
    assert Path(found).name.lower() == "tsc.cmd"


def test_secrets_are_masked_in_log_and_excerpt(tmp_path: Path) -> None:
    runner = SubprocessTestRunner(
        env=dict(os.environ), log_dir=tmp_path / "logs", timeout_s=30, secrets=["hunter2-secret"]
    )
    result = runner.run({"leak": py_cmd("print('value hunter2-secret end')")}, tmp_path)
    [outcome] = result.outcomes
    assert "value ***REDACTED*** end" in outcome.excerpt
    assert "hunter2-secret" not in outcome.log_path.read_text(encoding="utf-8")


def test_timeout_covers_all_commands_together(tmp_path: Path) -> None:
    runner = SubprocessTestRunner(env=dict(os.environ), log_dir=tmp_path / "logs", timeout_s=3)
    sleep = py_cmd("import time; time.sleep(2)")
    result = runner.run({"a": sleep, "b": sleep}, tmp_path)
    assert [o.timed_out for o in result.outcomes] == [False, True]

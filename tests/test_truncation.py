from __future__ import annotations

from orch.truncation import MAX_LINE_CHARS, clean, truncate_output


def _noise(n: int, prefix: str = "ok") -> list[str]:
    return [f"{prefix} line {i}: compiling module_{i} ... done" for i in range(n)]


def test_short_output_is_unchanged_apart_from_cleaning() -> None:
    assert truncate_output("all good\n2 passed") == "all good\n2 passed"


def test_clean_strips_ansi_and_progress_bars() -> None:
    raw = "\x1b[31mFAIL\x1b[0m test\r\nprogress 10%\rprogress 50%\rprogress 100%\n"
    assert clean(raw) == "FAIL test\nprogress 100%\n"


def test_long_output_respects_budget() -> None:
    text = "\n".join(_noise(5000))
    out = truncate_output(text, max_chars=4000)
    assert len(out) <= 4000
    assert "lines omitted" in out


def test_keeps_head_and_tail() -> None:
    lines = ["> npm test", "> jest --ci", *_noise(3000), "Tests: 1 failed, 99 passed", "Done."]
    out = truncate_output("\n".join(lines), max_chars=3000)
    assert out.startswith("> npm test\n> jest --ci")
    assert out.endswith("Tests: 1 failed, 99 passed\nDone.")


def test_keeps_failures_buried_in_the_middle_with_context() -> None:
    lines = [
        *_noise(1500),
        "  at setup (src/db.ts:10)",
        "  in test_user_creation",
        "AssertionError: expected 200 but got 500",
        "  at Object.<anonymous> (src/user.test.ts:42:17)",
        *_noise(1500, prefix="later"),
    ]
    out = truncate_output("\n".join(lines), max_chars=4000)
    assert "AssertionError: expected 200 but got 500" in out
    assert "in test_user_creation" in out  # context before
    assert "src/user.test.ts:42:17" in out  # context after


def test_python_traceback_is_kept() -> None:
    lines = [
        *_noise(2000),
        "Traceback (most recent call last):",
        '  File "app.py", line 3, in <module>',
        "ZeroDivisionError: division by zero",
        *_noise(2000, prefix="after"),
    ]
    out = truncate_output("\n".join(lines), max_chars=4000)
    assert "Traceback (most recent call last):" in out
    assert "ZeroDivisionError: division by zero" in out


def test_many_failures_still_fit_the_budget() -> None:
    lines = [f"FAIL test_{i}: expected {i} got {i + 1}" for i in range(5000)]
    out = truncate_output("\n".join(lines), max_chars=3000)
    assert len(out) <= 3000
    assert "FAIL test_0:" in out
    assert "FAIL test_4999:" in out


def test_giant_single_line_is_clipped() -> None:
    blob = "x" * 100_000
    out = truncate_output(f"start\n{blob}\nerror: bundle too big\nend", max_chars=2000)
    assert len(out) <= 2000
    assert "chars cut" in out
    assert "error: bundle too big" in out
    assert all(len(line) <= MAX_LINE_CHARS + 40 for line in out.splitlines())


def test_no_failure_lines_still_gives_head_and_tail() -> None:
    out = truncate_output("\n".join(_noise(4000)), max_chars=2000)
    assert out.splitlines()[0].startswith("ok line 0")
    assert out.splitlines()[-1].startswith("ok line 3999")

"""Run everything CI runs: lint, format check, type check, tests.

Usage: uv run python scripts/check.py [--fix]
"""

from __future__ import annotations

import subprocess
import sys
import time

STEPS: list[tuple[str, list[str]]] = [
    ("lint", ["ruff", "check", "."]),
    ("format", ["ruff", "format", "--check", "."]),
    ("types", ["mypy"]),
    ("tests", ["pytest", "-q"]),
]
FIX_STEPS: list[tuple[str, list[str]]] = [
    ("lint --fix", ["ruff", "check", "--fix", "."]),
    ("format", ["ruff", "format", "."]),
]


def main() -> int:
    steps = (FIX_STEPS if "--fix" in sys.argv[1:] else []) + STEPS
    failed: list[str] = []
    for name, argv in steps:
        print(f"== {name}: {' '.join(argv)}", flush=True)
        start = time.monotonic()
        code = subprocess.run([sys.executable, "-m", *argv], check=False).returncode
        print(f"   {name}: {'ok' if code == 0 else 'FAILED'} ({time.monotonic() - start:.1f}s)")
        if code != 0:
            failed.append(name)
    print("\nAll checks passed." if not failed else f"\nFailed: {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

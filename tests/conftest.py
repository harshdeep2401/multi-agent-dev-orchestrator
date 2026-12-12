from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

FULL_CONFIG = textwrap.dedent(
    """\
    project_name: example
    base_branch: main
    instructions_file: AGENTS.md

    roles:
      planner:  { backend: claude_code, model: claude-opus-5-5 }
      coder:    { backend: claude_code, model: claude-sonnet-5-5 }
      reviewer: { backend: codex,       model: gpt-6-luna, effort: medium }

    tests:
      fast:
        commands: ["npm ci", "npm run lint", "npm test"]
      full:
        commands: ["npm run build"]

    limits:
      max_fix_attempts_per_step: 3
      max_review_rounds: 2
      max_runtime_minutes: 120

    protected_paths:
      - "prisma/schema.prisma"
      - "**/auth/**"
      - ".github/workflows/**"
      - "orchestrator.yaml"
      - "AGENTS.md"
    """
)

MINIMAL_CONFIG = textwrap.dedent(
    """\
    project_name: tiny
    tests: { fast: { commands: ["python -m pytest"] } }
    """
)

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


@pytest.fixture(autouse=True)
def isolated_user_dirs(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """No test reads your real user config, writes your usage ledger or your home folder."""
    home = tmp_path_factory.mktemp("user-dirs")
    # HOME/USERPROFILE: run worktrees default to ~/orch-worktrees.
    for variable in (
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "XDG_CONFIG_HOME",
        "XDG_STATE_HOME",
    ):
        monkeypatch.setenv(variable, str(home / variable))
    monkeypatch.delenv("ORCH_CONFIG", raising=False)
    return home


@pytest.fixture
def full_config_text() -> str:
    return FULL_CONFIG


@pytest.fixture
def minimal_config_text() -> str:
    return MINIMAL_CONFIG


def py_cmd(code: str) -> str:
    """A command line running ``code`` with this Python, safe for shlex on every OS."""
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        [
            "git",
            "-c",
            "user.email=orch-test@example.test",
            "-c",
            "user.name=orch test",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    """A repo with one commit on ``main``, inside its own parent dir (worktrees go beside it)."""
    repo = tmp_path / "proj"
    repo.mkdir()
    git(repo, "init", "--quiet", "--initial-branch=main")
    git(repo, "config", "user.email", "orch-test@example.test")
    git(repo, "config", "user.name", "orch test")
    git(repo, "config", "commit.gpgsign", "false")
    # Bytes, not text mode: on Windows text mode would write CRLF.
    (repo / "README.md").write_bytes(b"hello\n")
    (repo / ".gitignore").write_bytes(b".orch/\n")
    git(repo, "add", "--all")
    git(repo, "commit", "--quiet", "-m", "init")
    return repo

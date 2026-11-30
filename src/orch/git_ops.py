"""Git operations: run worktrees on ``orch/…`` branches, diffs, commits, pushes.

Guardrail: every operation that writes (commit, push) refuses to act on anything but an
``orch/`` branch, and never on the base branch. This is enforced here, in code, not in prompts.
"""

from __future__ import annotations

import re
import subprocess
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

WORK_BRANCH_PREFIX = "orch/"
SLUG_MAX_LEN = 40
GIT_TIMEOUT_S = 120


class GitError(Exception):
    """A git command failed."""


class GuardrailError(Exception):
    """An operation would touch something orch must never touch."""


class DirtyRepoError(GitError):
    """The repo has uncommitted changes to tracked files."""


@dataclass(frozen=True)
class Worktree:
    path: Path
    branch: str
    base_branch: str
    base_sha: str


def slugify(text: str, max_len: int = SLUG_MAX_LEN) -> str:
    """``"Add dark-mode toggle!"`` -> ``"add-dark-mode-toggle"``. Never empty."""
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    if len(slug) > max_len:
        slug = slug[:max_len].rsplit("-", 1)[0] or slug[:max_len]
    return slug.strip("-") or "task"


def make_branch_name(task: str, now: datetime) -> str:
    return f"{WORK_BRANCH_PREFIX}{slugify(task)}-{now:%Y%m%d-%H%M%S}"


def assert_work_branch(branch: str, base_branch: str) -> None:
    if branch == base_branch or not branch.startswith(WORK_BRANCH_PREFIX):
        raise GuardrailError(
            f"refusing to write to branch {branch!r}: orch only writes to "
            f"{WORK_BRANCH_PREFIX}* branches, never to {base_branch!r}"
        )


class Git:
    """Thin wrapper: ``git`` with an argument list, in one directory, no shell."""

    def __init__(self, cwd: Path, env: Mapping[str, str] | None = None) -> None:
        self.cwd = cwd
        self.env = dict(env) if env is not None else None

    def run(self, *args: str, check: bool = True, input_text: str | None = None) -> str:
        try:
            proc = subprocess.run(
                ["git", *args],
                cwd=self.cwd,
                env=self.env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                input=input_text,
                stdin=None if input_text is not None else subprocess.DEVNULL,
                timeout=GIT_TIMEOUT_S,
                check=False,
            )
        except FileNotFoundError as exc:
            raise GitError("git not found on PATH") from exc
        except subprocess.TimeoutExpired as exc:
            raise GitError(f"git {' '.join(args)} timed out") from exc
        if check and proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            raise GitError(f"git {' '.join(args)} failed ({proc.returncode}): {detail}")
        return proc.stdout

    def succeeds(self, *args: str) -> bool:
        """True if the git command exits 0 (for yes/no queries like ``diff --quiet``)."""
        try:
            proc = subprocess.run(
                ["git", *args],
                cwd=self.cwd,
                env=self.env,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=GIT_TIMEOUT_S,
                check=False,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise GitError(f"git {' '.join(args)} could not run: {exc}") from exc
        return proc.returncode == 0

    # ---------------------------------------------------------------- queries

    def toplevel(self) -> Path:
        return Path(self.run("rev-parse", "--show-toplevel").strip())

    def current_branch(self) -> str:
        return self.run("rev-parse", "--abbrev-ref", "HEAD").strip()

    def branch_exists(self, name: str) -> bool:
        return self.succeeds("rev-parse", "--verify", "--quiet", f"refs/heads/{name}")

    def rev(self, ref: str) -> str:
        return self.run("rev-parse", "--verify", f"{ref}^{{commit}}").strip()

    def status_porcelain(self) -> list[str]:
        # --no-renames: a rename shows as delete + add, so every entry is "XY path".
        out = self.run("status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames")
        return [entry for entry in out.split("\0") if entry]

    def tracked_changes(self) -> list[str]:
        """Paths with staged or unstaged changes to tracked files (untracked files excluded)."""
        return [e[3:] for e in self.status_porcelain() if not e.startswith("??")]

    def untracked_files(self) -> list[str]:
        return [e[3:] for e in self.status_porcelain() if e.startswith("??")]

    def ensure_clean(self) -> None:
        dirty = self.tracked_changes()
        if dirty:
            shown = ", ".join(dirty[:5]) + (" …" if len(dirty) > 5 else "")
            raise DirtyRepoError(
                f"uncommitted changes to tracked files ({shown}); commit or stash them first"
            )

    def changed_files(self, base: str) -> list[str]:
        """Every path that differs from ``base``: committed, uncommitted and untracked."""
        diffed = self.run("diff", "--name-only", "--no-renames", "-z", base).split("\0")
        names = [p for p in diffed if p] + self.untracked_files()
        return sorted(dict.fromkeys(names))

    def diff(self, base: str, head: str = "HEAD") -> str:
        """Committed changes on ``head`` since it branched from ``base``."""
        return self.run("diff", "--no-color", "--no-ext-diff", f"{base}...{head}")

    def diff_stat(self, base: str, head: str = "HEAD") -> str:
        return self.run("diff", "--stat", "--no-color", f"{base}...{head}")

    # ---------------------------------------------------------------- writes (guarded)

    def commit_all(self, message: str, base_branch: str) -> str | None:
        """Stage everything and commit on the current work branch. None if nothing changed."""
        assert_work_branch(self.current_branch(), base_branch)
        self.run("add", "--all")
        if self.succeeds("diff", "--cached", "--quiet"):
            return None
        self.run("commit", "--quiet", "--file", "-", input_text=message)
        return self.rev("HEAD")

    def push(self, branch: str, base_branch: str, remote: str = "origin") -> None:
        assert_work_branch(branch, base_branch)
        # Explicit refspec: push exactly this branch to the same name, nothing else.
        self.run("push", "--set-upstream", remote, f"refs/heads/{branch}:refs/heads/{branch}")


def create_worktree(
    repo_root: Path,
    *,
    base_branch: str,
    task: str,
    worktree_root: Path,
    run_id: str,
    now: datetime,
) -> Worktree:
    """New ``orch/<slug>-<timestamp>`` branch from ``base_branch``, checked out in its own dir.

    The user's checkout is never modified. Requires no uncommitted changes to tracked files
    (they wouldn't be in the worktree, so the agent would work on stale code).
    """
    git = Git(repo_root)
    git.ensure_clean()
    if not git.branch_exists(base_branch):
        raise GitError(f"base branch {base_branch!r} does not exist")
    base_sha = git.rev(f"refs/heads/{base_branch}")

    branch = make_branch_name(task, now)
    suffix = 2
    while git.branch_exists(branch):
        branch = f"{make_branch_name(task, now)}-{suffix}"
        suffix += 1
    assert_work_branch(branch, base_branch)

    path = worktree_root / run_id
    if path.exists():
        raise GitError(f"worktree path already exists: {path}")
    worktree_root.mkdir(parents=True, exist_ok=True)
    git.run("worktree", "add", "--quiet", "-b", branch, str(path), base_sha)
    return Worktree(path=path, branch=branch, base_branch=base_branch, base_sha=base_sha)


def remove_worktree(repo_root: Path, path: Path) -> None:
    """Remove the worktree directory. The branch (and its commits) is kept."""
    git = Git(repo_root)
    git.run("worktree", "remove", "--force", str(path))
    git.run("worktree", "prune")


def list_worktrees(repo_root: Path) -> Sequence[dict[str, str]]:
    out = Git(repo_root).run("worktree", "list", "--porcelain")
    entries: list[dict[str, str]] = []
    for block in out.strip().split("\n\n"):
        entry: dict[str, str] = {}
        for line in block.splitlines():
            key, _, value = line.partition(" ")
            entry[key] = value
        if entry:
            entries.append(entry)
    return entries

from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from orch.git_ops import (
    DirtyRepoError,
    Git,
    GitError,
    GuardrailError,
    WorktreeLockedError,
    assert_work_branch,
    create_worktree,
    list_worktrees,
    make_branch_name,
    remove_worktree,
    slugify,
)

from .conftest import git, needs_git

NOW = datetime(2026, 11, 30, 9, 5, 7)


@pytest.mark.parametrize(
    ("task", "slug"),
    [
        ("Add dark-mode toggle!", "add-dark-mode-toggle"),
        ("  Fix   the LOGIN bug  ", "fix-the-login-bug"),
        ("Résumé upload ✨", "resume-upload"),
        ("!!!", "task"),
        ("", "task"),
        (
            "implement a very long feature name that goes on and on forever",
            "implement-a-very-long-feature-name-that",
        ),
    ],
)
def test_slugify(task: str, slug: str) -> None:
    assert slugify(task) == slug
    assert len(slugify(task)) <= 40


def test_branch_name() -> None:
    assert make_branch_name("Add CSV export", NOW) == "orch/add-csv-export-20261130-090507"


@pytest.mark.parametrize("branch", ["main", "feature/x", "orchx/y", "develop"])
def test_guardrail_rejects_non_work_branches(branch: str) -> None:
    with pytest.raises(GuardrailError):
        assert_work_branch(branch, "main")


def test_guardrail_rejects_base_even_if_prefixed() -> None:
    with pytest.raises(GuardrailError):
        assert_work_branch("orch/base", "orch/base")


def test_guardrail_accepts_work_branch() -> None:
    assert_work_branch("orch/x-20261130-090507", "main")


# --------------------------------------------------------------------------- real git


def _new_worktree(repo: Path, task: str = "Add CSV export", run_id: str = "run1") -> Path:
    wt = create_worktree(
        repo,
        base_branch="main",
        task=task,
        worktree_root=repo.parent / "proj-orch-worktrees",
        run_id=run_id,
        now=NOW,
    )
    return wt.path


@needs_git
def test_create_worktree_leaves_user_checkout_alone(git_repo: Path) -> None:
    before = git(git_repo, "rev-parse", "HEAD")
    wt = create_worktree(
        git_repo,
        base_branch="main",
        task="Add CSV export",
        worktree_root=git_repo.parent / "proj-orch-worktrees",
        run_id="run1",
        now=NOW,
    )
    assert wt.path == git_repo.parent / "proj-orch-worktrees" / "run1"
    assert wt.branch == "orch/add-csv-export-20261130-090507"
    assert wt.base_sha == before.strip()
    assert (wt.path / "README.md").read_text(encoding="utf-8") == "hello\n"
    assert Git(wt.path).current_branch() == wt.branch
    # The user's checkout is still on main at the same commit.
    assert Git(git_repo).current_branch() == "main"
    assert git(git_repo, "rev-parse", "HEAD") == before
    assert any(e.get("branch") == f"refs/heads/{wt.branch}" for e in list_worktrees(git_repo))


@needs_git
def test_same_task_twice_gets_a_unique_branch(git_repo: Path) -> None:
    first = create_worktree(
        git_repo, base_branch="main", task="t", worktree_root=git_repo.parent / "w",
        run_id="a", now=NOW,
    )  # fmt: skip
    second = create_worktree(
        git_repo, base_branch="main", task="t", worktree_root=git_repo.parent / "w",
        run_id="b", now=NOW,
    )  # fmt: skip
    assert first.branch != second.branch
    assert second.branch.endswith("-2")


@needs_git
def test_dirty_repo_is_refused(git_repo: Path) -> None:
    (git_repo / "README.md").write_text("changed\n", encoding="utf-8")
    with pytest.raises(DirtyRepoError, match=r"README\.md"):
        _new_worktree(git_repo)


@needs_git
def test_untracked_files_do_not_block(git_repo: Path) -> None:
    (git_repo / "scratch.txt").write_text("notes\n", encoding="utf-8")
    path = _new_worktree(git_repo)
    assert not (path / "scratch.txt").exists()


@needs_git
def test_missing_base_branch(git_repo: Path) -> None:
    with pytest.raises(GitError, match="does not exist"):
        create_worktree(
            git_repo, base_branch="develop", task="t", worktree_root=git_repo.parent / "w",
            run_id="a", now=NOW,
        )  # fmt: skip


@needs_git
def test_existing_worktree_path_is_refused(git_repo: Path) -> None:
    (git_repo.parent / "proj-orch-worktrees" / "run1").mkdir(parents=True)
    with pytest.raises(GitError, match="already exists"):
        _new_worktree(git_repo)


@needs_git
def test_commit_diff_and_changed_files(git_repo: Path) -> None:
    path = _new_worktree(git_repo)
    wt = Git(path)
    (path / "README.md").write_text("hello\nworld\n", encoding="utf-8")
    (path / "src").mkdir()
    (path / "src" / "new.py").write_text("x = 1\n", encoding="utf-8")
    assert wt.changed_files("main") == ["README.md", "src/new.py"]

    sha = wt.commit_all("feat: add new module\n\nBody line.", base_branch="main")
    assert sha is not None
    assert wt.rev("HEAD") == sha
    assert git(path, "log", "-1", "--format=%B").strip() == "feat: add new module\n\nBody line."
    diff = wt.diff("main")
    assert "+world" in diff
    assert "src/new.py" in diff
    assert "2 files changed" in wt.diff_stat("main")
    assert wt.changed_files("main") == ["README.md", "src/new.py"]
    # main is untouched.
    assert "world" not in (git_repo / "README.md").read_text(encoding="utf-8")


@needs_git
def test_commit_with_nothing_to_commit(git_repo: Path) -> None:
    wt = Git(_new_worktree(git_repo))
    assert wt.commit_all("chore: nothing", base_branch="main") is None


@needs_git
def test_commit_refuses_on_base_branch(git_repo: Path) -> None:
    (git_repo / "README.md").write_text("changed\n", encoding="utf-8")
    with pytest.raises(GuardrailError):
        Git(git_repo).commit_all("bad", base_branch="main")
    # Nothing was staged or committed.
    assert git(git_repo, "diff", "--cached", "--name-only") == ""


@needs_git
def test_push_refuses_base_branch(git_repo: Path) -> None:
    with pytest.raises(GuardrailError):
        Git(git_repo).push("main", base_branch="main")


@needs_git
def test_push_to_remote(git_repo: Path, tmp_path: Path) -> None:
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "--quiet", "--bare", str(remote))
    git(git_repo, "remote", "add", "origin", str(remote))
    path = _new_worktree(git_repo)
    wt = Git(path)
    (path / "a.txt").write_text("a\n", encoding="utf-8")
    wt.commit_all("feat: a", base_branch="main")
    branch = wt.current_branch()
    wt.push(branch, base_branch="main")
    assert branch in git(remote, "branch", "--list")
    assert "main" not in git(remote, "branch", "--list")


@needs_git
def test_remove_worktree_keeps_branch(git_repo: Path) -> None:
    path = _new_worktree(git_repo)
    branch = Git(path).current_branch()
    remove_worktree(git_repo, path)
    assert not path.exists()
    assert Git(git_repo).branch_exists(branch)


@needs_git
def test_git_error_carries_stderr(git_repo: Path) -> None:
    with pytest.raises(GitError, match=r"unknown revision|bad revision|Needed a single revision"):
        Git(git_repo).rev("does-not-exist")


@needs_git
def test_worktree_keeps_lf_even_with_autocrlf_true(git_repo: Path) -> None:
    # Git for Windows sets core.autocrlf=true system-wide; orch must not convert line endings.
    git(git_repo, "config", "core.autocrlf", "true")
    path = _new_worktree(git_repo)
    assert (path / "README.md").read_bytes() == b"hello\n"
    (path / "new.txt").write_bytes(b"a\nb\n")
    Git(path, worktree=True).commit_all("feat: add file", base_branch="main")
    assert git(path, "cat-file", "-p", "HEAD:new.txt") == "a\nb\n"


def test_git_settings_for_checkout_and_worktree(tmp_path: Path) -> None:
    assert Git(tmp_path).argv("status")[1:] == ["-c", "core.longpaths=true", "status"]
    assert Git(tmp_path, worktree=True).argv("status")[1:] == [
        "-c",
        "core.longpaths=true",
        "-c",
        "core.autocrlf=false",
        "status",
    ]


@needs_git
def test_crlf_checkout_with_autocrlf_true_is_not_dirty(git_repo: Path) -> None:
    # Git for Windows: autocrlf=true checks LF blobs out as CRLF. That checkout is clean.
    git(git_repo, "config", "core.autocrlf", "true")
    git(git_repo, "rm", "--quiet", "--cached", "-r", ".")
    git(git_repo, "reset", "--quiet", "--hard")  # a real checkout, as Git for Windows makes
    assert (git_repo / "README.md").read_bytes() == b"hello\r\n"
    Git(git_repo).ensure_clean()
    # Read with autocrlf=false, the same checkout looks modified: why it is worktree-only.
    # Git only re-reads a file whose timestamp changed; move it, or the answer depends on timing.
    stat = (git_repo / "README.md").stat()
    os.utime(git_repo / "README.md", ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
    assert Git(git_repo, worktree=True).tracked_changes() != []
    path = _new_worktree(git_repo)
    assert (path / "README.md").read_bytes() == b"hello\n"


@needs_git
def test_remove_worktree_retries_while_locked(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _new_worktree(git_repo)
    real_run = Git.run
    failures = {"left": 2}

    def flaky_run(self: Git, *args: str, **kwargs: Any) -> str:
        if args[:2] == ("worktree", "remove") and failures["left"]:
            failures["left"] -= 1
            raise GitError("Permission denied: file is in use")
        return real_run(self, *args, **kwargs)

    monkeypatch.setattr(Git, "run", flaky_run)
    waits: list[float] = []
    remove_worktree(git_repo, path, delays_s=(0.1, 0.2, 0.4), sleep=waits.append)
    assert waits == [0.1, 0.2]
    assert not path.exists()


@needs_git
def test_remove_worktree_gives_up_with_a_clear_error(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _new_worktree(git_repo)
    real_run = Git.run

    def locked_run(self: Git, *args: str, **kwargs: Any) -> str:
        if args[:2] == ("worktree", "remove"):
            raise GitError("Permission denied: file is in use")
        return real_run(self, *args, **kwargs)

    monkeypatch.setattr(Git, "run", locked_run)
    waits: list[float] = []
    with pytest.raises(WorktreeLockedError, match="after 3 tries") as info:
        remove_worktree(git_repo, path, delays_s=(0.1, 0.2), sleep=waits.append)
    assert str(path) in str(info.value)
    assert waits == [0.1, 0.2]


@needs_git
def test_remove_worktree_deletes_leftovers_git_unregistered(git_repo: Path) -> None:
    path = _new_worktree(git_repo)
    git(git_repo, "worktree", "remove", "--force", str(path))
    path.mkdir()
    (path / "leftover.log").write_text("x", encoding="utf-8")
    remove_worktree(git_repo, path, sleep=lambda _: None)
    assert not path.exists()


@needs_git
@pytest.mark.skipif(sys.platform != "win32", reason="only Windows locks open files")
def test_remove_worktree_waits_for_a_real_lock(git_repo: Path) -> None:
    path = _new_worktree(git_repo)
    handle = (path / "README.md").open("rb")  # an open file blocks deletion on Windows
    waits: list[float] = []

    def close_editor(delay: float) -> None:
        waits.append(delay)
        handle.close()  # as if the editor holding the file had been closed

    try:
        remove_worktree(git_repo, path, delays_s=(0.1,), sleep=close_editor)
    finally:
        handle.close()
    assert waits == [0.1]  # the first try really hit the lock
    assert not path.exists()

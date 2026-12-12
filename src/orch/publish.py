"""The push gate, the push and the pull request. orch never merges.

``gh`` flags checked against gh 2.106.1 (2026-12-12): ``pr view <branch> --json url,state`` and
``pr create --base --head --title --body-file -``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping

from orch import choices
from orch.accounts import stripped_env_vars
from orch.brief import Brief
from orch.context import RunContext
from orch.env import child_environ
from orch.git_ops import Git, GitError
from orch.logging_utils import redact
from orch.plan import Plan
from orch.prbody import pr_body, pr_title
from orch.proc import CommandNotFoundError, run_process

# The GitHub CLI; tests point this at a fake.
GH_COMMAND: tuple[str, ...] = ("gh",)
GH_TIMEOUT_S = 120


class PublishError(Exception):
    """The PR could not be opened."""


def _branch(run: RunContext) -> str:
    if run.state.branch is None:
        raise PublishError(f"run {run.state.run_id} has no branch")
    return run.state.branch


def _gh(
    run: RunContext, env: Mapping[str, str], label: str, args: list[str], stdin: str = ""
) -> str:
    logs = run.store.logs_dir(run.state.run_id)
    out, err = logs / f"gh-{label}.log", logs / f"gh-{label}.err.log"
    try:
        result = run_process(
            [*GH_COMMAND, *args],
            cwd=run.repo_root,
            env=env,
            timeout_s=GH_TIMEOUT_S,
            log_path=out,
            stderr_path=err,
            stdin_text=stdin or None,
        )
    except CommandNotFoundError as exc:
        raise PublishError(f"gh is not installed: {exc}") from exc
    if result.timed_out or result.returncode != 0:
        detail = err.read_text(encoding="utf-8", errors="replace").strip()
        first = detail.splitlines()[0] if detail else "timed out or printed nothing"
        raise PublishError(f"gh {' '.join(args[:2])} failed: {first}")
    return out.read_text(encoding="utf-8", errors="replace").strip()


def _open_pr(run: RunContext, brief: Brief, plan: Plan, env: Mapping[str, str]) -> str:
    """The URL of the branch's open PR, creating it if there is none."""
    state = run.state
    branch = _branch(run)
    try:
        found = json.loads(_gh(run, env, "view", ["pr", "view", branch, "--json", "url,state"]))
        if found.get("state") == "OPEN":
            return str(found["url"])
    except (PublishError, ValueError, KeyError):
        pass  # no PR yet (or gh is missing: creating it says so)
    history_file = run.store.path(state.run_id, "review.json")
    history = json.loads(history_file.read_text(encoding="utf-8")) if history_file.is_file() else []
    git = Git(run.repo_root)
    work = [w.commit for w in [*state.steps, *state.fixes] if w.commit]
    subjects = [git.run("log", "-1", "--format=%s", sha).strip() for sha in work]
    body = pr_body(brief, plan, state, history, run.config.tests.manual)
    args = ["pr", "create", "--base", state.base_branch, "--head", branch]
    args += ["--title", redact(pr_title(brief, subjects), run.secrets), "--body-file", "-"]
    lines = _gh(run, env, "create", args, stdin=redact(body, run.secrets)).splitlines()
    url = next((line for line in reversed(lines) if line.startswith("https://")), "")
    if not url:
        raise PublishError("gh pr create printed no URL")
    return url


def _not_pushed(run: RunContext, why: str) -> None:
    run.state.pending = None
    run.move("ready_not_pushed", why)
    run.echo(f"orch: not pushed: {why}")
    what = "the PR is not open" if run.state.pushed else "not pushed"
    run.notify(
        f"Branch ready, {what}: {why}\nLater: /push {run.state.run_id} "
        f"or `orch push {run.state.run_id}`"
    )


def _summary(run: RunContext) -> list[str]:
    state = run.state
    work = [w.commit for w in [*state.steps, *state.fixes] if w.commit]
    facts = [f"{len(work) + bool(state.writeback_commit)} commit(s) on {state.branch}"]
    facts += [f"{tier}: {'; '.join(s.splitlines())}" for tier, s in state.checks.items()]
    if state.verdict:
        verdict = "approved" if state.verdict == "approve" else "changes requested (accepted)"
        facts.append(f"review {verdict}, {state.review_rounds} round(s)")
    skipped = [s.title for s in state.steps if s.status == "skipped"]
    skipped += [f.name for f in state.fixes if f.status == "skipped"]
    if skipped:
        facts.append(f"skipped: {', '.join(skipped)}")
    return facts


def publish(run: RunContext, brief: Brief, plan: Plan, *, asked: bool = False) -> None:
    """Push the run's branch and open its PR, after your yes unless ``push: auto``.

    ``asked`` means you just said so (``orch push``). Ends in ``done`` or ``ready_not_pushed``.
    """
    state = run.state
    branch = _branch(run)
    env = child_environ(
        stripped_env_vars(run.user),
        extra={"GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"},
    )
    try:
        git = Git(run.repo_root, env=env)
        if not git.has_remote():
            _not_pushed(run, "there is no `origin` remote")
            return
        if not (asked or state.pushed or run.config.push == "auto"):
            answer = run.try_ask(choices.push(branch, _summary(run)), phase="waiting_push")
            if answer is None or answer.key != "push":
                _not_pushed(run, "you said not now" if answer else "nobody to ask")
                return
        state.pending = None
        git.push(branch, state.base_branch)
        state.pushed = True
        run.store.save(state)
        run.echo(f"orch: pushed {branch}")
        state.pr_url = _open_pr(run, brief, plan, env)
    except (GitError, PublishError) as exc:
        _not_pushed(run, redact(str(exc), run.secrets).splitlines()[0][:300])
        return
    run.move("done", state.pr_url)
    run.echo(f"orch: PR: {state.pr_url}")
    run.notify(f"PR ready: {state.pr_url}")

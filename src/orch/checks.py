"""``orch config check``: validate config and that the tools, keys and commands it needs exist."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Protocol

from orch.config import API_KEY_ENV, CONFIG_FILENAME, ConfigError, OrchestratorConfig, load_config
from orch.env import DOTENV_FILENAME, Env

PROBE_TIMEOUT_S = 30


class Status(Enum):
    OK = "ok"
    WARN = "warn"
    FAIL = "FAIL"


@dataclass(frozen=True)
class CheckResult:
    status: Status
    name: str
    detail: str = ""


@dataclass(frozen=True)
class ProbeResult:
    returncode: int
    output: str


class Probe(Protocol):
    """Side effects of the checks, injectable so tests never touch the real system."""

    def which(self, program: str) -> str | None: ...

    def run(self, argv: Sequence[str], cwd: Path) -> ProbeResult: ...


class SystemProbe:
    def which(self, program: str) -> str | None:
        return shutil.which(program)

    def run(self, argv: Sequence[str], cwd: Path) -> ProbeResult:
        try:
            proc = subprocess.run(
                list(argv),
                cwd=cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=PROBE_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return ProbeResult(returncode=-1, output=str(exc))
        return ProbeResult(returncode=proc.returncode, output=(proc.stdout + proc.stderr).strip())


def find_repo_root(start: Path) -> Path:
    """Nearest ancestor containing ``.git`` (dir or worktree file); falls back to ``start``."""
    start = start.resolve()
    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            return candidate
    return start


def run_checks(
    repo_root: Path, probe: Probe | None = None, env: Env | None = None
) -> list[CheckResult]:
    probe = probe or SystemProbe()
    env = env or Env.load(repo_root)
    results: list[CheckResult] = []

    try:
        config = load_config(repo_root)
    except ConfigError as exc:
        results.append(CheckResult(Status.FAIL, CONFIG_FILENAME, str(exc)))
        return results
    results.append(
        CheckResult(Status.OK, CONFIG_FILENAME, f"valid (project {config.project_name})")
    )

    results += _check_git(repo_root, config, probe)
    results += _check_instructions(repo_root, config)
    results += _check_clis(repo_root, probe)
    results += _check_api_keys(config, env)
    results += _check_dotenv_hygiene(repo_root, probe)
    results += _check_commands(repo_root, config, probe)
    results += _check_notifications(config, env)
    return results


def has_failures(results: Sequence[CheckResult]) -> bool:
    return any(r.status is Status.FAIL for r in results)


# --------------------------------------------------------------------------- individual checks


def _check_git(repo_root: Path, config: OrchestratorConfig, probe: Probe) -> list[CheckResult]:
    git = probe.which("git")
    if git is None:
        return [CheckResult(Status.FAIL, "git", "not found on PATH")]
    out: list[CheckResult] = []
    inside = probe.run([git, "rev-parse", "--is-inside-work-tree"], repo_root)
    if inside.returncode != 0 or inside.output != "true":
        return [CheckResult(Status.FAIL, "git repo", f"{repo_root} is not a git work tree")]
    out.append(CheckResult(Status.OK, "git repo", str(repo_root)))

    base = config.base_branch
    local = probe.run([git, "rev-parse", "--verify", "--quiet", f"refs/heads/{base}"], repo_root)
    if local.returncode == 0:
        out.append(CheckResult(Status.OK, "base branch", base))
    else:
        remote = probe.run(
            [git, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{base}"], repo_root
        )
        if remote.returncode == 0:
            out.append(
                CheckResult(Status.WARN, "base branch", f"{base} exists only as origin/{base}")
            )
        else:
            out.append(
                CheckResult(
                    Status.FAIL,
                    "base branch",
                    f"{base!r} not found (it needs at least one commit)",
                )
            )

    ignored = probe.run([git, "check-ignore", "-q", ".orch/runs"], repo_root)
    if ignored.returncode == 0:
        out.append(CheckResult(Status.OK, ".gitignore", ".orch/ is ignored"))
    else:
        out.append(
            CheckResult(Status.WARN, ".gitignore", "add `.orch/` so run logs are never committed")
        )
    return out


def _check_instructions(repo_root: Path, config: OrchestratorConfig) -> list[CheckResult]:
    path = repo_root / config.instructions_file
    if path.is_file():
        return [CheckResult(Status.OK, "instructions", config.instructions_file)]
    return [
        CheckResult(
            Status.FAIL,
            "instructions",
            f"{config.instructions_file} not found (run `orch init` for a template)",
        )
    ]


def _check_clis(repo_root: Path, probe: Probe) -> list[CheckResult]:
    out: list[CheckResult] = []

    claude = probe.which("claude")
    if claude is None:
        out.append(
            CheckResult(Status.FAIL, "claude CLI", "not found on PATH (needed by the coder)")
        )
    else:
        version = probe.run([claude, "--version"], repo_root)
        detail = version.output.splitlines()[0] if version.output else claude
        status = Status.OK if version.returncode == 0 else Status.FAIL
        out.append(CheckResult(status, "claude CLI", detail))

    gh = probe.which("gh")
    if gh is None:
        out.append(
            CheckResult(Status.FAIL, "gh CLI", "not found on PATH (needed to open pull requests)")
        )
    else:
        auth = probe.run([gh, "auth", "status"], repo_root)
        if auth.returncode == 0:
            out.append(CheckResult(Status.OK, "gh CLI", "authenticated"))
        else:
            out.append(CheckResult(Status.FAIL, "gh CLI", "not authenticated: run `gh auth login`"))
    return out


def _check_api_keys(config: OrchestratorConfig, env: Env) -> list[CheckResult]:
    out: list[CheckResult] = []
    for provider in sorted(config.api_providers()):
        var = API_KEY_ENV[provider]
        source = env.source(var)
        if source is None:
            out.append(CheckResult(Status.FAIL, var, f"not set (needed for {provider})"))
        else:
            # Never print the value, only where it came from.
            out.append(CheckResult(Status.OK, var, f"set (from {source})"))
    return out


def _check_dotenv_hygiene(repo_root: Path, probe: Probe) -> list[CheckResult]:
    if not (repo_root / DOTENV_FILENAME).is_file():
        return []
    git = probe.which("git")
    if git is None:
        return []
    tracked = probe.run([git, "ls-files", "--error-unmatch", DOTENV_FILENAME], repo_root)
    if tracked.returncode == 0:
        return [
            CheckResult(Status.FAIL, ".env", "is tracked by git: remove it and rotate the keys")
        ]
    ignored = probe.run([git, "check-ignore", "-q", DOTENV_FILENAME], repo_root)
    if ignored.returncode != 0:
        return [CheckResult(Status.WARN, ".env", "not in .gitignore: it could be committed")]
    return [CheckResult(Status.OK, ".env", "present and ignored by git")]


def _check_commands(repo_root: Path, config: OrchestratorConfig, probe: Probe) -> list[CheckResult]:
    out: list[CheckResult] = []
    for name in config.commands:
        program = config.command_argv(name)[0]
        is_path = "/" in program or "\\" in program
        found = (repo_root / program).is_file() if is_path else probe.which(program) is not None
        label = f"command {name}"
        if found:
            out.append(CheckResult(Status.OK, label, config.commands[name]))
        else:
            where = "in the repo" if is_path else "on PATH"
            out.append(CheckResult(Status.FAIL, label, f"{program!r} not found {where}"))
    return out


def _check_notifications(config: OrchestratorConfig, env: Env) -> list[CheckResult]:
    out: list[CheckResult] = []
    needed = config.notifications.required_env_vars()
    for method in config.notifications.method:
        missing = [v for v in needed.get(method, []) if env.get(v) is None]
        label = f"notify {method}"
        if missing:
            out.append(CheckResult(Status.FAIL, label, f"set {', '.join(missing)}"))
        else:
            out.append(CheckResult(Status.OK, label, "configured"))
    return out

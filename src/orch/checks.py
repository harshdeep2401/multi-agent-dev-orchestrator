"""``orch config check``: validate config and that the tools, logins and commands it needs exist."""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PureWindowsPath
from typing import Literal, Protocol

from orch.config import (
    API_KEY_ENV_VARS,
    BACKEND_CLI,
    CONFIG_FILENAME,
    ConfigError,
    OrchestratorConfig,
    load_config,
)
from orch.env import DOTENV_FILENAME, Env

PROBE_TIMEOUT_S = 30

OsKind = Literal["windows", "wsl", "linux", "other"]

# Claude Code reads this to find Git Bash on Windows (verified in its setup docs, 2026-12-12).
GIT_BASH_ENV = "CLAUDE_CODE_GIT_BASH_PATH"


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

    def os_kind(self) -> OsKind: ...

    def env(self, name: str) -> str | None: ...

    def is_file(self, path: str) -> bool: ...

    def long_paths_enabled(self) -> bool | None:
        """Windows ``LongPathsEnabled``; None if it can't be read."""
        ...

    def defender_exclusions(self) -> list[str] | None:
        """Windows Defender excluded paths; None if they can't be read (needs admin)."""
        ...


class SystemProbe:
    def which(self, program: str) -> str | None:
        return shutil.which(program)

    def os_kind(self) -> OsKind:
        if sys.platform == "win32":
            return "windows"
        if sys.platform.startswith("linux"):
            wsl = "microsoft" in platform.release().lower() or "WSL_DISTRO_NAME" in os.environ
            return "wsl" if wsl else "linux"
        return "other"

    def env(self, name: str) -> str | None:
        return os.environ.get(name) or None

    def is_file(self, path: str) -> bool:
        return Path(path).is_file()

    def long_paths_enabled(self) -> bool | None:
        if sys.platform != "win32":
            return None
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem"
            ) as key:
                value, _ = winreg.QueryValueEx(key, "LongPathsEnabled")
        except OSError:
            return None
        return bool(value)

    def defender_exclusions(self) -> list[str] | None:
        powershell = shutil.which("powershell")
        if powershell is None:
            return None
        result = self.run(
            [
                powershell,
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "(Get-MpPreference).ExclusionPath",
            ],
            Path.cwd(),
        )
        # Without admin rights Defender answers "N/A: Must be an administrator to view ...".
        if result.returncode != 0 or result.output.startswith("N/A"):
            return None
        return [line.strip() for line in result.output.splitlines() if line.strip()]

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
                stdin=subprocess.DEVNULL,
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
    results += _check_backends(repo_root, config, probe)
    results += _check_gh(repo_root, probe)
    results += _check_api_keys_absent(env)
    results += _check_dotenv_hygiene(repo_root, probe)
    results += _check_commands(repo_root, config, probe)
    results += _check_notifications(config, env)
    worktree_root = config.resolve_worktree_root(repo_root)
    results.append(CheckResult(Status.OK, "worktrees", str(worktree_root)))
    if probe.os_kind() == "windows":
        results += _check_windows(config, probe, worktree_root)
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
                    Status.FAIL, "base branch", f"{base!r} not found (it needs at least one commit)"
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


def _check_backends(repo_root: Path, config: OrchestratorConfig, probe: Probe) -> list[CheckResult]:
    out: list[CheckResult] = []
    for backend in config.backends_in_use():
        cli = BACKEND_CLI[backend]
        label = f"{cli} CLI"
        path = probe.which(cli)
        if path is None:
            out.append(CheckResult(Status.FAIL, label, f"not found on PATH (backend {backend})"))
            continue
        if probe.os_kind() == "wsl" and _is_windows_binary_in_wsl(path):
            out.append(
                CheckResult(
                    Status.FAIL,
                    label,
                    f"{path} is the Windows copy; install the Linux one inside WSL "
                    "(and make sure nvm/~/.local/bin are on PATH in non-interactive shells)",
                )
            )
            continue
        version = probe.run([path, "--version"], repo_root)
        if version.returncode != 0:
            out.append(CheckResult(Status.FAIL, label, f"`{path} --version` failed"))
            continue
        ver = version.output.splitlines()[0] if version.output else "?"
        if backend == "claude_code":
            out.append(_claude_login(probe.run([path, "auth", "status"], repo_root), label, ver))
        else:
            out.append(_codex_login(probe.run([path, "login", "status"], repo_root), label, ver))
    return out


def _is_windows_binary_in_wsl(path: str) -> bool:
    """WSL appends the Windows PATH, so `codex` can resolve to /mnt/c/... which can't run."""
    return path.startswith("/mnt/") and len(path) > 6 and path[6] == "/"


def _check_windows(
    config: OrchestratorConfig, probe: Probe, worktree_root: Path
) -> list[CheckResult]:
    out: list[CheckResult] = []
    if "claude_code" in config.backends_in_use():
        out.append(_check_git_bash(probe))
    out.append(_check_long_paths(probe))
    out.append(_check_defender(probe, worktree_root))
    return out


def find_git_bash(git_path: str) -> str:
    """Git Bash that belongs to ``git_path``: ``<Git>/bin/bash.exe`` for ``<Git>/cmd/git.exe``.

    Not ``bash`` on PATH: on Windows that is often ``System32\\bash.exe``, which starts WSL.
    """
    exe = PureWindowsPath(git_path)
    root = exe.parent.parent
    if exe.parent.name.lower() == "bin" and exe.parent.parent.name.lower() == "mingw64":
        root = exe.parent.parent.parent
    return str(root / "bin" / "bash.exe")


def _check_git_bash(probe: Probe) -> CheckResult:
    """Claude Code's Bash tool needs Git Bash; without it Claude Code falls back to PowerShell."""
    label = "Git Bash"
    configured = probe.env(GIT_BASH_ENV)
    if configured:
        if probe.is_file(configured):
            return CheckResult(Status.OK, label, f"{configured} (from {GIT_BASH_ENV})")
        return CheckResult(Status.FAIL, label, f"{GIT_BASH_ENV}={configured} does not exist")
    git = probe.which("git")
    candidate = find_git_bash(git) if git else None
    if candidate and probe.is_file(candidate):
        return CheckResult(Status.OK, label, candidate)
    return CheckResult(
        Status.WARN,
        label,
        "not found: install Git for Windows (Claude Code uses PowerShell without it), "
        f"or set {GIT_BASH_ENV} to its bash.exe",
    )


def _check_long_paths(probe: Probe) -> CheckResult:
    label = "long paths"
    enabled = probe.long_paths_enabled()
    if enabled:
        return CheckResult(Status.OK, label, "enabled")
    fix = (
        "as admin, run in PowerShell: New-ItemProperty -Path "
        "'HKLM:\\SYSTEM\\CurrentControlSet\\Control\\FileSystem' -Name LongPathsEnabled "
        "-Value 1 -PropertyType DWORD -Force"
    )
    state = "could not be read" if enabled is None else "off"
    return CheckResult(Status.WARN, label, f"Windows long paths {state}; {fix}")


def _check_defender(probe: Probe, worktree_root: Path) -> CheckResult:
    """Best effort: real-time scanning slows npm/git in worktrees and can lock files."""
    label = "Defender"
    root = str(worktree_root.resolve())
    fix = f"as admin, run in PowerShell: Add-MpPreference -ExclusionPath '{root}'"
    exclusions = probe.defender_exclusions()
    if exclusions is None:
        return CheckResult(
            Status.WARN, label, f"could not read exclusions (needs admin); if not done yet, {fix}"
        )
    if any(_is_within(root, excluded) for excluded in exclusions):
        return CheckResult(Status.OK, label, f"{root} is excluded from scanning")
    return CheckResult(Status.WARN, label, f"{root} is scanned; {fix}")


def _is_within(path: str, folder: str) -> bool:
    p = PureWindowsPath(path)
    f = PureWindowsPath(folder)
    return p == f or f in p.parents


def _claude_login(result: ProbeResult, label: str, version: str) -> CheckResult:
    try:
        info = json.loads(result.output)
    except json.JSONDecodeError:
        info = {}
    if not isinstance(info, dict) or not info.get("loggedIn"):
        return CheckResult(
            Status.FAIL, label, f"{version}: not logged in (run `claude`, then /login)"
        )
    method = str(info.get("authMethod", "unknown"))
    if method != "claude.ai":
        return CheckResult(
            Status.WARN, label, f"{version}: logged in via {method}, not a claude.ai subscription"
        )
    return CheckResult(Status.OK, label, f"{version}: logged in with subscription")


def _codex_login(result: ProbeResult, label: str, version: str) -> CheckResult:
    text = result.output.lower()
    if result.returncode != 0 or "not logged in" in text or "logged in" not in text:
        return CheckResult(Status.FAIL, label, f"{version}: not logged in (run `codex login`)")
    if "chatgpt" not in text:
        return CheckResult(Status.WARN, label, f"{version}: logged in, but not with ChatGPT")
    return CheckResult(Status.OK, label, f"{version}: logged in with ChatGPT")


def _check_gh(repo_root: Path, probe: Probe) -> list[CheckResult]:
    gh = probe.which("gh")
    if gh is None:
        return [CheckResult(Status.FAIL, "gh CLI", "not found on PATH (needed to open PRs)")]
    auth = probe.run([gh, "auth", "status"], repo_root)
    if auth.returncode == 0:
        return [CheckResult(Status.OK, "gh CLI", "authenticated")]
    return [CheckResult(Status.FAIL, "gh CLI", "not authenticated: run `gh auth login`")]


def _check_api_keys_absent(env: Env) -> list[CheckResult]:
    """API keys make the CLIs bill the API. orch strips them from agents; say so."""
    found = [f"{var} (in {env.source(var)})" for var in API_KEY_ENV_VARS if env.source(var)]
    if not found:
        return [CheckResult(Status.OK, "API keys", "none set: agents use your subscriptions")]
    return [
        CheckResult(
            Status.WARN,
            "API keys",
            f"{', '.join(found)} set; orch removes them from agent environments",
        )
    ]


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

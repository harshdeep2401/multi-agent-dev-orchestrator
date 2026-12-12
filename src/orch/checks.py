"""``orch config check``: validate config and that the tools, logins and commands it needs exist."""

from __future__ import annotations

import json
import os
import platform
import shlex
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PureWindowsPath
from typing import Literal, Protocol

from orch.accounts import Account, agent_environ, default_account, resolve_accounts
from orch.config import (
    API_KEY_ENV_VARS,
    AUTH_OVERRIDE_ENV_VARS,
    BACKEND_CLI,
    CONFIG_FILENAME,
    ConfigError,
    OrchestratorConfig,
    load_config,
    named_commands,
)
from orch.env import DOTENV_FILENAME, Env
from orch.user_config import UserConfig, load_user_config, user_config_path
from orch.workspace import read_test_secrets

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

    def run(
        self, argv: Sequence[str], cwd: Path, env: Mapping[str, str] | None = None
    ) -> ProbeResult: ...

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

    def run(
        self, argv: Sequence[str], cwd: Path, env: Mapping[str, str] | None = None
    ) -> ProbeResult:
        try:
            proc = subprocess.run(
                list(argv),
                cwd=cwd,
                env=None if env is None else dict(env),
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
    repo_root: Path,
    probe: Probe | None = None,
    env: Env | None = None,
    user: UserConfig | None = None,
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
    if user is None:
        path = user_config_path()
        try:
            user = load_user_config(path)
        except ConfigError as exc:
            results.append(CheckResult(Status.FAIL, "user config", str(exc)))
            return results
        found = str(path) if path.is_file() else f"none at {path}: using defaults"
        results.append(CheckResult(Status.OK, "user config", found))

    results += _check_git(repo_root, config, probe)
    results += _check_instructions(repo_root, config)
    results += _check_backends(repo_root, config, user, probe, env)
    results += _check_accounts(repo_root, config, user, probe, env)
    results += _check_gh(repo_root, probe)
    results += _check_api_keys_absent(env)
    results += _check_dotenv_hygiene(repo_root, probe)
    results += _check_commands(repo_root, config, probe)
    results += _check_test_secrets(repo_root, config)
    results += _check_notifications(user, env)
    results += _check_repos(user)
    results.append(CheckResult(Status.OK, "worktrees", str(user.worktrees_dir(repo_root))))
    if probe.os_kind() == "windows":
        results += _check_windows(config, probe, user.worktrees_base())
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


def _check_backends(
    repo_root: Path, config: OrchestratorConfig, user: UserConfig, probe: Probe, env: Env
) -> list[CheckResult]:
    """Each CLI in use exists and runs; its default login is checked if a role relies on it."""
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
        if all(role.account for _, role in config.roles.items() if role.backend == backend):
            out.append(CheckResult(Status.OK, label, f"{ver} (logins: see accounts)"))
            continue
        # Probe with the environment an agent would get, so we report the login it will use.
        child = agent_environ(user, default_account(backend), base=env.environ)
        if backend == "claude_code":
            status = probe.run([path, "auth", "status"], repo_root, child)
            out.append(_claude_login(status, label, ver))
        else:
            status = probe.run([path, "login", "status"], repo_root, child)
            out.append(_codex_login(status, label, ver))
    return out


def _check_accounts(
    repo_root: Path, config: OrchestratorConfig, user: UserConfig, probe: Probe, env: Env
) -> list[CheckResult]:
    """Every account in the user config is logged in. Unused broken ones only warn."""
    out: list[CheckResult] = []
    try:
        resolve_accounts(config, user)
    except ConfigError as exc:
        out.append(CheckResult(Status.FAIL, "roles", str(exc)))
    used = {role.account for _, role in config.roles.items()}
    claude = probe.which(BACKEND_CLI["claude_code"])
    logins: dict[tuple[str, str], str] = {}
    for name, account in user.accounts.items():
        label = f"account {name}"
        if account.backend != "claude_code":
            detail = f"{account.backend} accounts aren't supported yet; not checked"
            out.append(CheckResult(Status.WARN, label, detail))
            continue
        if claude is None:
            result = CheckResult(Status.FAIL, label, "claude not found on PATH")
        elif not Path(account.config_dir).is_dir():
            result = CheckResult(
                Status.FAIL,
                label,
                f"{account.config_dir} does not exist: {_login_hint(account.config_dir)}",
            )
        else:
            child = agent_environ(
                user, Account(name, account.backend, account.config_dir), base=env.environ
            )
            status = probe.run([claude, "auth", "status"], repo_root, child)
            result = _account_login(status, label, account.config_dir, logins, name)
        if result.status is Status.FAIL and name not in used:
            result = CheckResult(Status.WARN, label, f"{result.detail} (not used by this repo)")
        out.append(result)
    return out


def _login_hint(config_dir: str) -> str:
    return f"set CLAUDE_CONFIG_DIR={config_dir}, run `claude`, then /login (see the README)"


def _same_folder(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def _account_login(
    status: ProbeResult,
    label: str,
    config_dir: str,
    logins: dict[tuple[str, str], str],
    name: str,
) -> CheckResult:
    info = _auth_info(status)
    if not info.get("loggedIn"):
        return CheckResult(Status.FAIL, label, f"not logged in: {_login_hint(config_dir)}")
    reported = info.get("configDirectory")
    if reported and not _same_folder(str(reported), config_dir):
        return CheckResult(
            Status.FAIL, label, f"claude used {reported} instead of {config_dir}: check the path"
        )
    result = _claude_login(status, label, config_dir)
    # Two folders holding one login would be counted as two accounts. Never print the identity.
    identity = (str(info.get("orgId", "")), str(info.get("email", "")))
    if any(identity):
        other = logins.setdefault(identity, name)
        if other != name:
            return CheckResult(
                Status.WARN, label, f"same login as account {other}: usage limits are shared"
            )
    return result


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


# Folders inside a Git for Windows install that have their own bin/git.exe.
_GIT_ARCH_DIRS = ("mingw64", "ucrt64", "clangarm64")


def find_git_bash(git_path: str) -> str:
    """Git Bash that belongs to ``git_path``: ``<Git>/bin/bash.exe`` for ``<Git>/cmd/git.exe``.

    Not ``bash`` on PATH: on Windows that is often ``System32\\bash.exe``, which starts WSL.
    """
    exe = PureWindowsPath(git_path)
    root = exe.parent.parent
    if exe.parent.name.lower() == "bin" and root.name.lower() in _GIT_ARCH_DIRS:
        root = root.parent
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


def _auth_info(result: ProbeResult) -> dict[str, object]:
    """The JSON of ``claude auth status``; empty if it isn't JSON."""
    try:
        info = json.loads(result.output)
    except json.JSONDecodeError:
        return {}
    return info if isinstance(info, dict) else {}


def _claude_login(result: ProbeResult, label: str, version: str) -> CheckResult:
    info = _auth_info(result)
    if not info.get("loggedIn"):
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
    """API keys and other overrides replace the subscription. orch strips them; say so."""
    names = (*API_KEY_ENV_VARS, *AUTH_OVERRIDE_ENV_VARS)
    found = [f"{var} (in {env.source(var)})" for var in names if env.source(var)]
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
    for tier, settings in config.tests.tiers():
        for name, command in named_commands(tier, settings).items():
            program = shlex.split(command)[0]
            is_path = "/" in program or "\\" in program
            found = (repo_root / program).is_file() if is_path else probe.which(program) is not None
            label = f"command {name}"
            if found:
                out.append(CheckResult(Status.OK, label, command))
            else:
                where = "in the repo" if is_path else "on PATH"
                out.append(CheckResult(Status.FAIL, label, f"{program!r} not found {where}"))
    return out


def _check_test_secrets(repo_root: Path, config: OrchestratorConfig) -> list[CheckResult]:
    """Every ``secrets_for_tests`` name has a value in the repo's ``.env``. Names only."""
    if not config.secrets_for_tests:
        return []
    label = "test secrets"
    try:
        values = read_test_secrets(repo_root, config.secrets_for_tests)
    except ConfigError as exc:
        return [CheckResult(Status.FAIL, label, str(exc))]
    short = [name for name, value in values.items() if len(value) < 6]
    if short:
        detail = f"{', '.join(short)}: too short (under 6 characters) to be masked in logs"
        return [CheckResult(Status.WARN, label, detail)]
    return [CheckResult(Status.OK, label, f"set in .env: {', '.join(values)}")]


def _check_notifications(user: UserConfig, env: Env) -> list[CheckResult]:
    """Configured channels have their secret in the environment (never a repo's .env)."""
    wanted: dict[str, str] = {}
    if user.telegram:
        wanted["telegram"] = user.telegram.token_env
    if user.ntfy:
        wanted["ntfy"] = user.ntfy.topic_env
    out = [CheckResult(Status.OK, "notify console", "always on")]
    for channel, variable in wanted.items():
        label = f"notify {channel}"
        if env.environ.get(variable):
            out.append(CheckResult(Status.OK, label, "configured"))
        else:
            out.append(CheckResult(Status.FAIL, label, f"set {variable}"))
    return out


def _check_repos(user: UserConfig) -> list[CheckResult]:
    return [
        CheckResult(Status.WARN, f"repo {name}", f"{entry.path} is not a git repository")
        for name, entry in user.repos.items()
        if not (Path(entry.path) / ".git").exists()
    ]

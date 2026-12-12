"""Pydantic models and loader for a target repo's ``orchestrator.yaml``."""

from __future__ import annotations

import shlex
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

CONFIG_FILENAME = "orchestrator.yaml"

# Every role runs as a headless CLI session logged in with the user's subscription.
Backend = Literal["claude_code", "codex"]
NonEmptyStr = Annotated[str, Field(min_length=1)]

# The CLI each backend drives.
BACKEND_CLI: dict[str, str] = {"claude_code": "claude", "codex": "codex"}

# Effort used when a role doesn't set one. Claude Code keeps its own default.
DEFAULT_EFFORT: dict[str, str] = {"codex": "medium"}

# If these are set, the CLIs bill the API instead of the subscription, so they are
# stripped from every agent's environment (and from the target repo's commands).
API_KEY_ENV_VARS: tuple[str, ...] = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY")

# Claude Code ranks all of these above the subscription login (its authentication docs), or
# they send requests elsewhere. Stripped from agents, so an account really is that account.
AUTH_OVERRIDE_ENV_VARS: tuple[str, ...] = (
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "ANTHROPIC_PROFILE",
    "ANTHROPIC_FEDERATION_RULE_ID",
    "ANTHROPIC_ORGANIZATION_ID",
    "ANTHROPIC_BASE_URL",
)

# Set when orch is started from inside a Claude Code session: a channel back to that session.
SESSION_ENV_VARS: tuple[str, ...] = (
    "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_MESSAGING_TOKEN",
)

# Keys that used to be valid, with where they went (shown next to "unknown key").
_MOVED_KEYS: dict[str, str] = {
    "models": "renamed to `roles`",
    "reasoning_effort": "renamed to `effort`",
    "worktree_root": "now `worktrees_root` in your user config.yaml",
    "notifications": "channels are now configured in your user config.yaml",
}


class ConfigError(Exception):
    """Raised when orchestrator.yaml is missing, malformed or invalid."""


class StrictModel(BaseModel):
    """Base model: unknown keys are errors (catches typos), instances are immutable."""

    model_config = ConfigDict(extra="forbid", frozen=True)


# --------------------------------------------------------------------------- roles


class RoleConfig(StrictModel):
    """Which CLI backend, model and login a role uses. Every field is configurable."""

    backend: Backend
    # Passed to the CLI unchanged (`claude --model`, `codex -m`), so new models need no code.
    model: NonEmptyStr
    # Passed unchanged (`claude --effort`, codex `model_reasoning_effort`).
    effort: NonEmptyStr | None = None
    # An account from the user config; None uses the CLI's default login.
    account: NonEmptyStr | None = None

    @model_validator(mode="before")
    @classmethod
    def _default_effort(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("effort") is None:
            default = DEFAULT_EFFORT.get(str(data.get("backend")))
            if default is not None:
                return {**data, "effort": default}
        return data


def _default_planner() -> RoleConfig:
    return RoleConfig(backend="claude_code", model="claude-opus-5-5")


def _default_coder() -> RoleConfig:
    return RoleConfig(backend="claude_code", model="claude-sonnet-5-5")


def _default_reviewer() -> RoleConfig:
    return RoleConfig(backend="codex", model="gpt-6-luna", effort="medium")


class RolesConfig(StrictModel):
    planner: RoleConfig = Field(default_factory=_default_planner)
    coder: RoleConfig = Field(default_factory=_default_coder)
    reviewer: RoleConfig = Field(default_factory=_default_reviewer)

    def items(self) -> list[tuple[str, RoleConfig]]:
        return [("planner", self.planner), ("coder", self.coder), ("reviewer", self.reviewer)]


class LimitsConfig(StrictModel):
    max_fix_attempts_per_step: int = Field(default=3, ge=0)
    max_review_rounds: int = Field(default=2, ge=0)
    max_runtime_minutes: int = Field(default=120, gt=0)
    # Total agent sessions (planner + coder + reviewer) per run: the usage cap on a subscription.
    max_agent_calls: int = Field(default=40, gt=0)
    # Notional cost as reported by the CLIs. Off by default: a subscription isn't billed per call.
    max_total_cost_usd: float | None = Field(default=None, gt=0)
    agent_timeout_minutes: int = Field(default=30, gt=0)
    command_timeout_minutes: int = Field(default=20, gt=0)


def _ensure_repo_relative(value: str, what: str) -> str:
    for flavour in (PurePosixPath(value), PureWindowsPath(value)):
        if flavour.is_absolute() or flavour.drive:
            raise ValueError(f"{what} must be a path relative to the repo root, got {value!r}")
    if ".." in PurePosixPath(value.replace("\\", "/")).parts:
        raise ValueError(f"{what} must not leave the repo root, got {value!r}")
    return value


class OrchestratorConfig(StrictModel):
    project_name: NonEmptyStr
    base_branch: NonEmptyStr = "main"
    instructions_file: NonEmptyStr = "AGENTS.md"
    roles: RolesConfig = Field(default_factory=RolesConfig)
    # Ordered: commands run top to bottom and all must pass.
    commands: dict[NonEmptyStr, NonEmptyStr] = Field(min_length=1)
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    protected_paths: list[NonEmptyStr] = Field(default_factory=list)

    @field_validator("instructions_file")
    @classmethod
    def _instructions_in_repo(cls, value: str) -> str:
        return _ensure_repo_relative(value, "instructions_file")

    @field_validator("protected_paths")
    @classmethod
    def _protected_in_repo(cls, value: list[str]) -> list[str]:
        for pattern in value:
            _ensure_repo_relative(pattern, "protected_paths entry")
        return value

    @field_validator("commands")
    @classmethod
    def _commands_parse(cls, value: dict[str, str]) -> dict[str, str]:
        for name, command in value.items():
            try:
                argv = shlex.split(command)
            except ValueError as exc:
                raise ValueError(f"command {name!r} cannot be parsed ({exc}): {command!r}") from exc
            if not argv:
                raise ValueError(f"command {name!r} is empty")
        return value

    def command_argv(self, name: str) -> list[str]:
        """The argument list for a configured command (run without a shell)."""
        return shlex.split(self.commands[name])

    @property
    def effective_protected_paths(self) -> list[str]:
        """Configured protected paths plus the ones that are always protected."""
        always = [CONFIG_FILENAME, self.instructions_file.replace("\\", "/")]
        return list(dict.fromkeys([*always, *self.protected_paths]))

    def backends_in_use(self) -> list[str]:
        return list(dict.fromkeys(role.backend for _, role in self.roles.items()))


# --------------------------------------------------------------------------- loading


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate mapping keys instead of silently keeping the last."""


def _construct_unique_mapping(loader: yaml.SafeLoader, node: yaml.MappingNode) -> dict[Any, Any]:
    seen: set[Any] = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node)
        if key in seen:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"found duplicate key {key!r}",
                key_node.start_mark,
            )
        seen.add(key)
    return loader.construct_mapping(node)


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping
)


def format_validation_error(source: str, exc: ValidationError) -> str:
    lines = [f"{source}: {exc.error_count()} problem(s)"]
    for err in exc.errors():
        loc = ".".join(str(part) for part in err["loc"]) or "<root>"
        msg = err["msg"].removeprefix("Value error, ")
        if err["type"] == "extra_forbidden":
            key = str(err["loc"][-1])
            if key in _MOVED_KEYS:
                msg = f"{msg} ({_MOVED_KEYS[key]})"
        lines.append(f"  - {loc}: {msg}")
    return "\n".join(lines)


def load_yaml_mapping(text: str, source: str, *, allow_empty: bool = False) -> dict[Any, Any]:
    """YAML text -> mapping, rejecting duplicate keys. Raises ConfigError."""
    try:
        raw = yaml.load(text, Loader=_UniqueKeyLoader)  # noqa: S506 - SafeLoader subclass
    except yaml.YAMLError as exc:
        raise ConfigError(f"{source}: invalid YAML: {exc}") from exc
    if raw is None:
        if allow_empty:
            return {}
        raise ConfigError(f"{source}: file is empty")
    if not isinstance(raw, dict):
        raise ConfigError(f"{source}: top level must be a mapping, got {type(raw).__name__}")
    return raw


def parse_config(text: str, source: str = CONFIG_FILENAME) -> OrchestratorConfig:
    """Parse and validate config text. Raises ConfigError with a readable message."""
    raw = load_yaml_mapping(text, source)
    try:
        return OrchestratorConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(format_validation_error(source, exc)) from exc


def load_config(repo_root: Path) -> OrchestratorConfig:
    """Load ``orchestrator.yaml`` from the root of a target repo."""
    path = repo_root / CONFIG_FILENAME
    if not path.is_file():
        raise ConfigError(f"{path} not found. Run `orch init` to create one.")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path}: cannot read file: {exc}") from exc
    return parse_config(text, source=str(path))

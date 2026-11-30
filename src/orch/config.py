"""Pydantic models and loader for a target repo's ``orchestrator.yaml``."""

from __future__ import annotations

import shlex
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

CONFIG_FILENAME = "orchestrator.yaml"

Provider = Literal["anthropic", "openai"]
NotifyMethod = Literal["console", "desktop", "ntfy", "discord", "telegram", "webhook"]
NonEmptyStr = Annotated[str, Field(min_length=1)]

# Environment variable that holds the API key for each provider.
API_KEY_ENV: dict[str, str] = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
}

DEFAULT_REASONING_EFFORT: dict[str, str] = {"openai": "medium"}


class ConfigError(Exception):
    """Raised when orchestrator.yaml is missing, malformed or invalid."""


class _Strict(BaseModel):
    """Base model: unknown keys are errors (catches typos), instances are immutable."""

    model_config = ConfigDict(extra="forbid", frozen=True)


# --------------------------------------------------------------------------- models


class Pricing(_Strict):
    """Optional per-model price override, in USD per million tokens."""

    input_usd_per_mtok: float = Field(ge=0)
    output_usd_per_mtok: float = Field(ge=0)


class ModelConfig(_Strict):
    """Which provider and model a role uses. Every field is configurable."""

    provider: Provider
    model: NonEmptyStr
    # Passed through to the provider as-is (e.g. OpenAI ``reasoning.effort``).
    reasoning_effort: NonEmptyStr | None = None
    max_output_tokens: int | None = Field(default=None, gt=0)
    pricing: Pricing | None = None

    @model_validator(mode="before")
    @classmethod
    def _default_effort(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("reasoning_effort") is None:
            default = DEFAULT_REASONING_EFFORT.get(str(data.get("provider")))
            if default is not None:
                return {**data, "reasoning_effort": default}
        return data


def _default_planner() -> ModelConfig:
    return ModelConfig(provider="anthropic", model="claude-opus-5-5")


def _default_coder() -> ModelConfig:
    return ModelConfig(provider="anthropic", model="claude-sonnet-5-5")


def _default_reviewer() -> ModelConfig:
    return ModelConfig(provider="openai", model="gpt-6-luna", reasoning_effort="medium")


class ModelsConfig(_Strict):
    planner: ModelConfig = Field(default_factory=_default_planner)
    coder: ModelConfig = Field(default_factory=_default_coder)
    reviewer: ModelConfig = Field(default_factory=_default_reviewer)

    @model_validator(mode="after")
    def _coder_runs_on_claude_code(self) -> ModelsConfig:
        if self.coder.provider != "anthropic":
            raise ValueError(
                "models.coder.provider must be 'anthropic': the coder runs through "
                "Claude Code (`claude -p`)"
            )
        return self


class LimitsConfig(_Strict):
    max_fix_attempts_per_step: int = Field(default=3, ge=0)
    max_review_rounds: int = Field(default=2, ge=0)
    max_total_cost_usd: float = Field(default=10.0, gt=0)
    max_runtime_minutes: int = Field(default=120, gt=0)
    # Count the cost Claude Code reports for the coder against max_total_cost_usd.
    count_coder_cost: bool = True


class NtfyConfig(_Strict):
    # Env var holding the full topic URL, e.g. https://ntfy.sh/<long-random-topic>
    url_env: NonEmptyStr = "ORCH_NTFY_URL"


class DiscordConfig(_Strict):
    webhook_url_env: NonEmptyStr = "ORCH_DISCORD_WEBHOOK_URL"


class TelegramConfig(_Strict):
    bot_token_env: NonEmptyStr = "ORCH_TELEGRAM_BOT_TOKEN"  # noqa: S105 - env var name
    chat_id_env: NonEmptyStr = "ORCH_TELEGRAM_CHAT_ID"


class WebhookConfig(_Strict):
    # Generic JSON POST endpoint.
    url_env: NonEmptyStr = "ORCH_WEBHOOK_URL"


def _default_methods() -> list[NotifyMethod]:
    return ["console"]


class NotificationsConfig(_Strict):
    """Where gate questions and run results are sent.

    Secrets (URLs, tokens) never live in this file: only the *names* of the
    environment variables that hold them.
    """

    method: list[NotifyMethod] = Field(default_factory=_default_methods, min_length=1)
    ntfy: NtfyConfig = Field(default_factory=NtfyConfig)
    discord: DiscordConfig = Field(default_factory=DiscordConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    webhook: WebhookConfig = Field(default_factory=WebhookConfig)

    @field_validator("method", mode="before")
    @classmethod
    def _single_method_to_list(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [value]
        return value

    @field_validator("method")
    @classmethod
    def _dedupe(cls, value: list[NotifyMethod]) -> list[NotifyMethod]:
        return list(dict.fromkeys(value))

    def required_env_vars(self) -> dict[str, list[str]]:
        """Env vars each enabled channel needs, keyed by channel name."""
        needed: dict[str, list[str]] = {}
        for method in self.method:
            if method == "ntfy":
                needed[method] = [self.ntfy.url_env]
            elif method == "discord":
                needed[method] = [self.discord.webhook_url_env]
            elif method == "telegram":
                needed[method] = [self.telegram.bot_token_env, self.telegram.chat_id_env]
            elif method == "webhook":
                needed[method] = [self.webhook.url_env]
        return needed


def _ensure_repo_relative(value: str, what: str) -> str:
    for flavour in (PurePosixPath(value), PureWindowsPath(value)):
        if flavour.is_absolute() or flavour.drive:
            raise ValueError(f"{what} must be a path relative to the repo root, got {value!r}")
    if ".." in PurePosixPath(value.replace("\\", "/")).parts:
        raise ValueError(f"{what} must not leave the repo root, got {value!r}")
    return value


class OrchestratorConfig(_Strict):
    project_name: NonEmptyStr
    base_branch: NonEmptyStr = "main"
    instructions_file: NonEmptyStr = "AGENTS.md"
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    # Ordered: commands run top to bottom and all must pass.
    commands: dict[NonEmptyStr, NonEmptyStr] = Field(min_length=1)
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    protected_paths: list[NonEmptyStr] = Field(default_factory=list)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)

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

    def api_providers(self) -> set[str]:
        """Providers called directly through their API (the coder uses Claude Code's own auth)."""
        return {self.models.planner.provider, self.models.reviewer.provider}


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


def _format_validation_error(source: str, exc: ValidationError) -> str:
    lines = [f"{source}: {exc.error_count()} problem(s)"]
    for err in exc.errors():
        loc = ".".join(str(part) for part in err["loc"]) or "<root>"
        msg = err["msg"].removeprefix("Value error, ")
        lines.append(f"  - {loc}: {msg}")
    return "\n".join(lines)


def parse_config(text: str, source: str = CONFIG_FILENAME) -> OrchestratorConfig:
    """Parse and validate config text. Raises ConfigError with a readable message."""
    try:
        raw = yaml.load(text, Loader=_UniqueKeyLoader)  # noqa: S506 - SafeLoader subclass
    except yaml.YAMLError as exc:
        raise ConfigError(f"{source}: invalid YAML: {exc}") from exc
    if raw is None:
        raise ConfigError(f"{source}: file is empty")
    if not isinstance(raw, dict):
        raise ConfigError(f"{source}: top level must be a mapping, got {type(raw).__name__}")
    try:
        return OrchestratorConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(_format_validation_error(source, exc)) from exc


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

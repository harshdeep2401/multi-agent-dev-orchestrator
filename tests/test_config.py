from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from orch.config import CONFIG_FILENAME, ConfigError, load_config, parse_config


def _with(base: str, extra: str) -> str:
    return base + textwrap.dedent(extra)


# --------------------------------------------------------------------------- happy paths


def test_full_spec_example_parses(full_config_text: str) -> None:
    cfg = parse_config(full_config_text)
    assert cfg.project_name == "example"
    assert cfg.models.planner.model == "claude-opus-5-5"
    assert cfg.models.coder.model == "claude-sonnet-5-5"
    assert cfg.models.reviewer.backend == "codex"
    assert cfg.models.reviewer.reasoning_effort == "medium"
    assert cfg.notifications.method == ["console"]
    assert cfg.backends_in_use() == ["claude_code", "codex"]


def test_minimal_config_gets_defaults(minimal_config_text: str) -> None:
    cfg = parse_config(minimal_config_text)
    assert cfg.base_branch == "main"
    assert cfg.instructions_file == "AGENTS.md"
    assert cfg.models.planner.backend == "claude_code"
    assert cfg.models.planner.model == "claude-opus-5-5"
    assert cfg.models.planner.reasoning_effort is None  # Claude Code keeps its own default
    assert cfg.models.coder.backend == "claude_code"
    assert cfg.models.coder.model == "claude-sonnet-5-5"
    assert cfg.models.reviewer.backend == "codex"
    assert cfg.models.reviewer.model == "gpt-6-luna"
    assert cfg.models.reviewer.reasoning_effort == "medium"
    assert cfg.limits.max_fix_attempts_per_step == 3
    assert cfg.limits.max_review_rounds == 2
    assert cfg.limits.max_runtime_minutes == 120
    assert cfg.limits.max_agent_calls == 40
    assert cfg.limits.max_total_cost_usd is None
    assert cfg.limits.command_timeout_minutes == 20
    assert cfg.limits.agent_timeout_minutes == 30
    assert cfg.notifications.method == ["console"]
    assert cfg.worktree_root is None


def test_default_worktree_root_is_a_sibling(minimal_config_text: str, tmp_path: Path) -> None:
    repo = tmp_path / "myrepo"
    cfg = parse_config(minimal_config_text)
    assert cfg.resolve_worktree_root(repo) == tmp_path / "myrepo-orch-worktrees"


def test_worktree_root_override(minimal_config_text: str, tmp_path: Path) -> None:
    repo = tmp_path / "myrepo"
    relative = parse_config(minimal_config_text + "worktree_root: ../wt\n")
    assert relative.resolve_worktree_root(repo) == repo / "../wt"
    absolute = parse_config(minimal_config_text + f"worktree_root: '{tmp_path / 'abs'}'\n")
    assert absolute.resolve_worktree_root(repo) == tmp_path / "abs"


def test_cost_cap_is_optional(minimal_config_text: str) -> None:
    cfg = parse_config(minimal_config_text + "limits: {max_total_cost_usd: 5}\n")
    assert cfg.limits.max_total_cost_usd == 5.0


def test_commands_keep_file_order(full_config_text: str) -> None:
    cfg = parse_config(full_config_text)
    assert list(cfg.commands) == ["install", "lint", "test", "build"]


def test_command_argv_is_shell_free_split() -> None:
    cfg = parse_config("project_name: x\ncommands:\n  test: \"pytest -k 'not slow' tests/\"\n")
    assert cfg.command_argv("test") == ["pytest", "-k", "not slow", "tests/"]


def test_models_are_plug_and_play() -> None:
    cfg = parse_config(
        textwrap.dedent(
            """\
            project_name: x
            commands: { test: "make test" }
            models:
              planner:  { backend: codex, model: gpt-5.6-terra, reasoning_effort: high }
              coder:    { backend: codex, model: some-future-model }
              reviewer: { backend: claude_code, model: claude-opus-5-5, reasoning_effort: max }
            """
        )
    )
    assert cfg.models.planner.backend == "codex"
    assert cfg.models.planner.model == "gpt-5.6-terra"
    assert cfg.models.planner.reasoning_effort == "high"
    assert cfg.models.coder.reasoning_effort == "medium"  # codex default
    assert cfg.models.reviewer.backend == "claude_code"
    assert cfg.models.reviewer.reasoning_effort == "max"
    assert cfg.backends_in_use() == ["codex", "claude_code"]


def test_codex_role_defaults_effort_to_medium() -> None:
    cfg = parse_config(
        "project_name: x\ncommands: {test: t}\nmodels:\n  reviewer: {backend: codex, model: m}\n"
    )
    assert cfg.models.reviewer.reasoning_effort == "medium"


def test_single_backend_setup() -> None:
    cfg = parse_config(
        "project_name: x\ncommands: {test: t}\n"
        "models:\n  reviewer: {backend: claude_code, model: claude-opus-5-5}\n"
    )
    assert cfg.backends_in_use() == ["claude_code"]


def test_only_overridden_role_changes() -> None:
    cfg = parse_config(
        "project_name: x\ncommands: {test: t}\n"
        "models:\n  planner: {backend: claude_code, model: p}\n"
    )
    assert cfg.models.planner.model == "p"
    assert cfg.models.reviewer.model == "gpt-6-luna"


def test_config_and_instructions_are_always_protected() -> None:
    cfg = parse_config(
        "project_name: x\ninstructions_file: docs/AGENTS.md\ncommands: {test: t}\n"
        "protected_paths: ['**/auth/**']\n"
    )
    assert cfg.effective_protected_paths == ["orchestrator.yaml", "docs/AGENTS.md", "**/auth/**"]


def test_protected_paths_are_deduplicated(full_config_text: str) -> None:
    paths = parse_config(full_config_text).effective_protected_paths
    assert len(paths) == len(set(paths))
    assert paths[:2] == ["orchestrator.yaml", "AGENTS.md"]


def test_notification_method_accepts_list_and_dedupes() -> None:
    cfg = parse_config(
        "project_name: x\ncommands: {test: t}\n"
        "notifications:\n  method: [console, ntfy, telegram, ntfy]\n"
    )
    assert cfg.notifications.method == ["console", "ntfy", "telegram"]
    assert cfg.notifications.required_env_vars() == {
        "ntfy": ["ORCH_NTFY_URL"],
        "telegram": ["ORCH_TELEGRAM_BOT_TOKEN", "ORCH_TELEGRAM_CHAT_ID"],
    }


def test_notification_env_var_names_are_configurable() -> None:
    cfg = parse_config(
        "project_name: x\ncommands: {test: t}\n"
        "notifications:\n  method: discord\n  discord: {webhook_url_env: MY_HOOK}\n"
    )
    assert cfg.notifications.required_env_vars() == {"discord": ["MY_HOOK"]}


def test_config_is_immutable(minimal_config_text: str) -> None:
    cfg = parse_config(minimal_config_text)
    with pytest.raises(Exception, match="frozen"):
        cfg.project_name = "other"  # type: ignore[misc]


# --------------------------------------------------------------------------- errors


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("commands: {test: t}\n", "project_name"),
        ("project_name: x\n", "commands"),
        ("project_name: x\ncommands: {}\n", "commands"),
        ("project_name: x\ncommands: {test: ''}\n", "commands"),
        ("project_name: x\ncommands: {test: '   '}\n", "empty"),
        ("project_name: x\ncommands: {test: 'echo \"unterminated'}\n", "cannot be parsed"),
        ("project_name: x\ncommands: {test: yes}\n", "commands.test"),
    ],
)
def test_invalid_required_fields(text: str, expected: str) -> None:
    with pytest.raises(ConfigError, match=expected):
        parse_config(text)


def test_unknown_key_is_rejected_to_catch_typos(minimal_config_text: str) -> None:
    with pytest.raises(ConfigError, match="limts"):
        parse_config(minimal_config_text + "limts: {max_review_rounds: 1}\n")


def test_unknown_nested_key_is_rejected(minimal_config_text: str) -> None:
    with pytest.raises(ConfigError, match=r"limits\.max_cost"):
        parse_config(minimal_config_text + "limits: {max_cost: 5}\n")


def test_duplicate_yaml_key_is_rejected() -> None:
    with pytest.raises(ConfigError, match="duplicate key 'test'"):
        parse_config("project_name: x\ncommands:\n  test: a\n  test: b\n")


@pytest.mark.parametrize(
    "limits",
    [
        "{max_fix_attempts_per_step: -1}",
        "{max_review_rounds: -1}",
        "{max_total_cost_usd: 0}",
        "{max_runtime_minutes: 0}",
        "{max_total_cost_usd: lots}",
        "{max_agent_calls: 0}",
        "{command_timeout_minutes: 0}",
        "{agent_timeout_minutes: -5}",
        "{count_coder_cost: true}",
    ],
)
def test_invalid_limits(minimal_config_text: str, limits: str) -> None:
    with pytest.raises(ConfigError, match="limits"):
        parse_config(minimal_config_text + f"limits: {limits}\n")


def test_zero_retries_is_allowed(minimal_config_text: str) -> None:
    cfg = parse_config(
        minimal_config_text + "limits: {max_fix_attempts_per_step: 0, max_review_rounds: 0}\n"
    )
    assert cfg.limits.max_fix_attempts_per_step == 0


def test_unknown_backend_is_rejected(minimal_config_text: str) -> None:
    with pytest.raises(ConfigError, match=r"models\.planner\.backend"):
        parse_config(minimal_config_text + "models:\n  planner: {backend: acme, model: m}\n")


def test_old_provider_key_is_rejected(minimal_config_text: str) -> None:
    with pytest.raises(ConfigError, match=r"models\.planner\.provider"):
        parse_config(
            minimal_config_text
            + "models:\n  planner: {backend: codex, provider: openai, model: m}\n"
        )


def test_empty_model_id_is_rejected(minimal_config_text: str) -> None:
    with pytest.raises(ConfigError, match=r"models\.planner\.model"):
        parse_config(
            minimal_config_text + "models:\n  planner: {backend: claude_code, model: ''}\n"
        )


def test_unknown_notification_method(minimal_config_text: str) -> None:
    with pytest.raises(ConfigError, match=r"notifications\.method"):
        parse_config(minimal_config_text + "notifications: {method: carrier_pigeon}\n")


@pytest.mark.parametrize(
    "value", ["/etc/AGENTS.md", "../AGENTS.md", "C:\\AGENTS.md", "docs/../../x.md"]
)
def test_instructions_file_must_stay_in_repo(minimal_config_text: str, value: str) -> None:
    with pytest.raises(ConfigError, match="instructions_file"):
        parse_config(minimal_config_text + f"instructions_file: '{value}'\n")


def test_protected_path_must_stay_in_repo(minimal_config_text: str) -> None:
    with pytest.raises(ConfigError, match="protected_paths"):
        parse_config(minimal_config_text + "protected_paths: ['../outside/**']\n")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", "empty"),
        ("- a\n- b\n", "mapping"),
        ("project_name: [unclosed\n", "invalid YAML"),
    ],
)
def test_malformed_files(text: str, expected: str) -> None:
    with pytest.raises(ConfigError, match=expected):
        parse_config(text)


def test_errors_list_every_problem() -> None:
    with pytest.raises(ConfigError) as info:
        parse_config("base_branch: ''\nlimits: {max_review_rounds: -1}\n")
    message = str(info.value)
    assert "project_name" in message
    assert "commands" in message
    assert "base_branch" in message
    assert "limits.max_review_rounds" in message


# --------------------------------------------------------------------------- loading from disk


def test_load_config_from_repo(tmp_path: Path, minimal_config_text: str) -> None:
    (tmp_path / CONFIG_FILENAME).write_text(minimal_config_text, encoding="utf-8")
    assert load_config(tmp_path).project_name == "tiny"


def test_load_config_missing_file_suggests_init(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="orch init"):
        load_config(tmp_path)


def test_load_config_error_names_the_file(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text("project_name: x\n", encoding="utf-8")
    with pytest.raises(ConfigError, match=CONFIG_FILENAME):
        load_config(tmp_path)

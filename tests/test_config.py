from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from orch.config import CONFIG_FILENAME, ConfigError, load_config, named_commands, parse_config


def _with(base: str, extra: str) -> str:
    return base + textwrap.dedent(extra)


# --------------------------------------------------------------------------- happy paths


def test_full_spec_example_parses(full_config_text: str) -> None:
    cfg = parse_config(full_config_text)
    assert cfg.project_name == "example"
    assert cfg.roles.planner.model == "claude-opus-5-5"
    assert cfg.roles.coder.model == "claude-sonnet-5-5"
    assert cfg.roles.reviewer.backend == "codex"
    assert cfg.roles.reviewer.effort == "medium"
    assert cfg.backends_in_use() == ["claude_code", "codex"]


def test_minimal_config_gets_defaults(minimal_config_text: str) -> None:
    cfg = parse_config(minimal_config_text)
    assert cfg.base_branch == "main"
    assert cfg.instructions_file == "AGENTS.md"
    assert cfg.roles.planner.backend == "claude_code"
    assert cfg.roles.planner.model == "claude-opus-5-5"
    assert cfg.roles.planner.effort is None  # Claude Code keeps its own default
    assert cfg.roles.coder.backend == "claude_code"
    assert cfg.roles.coder.model == "claude-sonnet-5-5"
    assert cfg.roles.reviewer.backend == "claude_code"
    assert cfg.roles.reviewer.model == "claude-opus-5-5"
    assert cfg.roles.reviewer.effort is None
    assert cfg.backends_in_use() == ["claude_code"]
    assert cfg.limits.max_fix_attempts_per_step == 3
    assert cfg.limits.max_review_rounds == 2
    assert cfg.limits.max_runtime_minutes == 240
    assert cfg.limits.max_agent_calls == 200
    assert cfg.limits.max_notional_cost_usd is None
    assert cfg.tests.fast.timeout_minutes == 15
    assert cfg.tests.full is None
    assert cfg.limits.agent_timeout_minutes == 30


def test_cost_cap_is_optional(minimal_config_text: str) -> None:
    cfg = parse_config(minimal_config_text + "limits: {max_notional_cost_usd: 5}\n")
    assert cfg.limits.max_notional_cost_usd == 5.0


def test_tiers_keep_file_order(full_config_text: str) -> None:
    cfg = parse_config(full_config_text)
    assert [name for name, _ in cfg.tests.tiers()] == ["fast", "full"]
    assert named_commands("fast", cfg.tests.fast) == {
        "fast-1": "npm ci",
        "fast-2": "npm run lint",
        "fast-3": "npm test",
    }
    assert cfg.tests.full is not None
    assert cfg.tests.full.timeout_minutes == 60
    assert not cfg.tests.full.gpu
    assert cfg.tests.runner == "native"


def test_secrets_ports_and_manual_are_read(minimal_config_text: str) -> None:
    cfg = parse_config(
        minimal_config_text + "secrets_for_tests: [DATABASE_URL]\nports_for_tests: [PORT]\n"
    )
    assert cfg.secrets_for_tests == ["DATABASE_URL"]
    assert cfg.ports_for_tests == ["PORT"]


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ("secrets_for_tests: ['A=b']", "names only"),
        ("secrets_for_tests: [ANTHROPIC_API_KEY]", "orch removes it"),
        ("ports_for_tests: [anthropic_base_url]", "orch removes it"),
        ("secrets_for_tests: [X]\nports_for_tests: [X]", "both a secret and a port"),
    ],
)
def test_invalid_test_variables(minimal_config_text: str, extra: str, expected: str) -> None:
    with pytest.raises(ConfigError, match=expected):
        parse_config(minimal_config_text + extra + "\n")


@pytest.mark.parametrize(
    ("tests", "expected"),
    [
        ("{}", "tests.fast"),
        ("{fast: {commands: []}}", "tests.fast.commands"),
        ("{fast: {commands: ['   ']}}", "empty"),
        ("{fast: {commands: ['echo \"open']}}", "cannot be parsed"),
        ("{fast: {commands: [t], timeout_minutes: 0}}", "timeout_minutes"),
        ("{fast: {commands: [t], runner: wsl}}", "runner"),
        ("{fast: {commands: [t], gpu: true}}", "tests.fast.gpu"),
    ],
)
def test_invalid_tiers(tests: str, expected: str) -> None:
    with pytest.raises(ConfigError, match=expected):
        parse_config(f"project_name: x\ntests: {tests}\n")


def test_models_are_plug_and_play() -> None:
    cfg = parse_config(
        textwrap.dedent(
            """\
            project_name: x
            tests: { fast: { commands: ["make test"] } }
            roles:
              planner:  { backend: codex, model: gpt-5.6-terra, effort: high }
              coder:    { backend: codex, model: some-future-model }
              reviewer: { backend: claude_code, model: claude-opus-5-5, effort: max }
            """
        )
    )
    assert cfg.roles.planner.backend == "codex"
    assert cfg.roles.planner.model == "gpt-5.6-terra"
    assert cfg.roles.planner.effort == "high"
    assert cfg.roles.coder.effort == "medium"  # codex default
    assert cfg.roles.reviewer.backend == "claude_code"
    assert cfg.roles.reviewer.effort == "max"
    assert cfg.backends_in_use() == ["codex", "claude_code"]


def test_codex_role_defaults_effort_to_medium() -> None:
    cfg = parse_config(
        "project_name: x\ntests: {fast: {commands: [t]}}\n"
        "roles:\n  reviewer: {backend: codex, model: m}\n"
    )
    assert cfg.roles.reviewer.effort == "medium"


def test_single_backend_setup() -> None:
    cfg = parse_config(
        "project_name: x\ntests: {fast: {commands: [t]}}\n"
        "roles:\n  reviewer: {backend: claude_code, model: claude-opus-5-5}\n"
    )
    assert cfg.backends_in_use() == ["claude_code"]


def test_only_overridden_role_changes() -> None:
    cfg = parse_config(
        "project_name: x\ntests: {fast: {commands: [t]}}\n"
        "roles:\n  planner: {backend: claude_code, model: p}\n"
    )
    assert cfg.roles.planner.model == "p"
    assert cfg.roles.reviewer.model == "claude-opus-5-5"


def test_config_and_instructions_are_always_protected() -> None:
    cfg = parse_config(
        "project_name: x\ninstructions_file: docs/AGENTS.md\ntests: {fast: {commands: [t]}}\n"
        "protected_paths: ['**/auth/**']\n"
    )
    assert cfg.effective_protected_paths == ["orchestrator.yaml", "docs/AGENTS.md", "**/auth/**"]


def test_protected_paths_are_deduplicated(full_config_text: str) -> None:
    paths = parse_config(full_config_text).effective_protected_paths
    assert len(paths) == len(set(paths))
    assert paths[:2] == ["orchestrator.yaml", "AGENTS.md"]


def test_config_is_immutable(minimal_config_text: str) -> None:
    cfg = parse_config(minimal_config_text)
    with pytest.raises(Exception, match="frozen"):
        cfg.project_name = "other"  # type: ignore[misc]


# --------------------------------------------------------------------------- errors


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("tests: {fast: {commands: [t]}}\n", "project_name"),
        ("project_name: x\n", "tests"),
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
    with pytest.raises(ConfigError, match="duplicate key 'fast'"):
        parse_config("project_name: x\ntests:\n  fast: a\n  fast: b\n")


@pytest.mark.parametrize(
    "limits",
    [
        "{max_fix_attempts_per_step: -1}",
        "{max_review_rounds: -1}",
        "{max_notional_cost_usd: 0}",
        "{max_runtime_minutes: 0}",
        "{max_notional_cost_usd: lots}",
        "{max_agent_calls: 0}",
        "{command_timeout_minutes: 9}",
        "{max_notional_cost_usd: -1}",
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
    with pytest.raises(ConfigError, match=r"roles\.planner\.backend"):
        parse_config(minimal_config_text + "roles:\n  planner: {backend: acme, model: m}\n")


def test_old_provider_key_is_rejected(minimal_config_text: str) -> None:
    with pytest.raises(ConfigError, match=r"roles\.planner\.provider"):
        parse_config(
            minimal_config_text
            + "roles:\n  planner: {backend: codex, provider: openai, model: m}\n"
        )


@pytest.mark.parametrize(
    ("extra", "hint"),
    [
        ("models: {planner: {backend: codex, model: m}}", "renamed to `roles`"),
        ("roles: {planner: {backend: codex, model: m, reasoning_effort: low}}", "`effort`"),
        ("worktree_root: ../wt", "worktrees_root"),
        ("notifications: {method: console}", "user config.yaml"),
        ("commands: {test: t}", "tests.fast.commands"),
        ("limits: {max_total_cost_usd: 5}", "max_notional_cost_usd"),
        ("limits: {command_timeout_minutes: 5}", "timeout_minutes"),
    ],
)
def test_moved_keys_say_where_they_went(minimal_config_text: str, extra: str, hint: str) -> None:
    with pytest.raises(ConfigError, match=hint):
        parse_config(minimal_config_text + extra + "\n")


def test_role_account_is_optional(minimal_config_text: str) -> None:
    cfg = parse_config(
        minimal_config_text
        + "roles: {planner: {backend: claude_code, model: opus, account: claude-work}}\n"
    )
    assert cfg.roles.planner.account == "claude-work"
    assert cfg.roles.coder.account is None


def test_empty_model_id_is_rejected(minimal_config_text: str) -> None:
    with pytest.raises(ConfigError, match=r"roles\.planner\.model"):
        parse_config(minimal_config_text + "roles:\n  planner: {backend: claude_code, model: ''}\n")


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
    assert "tests" in message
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

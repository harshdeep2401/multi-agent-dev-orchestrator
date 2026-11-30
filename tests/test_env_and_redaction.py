from __future__ import annotations

import os
from pathlib import Path

from orch.env import Env
from orch.logging_utils import REDACTED, redact


def test_env_prefers_process_environment(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("A=from_file\nB=only_file\nC=\n", encoding="utf-8")
    env = Env.load(tmp_path, environ={"A": "from_env"})
    assert env.get("A") == "from_env"
    assert env.source("A") == "environment"
    assert env.get("B") == "only_file"
    assert env.source("B") == ".env"
    assert env.get("C") is None
    assert env.get("MISSING") is None
    assert env.source("MISSING") is None


def test_empty_process_value_falls_back_to_dotenv(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("A=from_file\n", encoding="utf-8")
    env = Env.load(tmp_path, environ={"A": ""})
    assert env.get("A") == "from_file"


def test_env_without_dotenv_file(tmp_path: Path) -> None:
    env = Env.load(tmp_path, environ={"X": "1"})
    assert env.get("X") == "1"


def test_dotenv_is_not_copied_into_os_environ(tmp_path: Path) -> None:
    name = "ORCH_TEST_SHOULD_NOT_LEAK"
    (tmp_path / ".env").write_text(f"{name}=secret\n", encoding="utf-8")
    Env.load(tmp_path)
    assert name not in os.environ


def test_values_for_skips_unset() -> None:
    env = Env(environ={"A": "aaaaaaaa"}, dotenv={"B": "bbbbbbbb"})
    assert sorted(env.values_for({"A", "B", "C"})) == ["aaaaaaaa", "bbbbbbbb"]


def test_redact_known_values() -> None:
    text = "key=hunter2hunter2 and again hunter2hunter2"
    assert redact(text, ["hunter2hunter2"]) == f"key={REDACTED} and again {REDACTED}"


def test_redact_ignores_very_short_values() -> None:
    assert redact("a b c", ["a"]) == "a b c"


def test_redact_longest_secret_first() -> None:
    assert redact("abcdefghij", ["abcdef", "abcdefghij"]) == REDACTED


def test_redact_credential_shapes_without_knowing_values() -> None:
    samples = [
        "sk-ant-api03-AbCdEfGhIjKlMnOp",
        "sk-proj-AbCdEfGhIjKlMnOpQrStUv",
        "ghp_" + "a" * 36,
        "123456789:" + "A" * 35,
        "https://discord.com/api/webhooks/123/abcDEF",
    ]
    for sample in samples:
        out = redact(f"before {sample} after")
        assert sample not in out, sample
        assert out.startswith("before ") and REDACTED in out


def test_redact_leaves_normal_text_alone() -> None:
    text = "FAILED tests/test_x.py::test_sk - AssertionError: expected 3"
    assert redact(text) == text

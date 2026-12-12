from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from orch.backends import make_backend
from orch.backends.base import AgentRequest, looks_like_usage_limit
from orch.backends.claude_code import ClaudeCodeBackend, parse_result

from .fakes import write_fake_cli

SCHEMA = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}

# Shape captured from Claude Code 2.1.332 (`claude -p --output-format json --json-schema`).
SUCCESS = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "num_turns": 4,
    "result": '{"a":"x"}',
    "structured_output": {"a": "x"},
    "session_id": "0d325f05-e357-4735-b793-d0183f461ff8",
    "total_cost_usd": 0.0280661,
    "usage": {
        "input_tokens": 6,
        "cache_creation_input_tokens": 6047,
        "cache_read_input_tokens": 11761,
        "output_tokens": 269,
    },
    "permission_denials": [],
}


def _request(tmp_path: Path, **kw: object) -> AgentRequest:
    defaults: dict[str, object] = {
        "prompt": "plan it",
        "model": "claude-opus-5-5",
        "workdir": tmp_path,
        "mode": "read_only",
        "log_dir": tmp_path / "logs",
        "label": "planner-1",
        "timeout_s": 30,
    }
    return AgentRequest(**{**defaults, **kw})  # type: ignore[arg-type]


def _parse(data: object, *, returncode: int = 0, stderr: str = "", want: bool = True):  # type: ignore[no-untyped-def]
    stdout = data if isinstance(data, str) else json.dumps(data)
    return parse_result(
        stdout,
        stderr,
        returncode=returncode,
        model="m",
        want_structured=want,
        duration_s=1.0,
        log_path=Path("x.log"),
    )


# --------------------------------------------------------------------------- argv


def test_read_only_argv(tmp_path: Path) -> None:
    argv = ClaudeCodeBackend({}).build_argv(_request(tmp_path, output_schema=SCHEMA))
    assert argv[:2] == ["claude", "-p"]
    assert argv[argv.index("--output-format") + 1] == "json"
    assert argv[argv.index("--model") + 1] == "claude-opus-5-5"
    assert argv[argv.index("--tools") + 1] == "Read,Glob,Grep"
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert "--restricted" in argv
    assert argv[argv.index("--permission-prompts") + 1] == "none"
    assert "--strict-mcp-config" in argv
    assert json.loads(argv[argv.index("--json-schema") + 1]) == SCHEMA
    assert "plan it" not in argv  # the prompt goes on stdin
    assert "--effort" not in argv
    assert "--resume" not in argv


def test_effort_and_resume(tmp_path: Path) -> None:
    argv = ClaudeCodeBackend({}).build_argv(
        _request(tmp_path, effort="high", resume_session_id="abc")
    )
    assert argv[argv.index("--effort") + 1] == "high"
    assert argv[argv.index("--resume") + 1] == "abc"
    assert "--json-schema" not in argv


def test_edit_mode_has_file_tools_only(tmp_path: Path) -> None:
    argv = ClaudeCodeBackend({}).build_argv(_request(tmp_path, mode="edit"))
    assert argv[argv.index("--tools") + 1] == "Read,Glob,Grep,Edit,Write"
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
    assert "--restricted" in argv
    assert "--dangerously-skip-permissions" not in argv


@pytest.mark.parametrize("mode", ["read_only", "edit"])
def test_every_role_is_confined(tmp_path: Path, mode: str) -> None:
    argv = ClaudeCodeBackend({}).build_argv(_request(tmp_path, mode=mode))
    permissions = json.loads(argv[argv.index("--settings") + 1])["permissions"]
    assert permissions["blockReadsOutsideWorkingDirectories"] is True
    assert permissions["blockWritesOutsideWorkingDirectories"] is True
    for rule in (
        "Read(.env*)",
        "Edit(.env*)",
        "Read(*.pem)",
        "Edit(.git)",
        "Edit(.git/**)",
        "Read(docs/private/**)",
        "Edit(docs/private/**)",
    ):
        assert rule in permissions["deny"]


def test_registry() -> None:
    assert isinstance(make_backend("claude_code", {}), ClaudeCodeBackend)
    with pytest.raises(ValueError, match="unknown backend"):
        make_backend("nope", {})


# --------------------------------------------------------------------------- parsing


def test_parse_success() -> None:
    result = _parse(SUCCESS)
    assert result.ok
    assert result.structured == {"a": "x"}
    assert result.session_id == SUCCESS["session_id"]
    assert result.reported_cost_usd == pytest.approx(0.0280661)
    assert result.usage.input_tokens == 6 + 6047 + 11761
    assert result.usage.cached_input_tokens == 11761
    assert result.usage.output_tokens == 269
    assert result.error is None
    assert not result.usage_limited


def test_parse_success_without_schema() -> None:
    data = {**SUCCESS, "structured_output": None, "result": "hello"}
    result = _parse(data, want=False)
    assert result.ok
    assert result.text == "hello"


def test_parse_missing_structured_output() -> None:
    result = _parse({**SUCCESS, "structured_output": None})
    assert not result.ok
    assert "without a structured answer" in (result.error or "")


def test_parse_is_error() -> None:
    data = {**SUCCESS, "is_error": True, "subtype": "error_max_turns", "result": "ran out"}
    result = _parse(data, returncode=1)
    assert not result.ok
    assert "error_max_turns" in (result.error or "")
    assert not result.usage_limited


def test_parse_usage_limit_by_status() -> None:
    data = {**SUCCESS, "is_error": True, "result": "API Error", "api_error_status": 429}
    assert _parse(data, returncode=1).usage_limited


def test_parse_usage_limit_by_message() -> None:
    data = {**SUCCESS, "is_error": True, "result": "You've hit your limit · resets 3pm"}
    assert _parse(data, returncode=1).usage_limited


def test_success_mentioning_rate_limits_is_not_a_usage_limit() -> None:
    data = {**SUCCESS, "result": "Added rate limit middleware (429 responses)."}
    result = _parse(data)
    assert result.ok
    assert not result.usage_limited


def test_parse_not_json() -> None:
    result = _parse("Error: not logged in", returncode=1, stderr="Please run /login")
    assert not result.ok
    assert "no JSON result" in (result.error or "")
    assert "Please run /login" in (result.error or "")


def test_parse_empty_output_with_limit_message() -> None:
    result = _parse("", returncode=1, stderr="Claude usage limit reached. Resets at 5pm.")
    assert result.usage_limited


@pytest.mark.parametrize(
    "text",
    ["usage limit reached", "Rate limit exceeded", "HTTP 429", "quota exhausted", "resets in 2h"],
)
def test_usage_limit_detection(text: str) -> None:
    assert looks_like_usage_limit(text)


def test_usage_limit_detection_negative() -> None:
    assert not looks_like_usage_limit("tests failed: expected 4 got 5", None, "")


# --------------------------------------------------------------------------- real process


FAKE_CLAUDE = """
import json, os, sys
prompt = sys.stdin.read()
record = {"argv": sys.argv[1:], "prompt": prompt,
          "has_api_key": "ANTHROPIC_API_KEY" in os.environ, "cwd": os.getcwd()}
open(os.environ["FAKE_RECORD"], "w").write(json.dumps(record))
mode = os.environ.get("FAKE_MODE", "ok")
if mode == "sleep":
    import time; time.sleep(30)
if mode == "garbage":
    print("not json"); sys.exit(1)
print("a warning on stderr", file=sys.stderr)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                  "result": "{}", "structured_output": {"a": prompt.upper()},
                  "session_id": "s1", "total_cost_usd": 0.5,
                  "usage": {"input_tokens": 1, "output_tokens": 2}}))
"""


def test_run_end_to_end_with_fake_cli(tmp_path: Path) -> None:
    exe = write_fake_cli(tmp_path, "claude", FAKE_CLAUDE)
    record = tmp_path / "record.json"
    env = {**os.environ, "FAKE_RECORD": str(record)}
    env.pop("ANTHROPIC_API_KEY", None)
    backend = ClaudeCodeBackend(env, executable=exe)
    work = tmp_path / "work"
    work.mkdir()
    result = backend.run(_request(tmp_path, workdir=work, prompt="hello", output_schema=SCHEMA))

    assert result.ok, result.error
    assert result.structured == {"a": "HELLO"}
    assert result.session_id == "s1"
    seen = json.loads(record.read_text())
    assert seen["prompt"] == "hello"  # delivered on stdin
    assert "hello" not in seen["argv"]
    assert not seen["has_api_key"]
    assert seen["cwd"] == str(work)
    logs = tmp_path / "logs"
    assert (logs / "planner-1.prompt.md").read_text() == "hello"
    assert "a warning" in (logs / "planner-1.claude.stderr.log").read_text()
    assert json.loads((logs / "planner-1.claude.json").read_text())["session_id"] == "s1"


def test_run_timeout(tmp_path: Path) -> None:
    exe = write_fake_cli(tmp_path, "claude", FAKE_CLAUDE)
    env = {**os.environ, "FAKE_RECORD": str(tmp_path / "r.json"), "FAKE_MODE": "sleep"}
    result = ClaudeCodeBackend(env, executable=exe).run(_request(tmp_path, timeout_s=1))
    assert not result.ok
    assert result.timed_out
    assert "timed out" in (result.error or "")


def test_run_garbage_output(tmp_path: Path) -> None:
    exe = write_fake_cli(tmp_path, "claude", FAKE_CLAUDE)
    env = {**os.environ, "FAKE_RECORD": str(tmp_path / "r.json"), "FAKE_MODE": "garbage"}
    result = ClaudeCodeBackend(env, executable=exe).run(_request(tmp_path))
    assert not result.ok
    assert "no JSON result" in (result.error or "")


def test_run_missing_cli(tmp_path: Path) -> None:
    backend = ClaudeCodeBackend({"PATH": str(tmp_path)}, executable="claude-not-installed")
    result = backend.run(_request(tmp_path))
    assert not result.ok
    assert "not found" in (result.error or "")


def test_session_limit_message_is_recognised() -> None:
    # Seen from Claude Code 2.1.346 on a Pro account.
    assert looks_like_usage_limit(
        "You've hit your 5-hour limit \u00b7 resets 3:40pm (Asia/Kolkata)"
    )

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from orch.backends import make_backend
from orch.backends.base import AgentRequest
from orch.backends.codex import CodexBackend, parse_events

from .fakes import write_fake_cli

SCHEMA = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}

# Shape captured from codex-cli 0.172.0 (`codex exec --json`).
EVENTS: list[dict[str, Any]] = [
    {"type": "thread.started", "thread_id": "01a22b84-ffc8-7ea1-b201-bc0a50d9d536"},
    {"type": "turn.started"},
    {
        "type": "item.completed",
        "item": {"id": "item_0", "type": "agent_message", "text": "Reading."},
    },
    {
        "type": "item.completed",
        "item": {"id": "item_1", "type": "command_execution", "command": "cat notes.txt"},
    },
    {
        "type": "item.completed",
        "item": {"id": "item_2", "type": "agent_message", "text": '{"a":"x"}'},
    },
    {
        "type": "turn.completed",
        "usage": {
            "input_tokens": 27130,
            "cached_input_tokens": 100,
            "output_tokens": 176,
            "reasoning_output_tokens": 33,
        },
    },
]


def _jsonl(events: list[dict[str, Any]]) -> str:
    return "\n".join(json.dumps(e) for e in events) + "\n"


def _request(tmp_path: Path, **kw: object) -> AgentRequest:
    defaults: dict[str, object] = {
        "prompt": "review it",
        "model": "gpt-6-luna",
        "workdir": tmp_path,
        "mode": "read_only",
        "log_dir": tmp_path / "logs",
        "label": "review-1",
        "timeout_s": 30,
        "reasoning_effort": "medium",
    }
    return AgentRequest(**{**defaults, **kw})  # type: ignore[arg-type]


def _parse(events: list[dict[str, Any]] | str, **kw: object):  # type: ignore[no-untyped-def]
    args: dict[str, object] = {
        "last_message": None,
        "returncode": 0,
        "model": "m",
        "want_structured": True,
        "duration_s": 1.0,
        "log_path": Path("x.jsonl"),
    }
    args.update(kw)
    jsonl = events if isinstance(events, str) else _jsonl(events)
    return parse_events(jsonl, str(args.pop("stderr", "")), **args)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- argv


def test_read_only_argv(tmp_path: Path) -> None:
    schema, last = tmp_path / "s.json", tmp_path / "last.txt"
    argv = CodexBackend({}).build_argv(_request(tmp_path, output_schema=SCHEMA), schema, last)
    assert argv[:3] == ["codex", "exec", "--json"]
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    assert argv[argv.index("-m") + 1] == "gpt-6-luna"
    assert argv[argv.index("-c") + 1] == "model_reasoning_effort=medium"
    assert argv[argv.index("--output-schema") + 1] == str(schema)
    assert argv[argv.index("-o") + 1] == str(last)
    assert argv[argv.index("--cd") + 1] == str(tmp_path)
    assert argv[-1] == "-"  # prompt from stdin
    assert "review it" not in argv


def test_no_effort_no_schema(tmp_path: Path) -> None:
    argv = CodexBackend({}).build_argv(
        _request(tmp_path, reasoning_effort=None), tmp_path / "s", tmp_path / "l"
    )
    assert "-c" not in argv
    assert "--output-schema" not in argv


def test_edit_and_resume_not_yet(tmp_path: Path) -> None:
    backend = CodexBackend({})
    with pytest.raises(NotImplementedError, match="milestone 4"):
        backend.build_argv(_request(tmp_path, mode="edit"), tmp_path / "s", tmp_path / "l")
    with pytest.raises(NotImplementedError, match="milestone 4"):
        backend.build_argv(
            _request(tmp_path, resume_session_id="x"), tmp_path / "s", tmp_path / "l"
        )


def test_registry() -> None:
    assert isinstance(make_backend("codex", {}), CodexBackend)


# --------------------------------------------------------------------------- parsing


def test_parse_success_uses_last_agent_message() -> None:
    result = _parse(EVENTS)
    assert result.ok, result.error
    assert result.structured == {"a": "x"}
    assert result.session_id == "01a22b84-ffc8-7ea1-b201-bc0a50d9d536"
    assert result.usage.input_tokens == 27130
    assert result.usage.cached_input_tokens == 100
    assert result.usage.output_tokens == 176
    assert result.reported_cost_usd is None


def test_output_file_wins_over_events() -> None:
    result = _parse(EVENTS, last_message='{"a":"from file"}')
    assert result.structured == {"a": "from file"}


def test_usage_is_summed_over_turns() -> None:
    turn = {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}
    result = _parse([*EVENTS, turn])
    assert result.usage.input_tokens == 27140
    assert result.usage.output_tokens == 181


def test_turn_failed() -> None:
    events = [EVENTS[0], {"type": "turn.failed", "error": {"message": "model overloaded"}}]
    result = _parse(events, returncode=1)
    assert not result.ok
    assert "model overloaded" in (result.error or "")
    assert not result.usage_limited


def test_usage_limit_error_event() -> None:
    events = [
        EVENTS[0],
        {"type": "error", "message": "You've hit your usage limit. Try again later."},
    ]
    result = _parse(events, returncode=1)
    assert result.usage_limited


def test_nonzero_exit_without_events() -> None:
    result = _parse("", returncode=2, stderr="Not logged in")
    assert not result.ok
    assert "Not logged in" in (result.error or "")


def test_final_message_not_json() -> None:
    result = _parse(EVENTS, last_message="Sure! Here is the review.")
    assert not result.ok
    assert "not valid JSON" in (result.error or "")


def test_missing_final_message() -> None:
    result = _parse(EVENTS[:2])
    assert not result.ok
    assert "without a structured answer" in (result.error or "")


def test_text_mode_success() -> None:
    result = _parse(EVENTS, want_structured=False)
    assert result.ok
    assert result.text == '{"a":"x"}'
    assert result.structured is None


def test_junk_lines_are_ignored() -> None:
    assert _parse("not json\n[1,2]\n" + _jsonl(EVENTS)).ok


# --------------------------------------------------------------------------- real process


FAKE_CODEX = """
import json, os, sys
argv = sys.argv[1:]
prompt = sys.stdin.read()
schema = json.load(open(argv[argv.index("--output-schema") + 1]))
record = {"argv": argv, "prompt": prompt, "schema": schema,
          "has_api_key": "OPENAI_API_KEY" in os.environ}
open(os.environ["FAKE_RECORD"], "w").write(json.dumps(record))
print(json.dumps({"type": "thread.started", "thread_id": "t1"}))
answer = json.dumps({"a": prompt[::-1]})
open(argv[argv.index("-o") + 1], "w").write(answer)
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": answer}}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 7, "output_tokens": 3}}))
"""


@pytest.mark.skipif(sys.platform == "win32", reason="fake CLI uses a shebang")
def test_run_end_to_end_with_fake_cli(tmp_path: Path) -> None:
    exe = write_fake_cli(tmp_path, "codex", FAKE_CODEX)
    record = tmp_path / "record.json"
    env = {**os.environ, "FAKE_RECORD": str(record)}
    env.pop("OPENAI_API_KEY", None)
    result = CodexBackend(env, executable=str(exe)).run(
        _request(tmp_path, prompt="abc", output_schema=SCHEMA)
    )
    assert result.ok, result.error
    assert result.structured == {"a": "cba"}
    assert result.session_id == "t1"
    assert result.usage.output_tokens == 3
    seen = json.loads(record.read_text())
    assert seen["prompt"] == "abc"
    assert seen["schema"] == SCHEMA
    assert not seen["has_api_key"]
    assert (tmp_path / "logs" / "review-1.prompt.md").read_text() == "abc"

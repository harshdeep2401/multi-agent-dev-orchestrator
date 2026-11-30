from __future__ import annotations

import pytest
from typer.testing import CliRunner

from orch import __version__
from orch.cli import app

runner = CliRunner()


def test_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert __version__ in result.output


def test_no_args_shows_help() -> None:
    result = runner.invoke(app, [])
    for command in ["init", "run", "resume", "status", "config"]:
        assert command in result.output


@pytest.mark.parametrize(
    "argv",
    [
        ["init"],
        ["run", "add a button"],
        ["run", "--plan-only", "add a button"],
        ["run", "--dry-run", "add a button"],
        ["resume", "abc123"],
        ["status"],
        ["status", "abc123"],
    ],
)
def test_stubs_exit_with_not_implemented(argv: list[str]) -> None:
    result = runner.invoke(app, argv)
    assert result.exit_code == 2
    assert "not implemented yet" in result.output


def test_run_requires_task() -> None:
    result = runner.invoke(app, ["run"])
    assert result.exit_code != 0

from __future__ import annotations

import textwrap

import pytest

FULL_CONFIG = textwrap.dedent(
    """\
    project_name: example
    base_branch: main
    instructions_file: AGENTS.md

    models:
      planner:  { provider: anthropic, model: claude-opus-5-5 }
      coder:    { provider: anthropic, model: claude-sonnet-5-5 }
      reviewer: { provider: openai,    model: gpt-6-luna, reasoning_effort: medium }

    commands:
      install: "npm ci"
      lint:    "npm run lint"
      test:    "npm test"
      build:   "npm run build"

    limits:
      max_fix_attempts_per_step: 3
      max_review_rounds: 2
      max_total_cost_usd: 10
      max_runtime_minutes: 120

    protected_paths:
      - "prisma/schema.prisma"
      - "**/auth/**"
      - ".github/workflows/**"
      - "orchestrator.yaml"
      - "AGENTS.md"

    notifications:
      method: console
    """
)

MINIMAL_CONFIG = textwrap.dedent(
    """\
    project_name: tiny
    commands:
      test: "python -m pytest"
    """
)


@pytest.fixture
def full_config_text() -> str:
    return FULL_CONFIG


@pytest.fixture
def minimal_config_text() -> str:
    return MINIMAL_CONFIG

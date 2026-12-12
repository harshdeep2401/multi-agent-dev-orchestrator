"""Planner: task + repo summary + project rules -> a validated, structured Plan."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from orch.backends.base import AgentBackend, AgentRequest
from orch.config import OrchestratorConfig, RoleConfig
from orch.plan import MAX_STEPS, PLAN_JSON_SCHEMA, Plan
from orch.repo_context import RepoContext
from orch.roles.base import AgentCaller

# One retry: a malformed plan or a failed call gets exactly one more chance.
MAX_ATTEMPTS = 2

PROMPT = """\
You are the PLANNER in an automated development pipeline. You do not write code. You read the
repository and produce a plan that a separate coding agent will carry out step by step. After
each step the project's commands are run and must pass:
{commands}

# Task from the user
<task>
{task}
</task>

# How to plan
- Read the code you need (you have read-only file tools) before deciding on steps.
- Use as few steps as the task needs (at most {max_steps}). Each step must be small enough for
  one focused coding session and must leave the project building with all commands passing.
- Number steps 1, 2, 3 ... ; `depends_on` may only name earlier steps.
- `files`: repo-relative paths each step will most likely create or change.
- `acceptance_criteria`: concrete, checkable statements (tests that must exist or pass,
  behaviour that must be observable). Include adding or updating tests where it makes sense.
- Follow the project rules below and the existing style of the code.
- These paths are protected and need the user's approval to change; avoid them unless the
  task truly requires it, and say so in `risks` if it does:
{protected}

# Open questions
Ask only about decisions that are genuinely the user's: product behaviour the task leaves
open, paid services, deleting data, security-sensitive or protected changes. Give at least two
concrete options and your recommendation. Do NOT ask about technical choices with a sensible
default: decide them yourself. If nothing needs the user, `open_questions` is [].

# Project rules
{rules}
{documents}
# Repository
{repo}

Answer with the JSON object described by the output schema, and nothing else.
"""

RETRY_NOTE = """

# Your previous answer was rejected
{problem}
Produce the complete plan again, fixing this.
"""


class PlannerError(Exception):
    """The planner could not produce a valid plan."""


def build_prompt(
    task: str, context: RepoContext, config: OrchestratorConfig, documents: str = ""
) -> str:
    commands = "\n".join(f"  - `{cmd}`" for cmd in config.tests.fast.commands)
    protected = "\n".join(f"  - `{p}`" for p in config.effective_protected_paths)
    return PROMPT.format(
        commands=commands,
        task=task.strip(),
        max_steps=MAX_STEPS,
        protected=protected,
        rules=context.render_instructions(),
        documents=f"\n{documents}\n" if documents else "",
        repo=context.render(),
    )


def _describe(exc: ValidationError) -> str:
    lines = []
    for err in exc.errors()[:20]:
        loc = ".".join(str(p) for p in err["loc"]) or "<root>"
        lines.append(f"- {loc}: {err['msg'].removeprefix('Value error, ')}")
    return "The plan did not pass validation:\n" + "\n".join(lines)


@dataclass
class Planner:
    backend: AgentBackend
    role: RoleConfig
    caller: AgentCaller
    config: OrchestratorConfig
    workdir: Path
    log_dir: Path
    timeout_s: float

    def plan(self, task: str, repo_context: RepoContext, documents: str = "") -> Plan:
        base_prompt = build_prompt(task, repo_context, self.config, documents)
        prompt = base_prompt
        problem = "no attempt made"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            result = self.caller.call(
                "planner",
                self.backend,
                AgentRequest(
                    prompt=prompt,
                    model=self.role.model,
                    effort=self.role.effort,
                    workdir=self.workdir,
                    mode="read_only",
                    log_dir=self.log_dir,
                    label=f"planner-{attempt}",
                    timeout_s=self.timeout_s,
                    output_schema=PLAN_JSON_SCHEMA,
                ),
            )
            if not result.ok:
                problem = f"The call failed: {result.error}"
            else:
                try:
                    return Plan.model_validate(result.structured)
                except ValidationError as exc:
                    problem = _describe(exc)
            prompt = base_prompt + RETRY_NOTE.format(problem=problem)
        raise PlannerError(f"no valid plan after {MAX_ATTEMPTS} attempts. {problem}")

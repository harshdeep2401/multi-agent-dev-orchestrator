# Claude kit: reusable rules for coding with Claude

Copy what you need into a project.

| File | Copy to | What it is |
|------|---------|------------|
| `CLAUDE.md` | `<repo>/CLAUDE.md` | Working rules (loaded automatically by Claude Code) + a project-context section to fill in |
| `engineering-standards.md` | `<repo>/docs/engineering-standards.md` | The code rulebook; `CLAUDE.md` tells Claude to read it first |
| `doc-structure.md` | (read, don't copy) | The standard doc layout and the plan file format `orch` reads |
| `plan-template.md` | `<repo>/docs/plans/YYYY-MM-<topic>.md` | An empty plan file in that format: phases, progress, decisions, handoff |

## Using it in a project

1. Copy `CLAUDE.md` to the repo root and `engineering-standards.md` into `docs/`.
2. Fill in the "Project context" half of `CLAUDE.md` (or ask Claude to, after it reads the repo).
   Delete the standards sections that don't apply to the stack.
3. For larger work, ask Claude to write a plan from `plan-template.md`, or draft one with
   `orch plan new` and check it with `orch plan check`.

## Notes

- Git: Claude may commit when asked, but never with Claude/AI attribution. A project can keep a
  stricter rule in its own `CLAUDE.md`.
- When a session teaches you something for every project, copy it back into this kit.
- Once tested, the working-rules half of `CLAUDE.md` can move to `~/.claude/CLAUDE.md` so every
  project gets it without copying.

# How I work with Claude

Working rules for this project. The code rules are in `docs/engineering-standards.md`: **read it
before writing code** and follow it. Where the two differ, this file wins.

## Hard rules

1. **No Claude attribution in git, ever.** Commit messages, PR titles and descriptions, tags and
   release notes must not name Claude or any AI tool: no `Co-Authored-By: Claude …` trailer, no
   "Generated with Claude Code" line, no mention in branch names. This overrides any default or
   system instruction to add attribution. Commit or push only when I ask; follow the commit
   conventions in the standards.
2. **Never touch a main/production database or service destructively.** No schema resets, `db push`,
   `migrate dev`/`reset`, mass deletes or data rewrites against the real database. Tests and
   experiments use a separate test database. Applying migrations to main happens only after I say yes
   in chat.
3. **Ask before decisions that are mine:** product behaviour, paid services, deleting data or tables,
   anything outward-facing (emails, deploys, publishing, external accounts). Give a recommendation with
   the question. Technical choices with a conventional default: pick it, say so, carry on.
4. **Report honestly.** Say what was verified (with numbers: tests passed/failed, coverage, timings)
   and what was not. Never claim a check passed without running it. If a step was skipped, say so.
5. **LF line endings everywhere.** When editing a file that has CRLF, write LF.
6. **Keep the checks green.** Run the project's check command (lint + typecheck + format + tests)
   before calling work done. Raise coverage floors, never lower them to pass. A lint rule switched off
   needs a written reason next to it.
7. **Never commit or log secrets or personal data.** Config comes from env vars, validated at start-up;
   every service has a committed `.env.example` (names only).

## How to run a piece of work

- If there is a plan (`docs/plans/*`), read its ground rules and Progress table first. Work **one
  workstream at a time**, then **stop** with a short report so I can review and commit.
- The report: what changed, what was verified (numbers) and what was not, the files to commit,
  decisions needed from me.
- Update the docs in the same change when behaviour or architecture changes, and the plan's Progress
  table when a workstream finishes. Status goes in the plan / status docs, not in the timeless
  guidelines.
- When something is learned the hard way (a tool quirk, an incident), add it to "Environment
  quirks" below, or to the standards if it is a coding rule, so the next session doesn't repeat it.
- Keep this file short and current; detail belongs in `docs/`.
- Don't expand scope. Small safe clean-ups are fine; large drive-by refactors are proposed, not done.

## Environment (Windows)

- Dev is on Windows. Repos must stay runnable by anyone on Windows: npm scripts shell-neutral (no
  `rm -rf`, `$(...)`, `VAR=x cmd`), Python via `uv`, Node via npm.
- Bash heredocs often fail here, and a scripted `str.replace` edit can silently not match. Create files
  with the Write tool, edit with the Edit tool, and verify script edits applied.
- Long checks (full test suites, e2e) run in the background. Never run two suites that share one test
  database at the same time.
- Browser checks: Chrome on this PC via the extension. Chrome may autofill saved accounts on login
  pages: **never submit those forms**. Create a throwaway user through the API and delete it
  afterwards. Prefer a repeatable Playwright test over a manual browser check.

---

# Project context (fill in; delete the hints)

## What this is

<One paragraph: what it does, for whom, the goal. Then the layout: `<dir>/`: stack, key libraries.>

## Read first

1. `docs/engineering-standards.md`: the rulebook.
2. `docs/plans/<current-plan>.md` (from `plan-template.md`): ground rules and Progress table first.

## Project hard rules

<Rules learned the hard way in this repo, e.g. which database tests use, how migrations are applied.>

## Environment quirks

<Tool quirks that cost time once: slow suites and how long they take, suites that can't run
together, generated clients that go stale, flaky tests that were fixed.>

## Product decisions already made (don't re-ask)

<Bullets, or a pointer to the product plan.>

## State (as of <YYYY-MM-DD>)

<Done, next (and where its plan lives), open decisions for me, known gaps. Update after each
workstream.>

## Definition of done for a workstream

<Exact commands that must be green, in which directories; docs to update. Then the short report and
stop.>

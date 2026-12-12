# Standard project docs

One layout for every project, so you and `orch` always know where to look. Only the **plan file**
has a fixed format. Every other document is free text: `orch` reads it, it doesn't parse it.

## Layout

```
CLAUDE.md or AGENTS.md     hard rules and "read first"; short
docs/
  README.md                index: which document answers which question
  product.md               what it is, who it is for, features, scope and non-goals
  architecture.md          tech stack, parts, data and contracts, how it runs
  rules.md                 how code is written and checked here
  research/                raw inputs you gathered: research, AI chat exports, comparisons
  client/                  raw inputs from a client: requirements, meeting notes, emails
  private/                 gitignored: contracts, prices, contact details
  plans/
    YYYY-MM-<topic>.md     one piece of work, in the format below
```

Add files when there is something to put in them. A small project needs `CLAUDE.md`,
`docs/product.md` and one plan. Split a long document into a folder of the same name
(`docs/architecture/`).

Each fact has one home. Progress, decisions and the handoff live **in the plan**, not in separate
`PROGRESS.md`, `HANDOFF.md` or `DECISIONS.md` files.

## Raw material and client material

- **Keep it raw.** Name files `YYYY-MM-DD-<what>.md` and don't edit them later.
- **What is agreed goes into `product.md` or `architecture.md`.** Those are the truth; raw files
  are the history. Where they disagree, the agreed document wins.
- **Commit client files only if everyone with access to the repo may read them.** Contracts,
  prices and contact details go in `docs/private/` (add it to `.gitignore`). Never in a public
  repo.
- **Large files** (recordings, big PDFs, design files) stay out of git; commit a short summary.
- **An agent only sees committed files during a run.** Anything it needs must be in a committed
  document.
- **What an agent reads is sent to the model provider.** If a client agreement forbids that,
  keep the file out of the repo and write your own summary of what may be shared.

## Plan file

```markdown
# Plan: <topic>

**Goal:** <one or two sentences>.
**Docs:** docs/product.md, docs/architecture.md, docs/research/<file>.md

## Progress

| ID | Phase | Status | PR | Notes |
|----|-------|--------|----|-------|
| P1 | <title> | not started | | |

## Open questions

| # | Question | Recommendation | Needed by |
|---|----------|----------------|-----------|

## Decisions

| Date | Decision | Why |
|------|----------|-----|

## Handoff

<Where things stand, what was not verified, what is next. Replaced after each phase.>

## Phases

### P1 — <title>

**Goal:** <one sentence>.
**Scope:**
- <what will exist afterwards>

**Out of scope:** <what not to touch>.
**Depends on:** <phase IDs, or nothing>.
**Done when:**
- <checkable: a command, a number, a behaviour>

**Manual checks:** <only a person can do these>.
```

Rules:

- **One phase is one run and one PR.** If you want to review two things separately, make two
  phases. `orch` splits a phase into steps itself; don't write them.
- **IDs never change** once the plan is committed. A new phase gets a new ID (`P3a`).
- **Status** is one of: `not started`, `in progress`, `in review`, `done`, `parked`.
- **An open question moves to Decisions** once answered. A phase with an unanswered question
  doesn't start.
- **The handoff stays short.** Results and numbers belong in the PR; git keeps the history.

## How `orch` would use it

1. You collect the inputs: product, architecture, research, notes from chats with an AI.
2. `orch plan new <topic> --doc <file> …` drafts the plan file, with open questions and
   recommendations.
3. You answer the questions, edit the phases (in chat if you like) and commit.
4. `orch plan check <plan>` confirms the format.
5. `orch run --plan <plan> --phase P1`: the planner gets that phase, the plan's decisions and
   handoff, and the documents under **Docs**. At the end `orch` updates Progress, Decisions and
   Handoff in the same PR.

## Existing projects

Nothing needs moving. Current documents work as inputs under any name (`--doc` or **Docs**).
Only new plans follow the format above.

| You have now | In the standard |
|---|---|
| Brief, proposal, feature list, master document | `docs/product.md` |
| Specification or research plan written up front | `docs/research/`, or the source of `docs/product.md` |
| Client requirements as received | `docs/client/` |
| Engineering rules, development guidelines | `docs/rules.md` |
| Separate progress, handoff and decision files | the plan's own sections |

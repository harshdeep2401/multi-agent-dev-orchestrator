# Engineering Standards

> Copy into a new repo as `docs/engineering-standards.md` (or `docs/05-development-guidelines.md`)
> and point to it from the project `CLAUDE.md` (the kit one already does). It is **timeless**: it says how we work, not what is
> done. Delete sections that don't apply; replace `<…>` with the project's names. The rules are
> stack-neutral.

---

## 1. Git and commits

- `main` is always releasable. Short-lived branches, one focused change per PR, squash-merge.
- Branches: `<type>/<short-kebab-summary>`. Commits: Conventional Commits,
  `<type>(<scope>): <imperative summary>` (≤ 72 chars, no period). Types: `feat fix chore docs
  refactor test perf build ci`. Breaking: `!` plus a `BREAKING CHANGE:` footer.
- Atomic commits: never mix a refactor, a formatting sweep or a dependency bump with a feature.
- PR description: what, why, how it was tested. CI green before merge.
- No AI attribution anywhere in git history or PRs (no `Co-Authored-By: Claude`, no "Generated
  with …" lines). The human committing owns the change.
- Never commit `node_modules`, venvs, build output, `.env`, OS junk. Commit lockfiles.

## 2. Code style

- **Tools are the source of truth**, one config per repo, run in CI with **zero warnings**:
  - TS/JS: Prettier (pick once: e.g. single quotes, no semicolons, width 100, LF) + ESLint flat config
    (typescript-eslint; React hooks rules in UIs). Beyond defaults reject: un-awaited promises (`void`
    a deliberate fire-and-forget), `any`, `==`, value imports used only as types, `console` in server
    code.
  - TypeScript `strict` + `noUnusedLocals`, `noUnusedParameters`, `noFallthroughCasesInSwitch`,
    `noImplicitOverride`, `noImplicitReturns`. Unused-on-purpose parameters start with `_`.
  - Python: Ruff (lint + format) and mypy strict on app code.
- **One command runs everything CI runs:** `npm run check` (typecheck, lint, format check, tests),
  `uv run python scripts/check.py` for Python. Plus `lint:fix` / `format` helpers.
- A disabled rule needs a reason written next to it.
- `.gitattributes`: `* text=auto eol=lf`. Import casing matches the file on disk exactly (Linux CI is
  case-sensitive).
- No hard-coded hosts/URLs/colours/magic thresholds: config, design tokens, or named constants with a
  comment saying how the value was chosen.
- No dead code: delete obsolete files and switched-off features rather than leaving them.
- Match the surrounding code's naming and patterns.

## 3. Validation at every boundary

- **Validate everything that crosses a boundary** with a schema library (Zod in TS, Pydantic in
  Python): env config, request params/query/body, responses the client depends on, third-party
  output, files read from disk, JSON columns read from the database.
- Shapes shared between languages live as **JSON Schema contracts** in one folder; TS types are
  **generated** from them, never hand-written, and the check fails if they are stale.
- **Env config is read in one module** that declares every variable with a schema (types, defaults,
  production-only rules) and refuses to start with a message naming the bad value. No stray
  `process.env.X`. Every new variable goes into `.env.example` in the same change. Production refuses
  weak secrets and dev-only drivers.

## 4. Errors

- Server code **throws typed errors** (`BadRequestError`, `NotFoundError`, `ConflictError`, …) from one
  `errors/` folder; **one error handler** turns them into `{ message, code, details? }`. No
  `try/catch` just to send a 500; no ad-hoc `res.status(5xx)` in handlers. Library errors (validation,
  bad JSON, ORM not-found / unique) are mapped there too. Unknown errors are 500s whose real message
  shows only outside production.
- `message` is a sentence for the user; `code` is stable `UPPER_SNAKE_CASE` the client may branch on.
  Add a new code rather than reword a message the client depends on.
- **401 means "not signed in" only.** Someone else's resource answers **404**, so ids are never
  confirmed. Use shared helpers (`getOwnedX`) for ownership checks.
- UI: every failed user action shows a message (toast) built from the API error; form errors stay
  inline; a render-crash error boundary wraps all routes. Never fail silently, never only `console`.
- Slow work runs as a **job** (endpoint stores input, answers 202, a worker processes it, the client
  polls). Permanent failures are marked as such; other failures retry.

## 5. Logging, monitoring, security

- Structured logger (pino / JSON lines), never `console` in server code. Facts in the object, a short
  sentence as the message. One line per request (method, path, status, ms, user id); 4xx warn, 5xx
  error. Every response carries `X-Request-Id`, passed to downstream services and logged there too.
- **Never log secrets or personal data** (passwords, tokens, auth/cookie headers, bodies, emails).
  Redact by path as a safety net, but don't log them in the first place.
- Error tracking (e.g. Sentry) is **off unless a DSN is set**, so dev and tests need no account.
  Report 5xx and unexpected failures, never 4xx. Scrub reports: user is an id only.
- Audit log for security events (sign-in, failed sign-in, password reset, account deletion, role
  change) with ids only, a retention period, and never failing the request.
- Security baseline: security headers (helmet), CORS allow-list, rate limits (global, failed sign-ins,
  mail-sending, expensive endpoints) answering 429 with `Retry-After`, upload type allow-lists + size
  limits + magic-byte sniffing, body size caps, `npm audit` in CI.
- Auth: session in an **httpOnly, Secure, SameSite cookie** (never `localStorage`), revocable tokens,
  CSRF via SameSite + Origin check. Email/reset tokens random, single use, stored hashed, expiring.
  Same answer and timing for unknown emails. bcrypt/argon2 passwords.
- Uploaded files are private: store a stable reference, hand out short-lived signed links on read,
  never store a signed link.
- If a secret is ever committed, **rotate it**; deleting the commit is not enough.

## 6. Testing

- **Every feature ships with tests**: at least one happy path and one failure path. Don't claim
  something is tested if it isn't: say what is covered and what is not.
- **Layers:**
  - *Unit* next to the code (`*.test.ts`): no DB, network or `.env`; mock the DB module, stub fetch.
  - *Integration*: the real app in-process over HTTP (Supertest) against a **separate test database**.
    The test config **refuses to run if the test URL is the main database's host**; integration tests
    skip when no test DB is configured. Every test starts from empty tables. For each route cover:
    happy path, validation 400, auth 401, ownership 404, conflicts 409.
  - *UI components*: React Testing Library, find things as a user does (`getByRole`, labels, text),
    act with `userEvent`; fake the API with MSW and fail on any unfaked request.
  - *End-to-end*: Playwright journeys (sign up → core flow → save → reload) against the test DB, on
    their own ports so the dev server keeps running. Set up state and check outcomes through the API,
    not pixels. Throwaway users (`e2e-*@example.test`) deleted after the run.
  - Visual output that matters (canvas/3D): one fixed scene, committed screenshot baselines with a
    small tolerance, updated on purpose and shown for review.
- **Coverage floors** in the test config, enforced in CI. Raise them as coverage grows, **never lower
  them to pass**. Compare at two decimals (whole numbers can round a miss into a pass).
- Optional external services (Redis, object storage) have real contract tests that run only when a
  test instance is configured; the coverage floor must pass without them using fakes.
- Keep logic pure and testable: canvases, WebGL and UI frameworks don't run in jsdom, so put the logic
  in pure modules with tests and keep the rendering thin.
- ML/heuristic quality is **measured, not eyeballed**: a committed baseline, tune on a validation
  split, report on a test split, before/after numbers for every change. A rule that doesn't improve
  the numbers is deleted, not left switched off.

## 7. Database and migrations

- Schema changes only through migrations; never hand-edit a live database.
- Never edit or delete an applied migration: fix forward.
- Create migrations against a disposable database (a test branch), never main. A check script proves
  the migrations folder rebuilds exactly the current schema; CI runs it.
- Applying to a real database uses the deploy command only (applies new migrations, never resets),
  after the owner's yes.
- With a connection pooler (e.g. Neon `-pooler`), run migration commands against the **direct** host:
  session settings leak onto pooled connections.
- Data migrations: a script with a **dry run by default** that reports counts and notes, `--apply` to
  write, idempotent on re-run.
- Keep legacy columns/tables read-only until the owner decides to drop them (dropping deletes data).

## 8. Dependencies and environment

- Add dependencies deliberately (prefer stdlib/existing tools), justify them, remove unused ones.
  Dependency bumps in their own `chore(deps)` change.
- Python: `uv` (`pyproject.toml` + `uv.lock` + `.python-version`, `uv sync --frozen` in CI), never a
  hand-kept `requirements.txt`.
- Cross-platform: npm scripts shell-neutral (npm uses `cmd.exe` on Windows); pin a Node version; never
  copy `node_modules`/venvs between machines. Secrets and large binaries (model weights) travel by
  hand, documented in the README, never git.
- After changing a generated client (ORM, types), verify the generated output actually updated: a
  running dev server can lock files and leave it stale without an error.

## 9. Where things live

- **Foundational docs** (`docs/01…`) describe product, architecture, deployment, process: timeless.
  **Plans / status reports** hold progress. Update the relevant doc in the same change as the code.
- Layer the code; keep entry files (pages, controllers) thin:
  - pure logic (no framework, no I/O, no clocks/randomness: pass ids and time in) with its tests;
  - state/behaviour (hooks, services), one concern each;
  - rendering/transport (components, routes).
- One source of truth for core data: derived things (summaries, conflicts, views) are computed, never
  stored. All changes to core data go through one command/rules function with tests, so every view
  obeys the same rules.
- New behaviour goes into the layer it belongs to, not back into the page.

## 10. Definition of done

- All checks green (`check`, build, e2e, migration check if the schema changed), reported with numbers.
- New behaviour has tests at the right level.
- Docs, `.env.example` and contracts README updated where relevant; plan Progress table updated.
- A short report: what changed, what was verified and what was not, files to commit, decisions needed.

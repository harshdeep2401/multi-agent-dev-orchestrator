"""The plan file: ``claude-kit/doc-structure.md``'s format, parsed, checked and updated.

Pure text in, text out. Parsing collects every problem at once. Write-back edits only the
lines it must and leaves the rest of your file as it was.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath

from orch.config import ConfigError

STATUSES = ("not started", "in progress", "in review", "done", "parked")
# A phase in one of these has its code: phases depending on it may run.
FINISHED = ("done", "in review")

SECTIONS = ("Progress", "Open questions", "Decisions", "Handoff", "Phases")
PROGRESS_COLUMNS = ("ID", "Phase", "Status", "PR", "Notes")
QUESTION_COLUMNS = ("#", "Question", "Recommendation", "Needed by")
DECISION_COLUMNS = ("Date", "Decision", "Why")
REQUIRED_PHASE_FIELDS = ("Goal", "Scope", "Done when")

_ID = r"[A-Z]\d+[a-z]?"
# Any dash an editor may type after the ID.
_PHASE_HEADING = re.compile(rf"###\s+({_ID})\s*(?:—|–|-|:)\s*(\S.*)")  # noqa: RUF001
_FIELD = re.compile(r"\*\*([^*:]+):\*\*\s*(.*)")
_CELL_BREAK = re.compile(r"(?<!\\)\|")
_NOTHING = ("", "nothing", "none", "-", "—")


class PlanFileError(ConfigError):
    """The plan file doesn't follow the format. ``problems`` lists every one."""

    def __init__(self, source: str, problems: Sequence[str]) -> None:
        self.problems = list(problems)
        lines = [f"{source}: {len(self.problems)} problem(s) with the plan format"]
        super().__init__("\n".join([*lines, *(f"  - {p}" for p in self.problems)]))


@dataclass(frozen=True)
class PlanPhase:
    id: str
    title: str
    status: str
    depends_on: tuple[str, ...]
    # The whole `### …` section, as written.
    text: str
    manual_checks: str


@dataclass(frozen=True)
class Question:
    question: str
    recommendation: str
    needed_by: tuple[str, ...]


@dataclass(frozen=True)
class PlanFile:
    topic: str
    goal: str
    docs: tuple[str, ...]
    phases: dict[str, PlanPhase]
    questions: tuple[Question, ...]
    # The Decisions table's rows (date, decision, why).
    decisions: tuple[tuple[str, ...], ...]
    handoff: str

    def phase(self, phase_id: str) -> PlanPhase:
        """``P2`` or ``2``, any letter case. Raises ConfigError naming the phases there are."""
        wanted = phase_id.strip().upper()
        if wanted.isdigit():
            wanted = f"P{wanted}"
        for key, phase in self.phases.items():
            if key.upper() == wanted:
                return phase
        known = ", ".join(self.phases)
        raise ConfigError(f"the plan has no phase {phase_id!r}; it has {known}")

    def blockers(self, phase: PlanPhase) -> list[str]:
        """Why ``phase`` shouldn't be run now; [] when it can."""
        found = []
        if phase.status in FINISHED or phase.status == "parked":
            found.append(f"{phase.id} is marked {phase.status!r} in the Progress table")
        for other in phase.depends_on:
            status = self.phases[other].status
            if status not in FINISHED:
                found.append(f"{phase.id} depends on {other}, which is {status!r}")
        for question in self.questions:
            if phase.id in question.needed_by:
                found.append(f"open question for {phase.id}: {question.question}")
        return found


# ------------------------------------------------------------------ markdown


def _outside_fences(lines: Sequence[str]) -> Iterator[tuple[int, str]]:
    """(index, line) for every line that isn't part of a fenced code block."""
    fence = ""
    for index, raw in enumerate(lines):
        line = raw.rstrip("\r")
        marker = line.lstrip()[:3]
        if fence:
            if marker == fence:
                fence = ""
        elif marker in ("```", "~~~"):
            fence = marker
        else:
            yield index, line


def _sections(lines: Sequence[str]) -> dict[str, list[tuple[int, int]]]:
    """`## Name` -> the (first body line, end) of each section with that name."""
    heads = [(i, line[3:].strip()) for i, line in _outside_fences(lines) if line.startswith("## ")]
    found: dict[str, list[tuple[int, int]]] = {}
    for n, (start, name) in enumerate(heads):
        end = heads[n + 1][0] if n + 1 < len(heads) else len(lines)
        found.setdefault(name.lower(), []).append((start + 1, end))
    return found


def _cells(line: str) -> list[str]:
    """A table row's raw cells; ``\\|`` stays inside its cell."""
    row = line.strip()[1:]
    if row.endswith("|") and not row.endswith("\\|"):
        row = row[:-1]
    return _CELL_BREAK.split(row)


def _table_lines(lines: Sequence[str], span: tuple[int, int]) -> list[tuple[int, str]]:
    start, end = span
    return [
        (i, line)
        for i, line in _outside_fences(lines)
        if start <= i < end and line.lstrip().startswith("|")
    ]


def _table(
    lines: Sequence[str],
    span: tuple[int, int],
    name: str,
    columns: tuple[str, ...],
    problems: list[str],
) -> list[tuple[int, tuple[str, ...]]]:
    """(line index, cells) for every filled row of the section's one table."""
    shown = " | ".join(columns)
    rows = _table_lines(lines, span)
    if len(rows) < 2:
        problems.append(f"{name}: needs a table with the columns {shown}")
        return []
    if rows[-1][0] - rows[0][0] != len(rows) - 1:
        # A gap would silently drop the rows after it.
        problems.append(f"{name}: the table is split in two; remove the lines between its rows")
        return []
    header = tuple(c.strip() for c in _cells(rows[0][1]))
    if tuple(c.lower() for c in header) != tuple(c.lower() for c in columns):
        problems.append(f"{name}: the columns must be {shown}")
        return []
    if not all(re.fullmatch(r"\s*:?-+:?\s*", c) for c in _cells(rows[1][1])):
        problems.append(f"{name}: the line under the column names must be |---|---|")
        return []
    found = []
    for index, line in rows[2:]:
        cells = tuple(c.strip().replace("\\|", "|") for c in _cells(line))
        if not any(cells):
            continue
        if len(cells) != len(columns):
            problems.append(
                f"{name}, line {index + 1}: {len(cells)} cells, expected {len(columns)} "
                "(write a | inside a cell as \\|)"
            )
            continue
        found.append((index, cells))
    return found


def _fields(lines: Sequence[str]) -> dict[str, str]:
    """`**Name:** value` blocks; a value runs on until the next one."""
    found: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in lines:
        match = _FIELD.match(line.rstrip("\r"))
        if match:
            current = found.setdefault(match[1].strip().lower(), [])
            current.append(match[2])
        elif current is not None:
            current.append(line.rstrip("\r"))
    return {name: "\n".join(value).strip() for name, value in found.items()}


def _id_list(value: str) -> list[str]:
    value = value.strip().rstrip(".")
    if value.lower() in _NOTHING:
        return []
    return [part.strip() for part in re.split(r",|\band\b", value) if part.strip()]


# ------------------------------------------------------------------- parsing


def parse_plan(text: str, source: str = "plan") -> PlanFile:
    """Raises PlanFileError with everything that is wrong."""
    lines = text.removeprefix("\ufeff").split("\n")
    problems: list[str] = []
    visible = list(_outside_fences(lines))

    topic = next((t[len("# Plan:") :].strip() for _, t in visible if t.startswith("# Plan:")), "")
    if not topic:
        problems.append("the first heading must be `# Plan: <topic>`")
    head_end = next((i for i, line in visible if line.startswith("## ")), len(lines))
    head = _head_fields(lines[:head_end])
    if not head.get("goal"):
        problems.append("`**Goal:**` is missing above the first section")
    docs = _docs(head.get("docs", ""), problems)

    spans = _sections(lines)
    for name in SECTIONS:
        count = len(spans.get(name.lower(), []))
        if count != 1:
            problems.append(
                f"section `## {name}` is missing" if not count else f"two `## {name}` sections"
            )
    if problems and any(len(spans.get(n.lower(), [])) != 1 for n in SECTIONS):
        raise PlanFileError(source, problems)

    def span(name: str) -> tuple[int, int]:
        return spans[name.lower()][0]

    progress = _table(lines, span("Progress"), "Progress", PROGRESS_COLUMNS, problems)
    open_rows = _table(lines, span("Open questions"), "Open questions", QUESTION_COLUMNS, problems)
    decisions = _table(lines, span("Decisions"), "Decisions", DECISION_COLUMNS, problems)
    sections = _phase_sections(lines, span("Phases"), problems)

    statuses: dict[str, str] = {}
    for _, cells in progress:
        phase_id, status = cells[0], cells[2].lower()
        if phase_id in statuses:
            problems.append(f"Progress: {phase_id} is listed twice")
        if status not in STATUSES:
            problems.append(
                f"Progress: {phase_id} has status {cells[2]!r}; use one of {', '.join(STATUSES)}"
            )
        statuses[phase_id] = status
    for phase_id in statuses:
        if phase_id not in sections:
            problems.append(f"Progress lists {phase_id}, but there is no `### {phase_id} — …`")

    phases: dict[str, PlanPhase] = {}
    for phase_id, (title, body) in sections.items():
        if phase_id not in statuses:
            problems.append(f"{phase_id} has no row in the Progress table")
        fields = _fields(body[1:])
        for name in REQUIRED_PHASE_FIELDS:
            if not fields.get(name.lower()):
                problems.append(f"{phase_id}: `**{name}:**` is missing or empty")
        # The first paragraph only: prose may follow the list.
        depends = _id_list(fields.get("depends on", "").split("\n\n")[0])
        for other in depends:
            if other not in sections or other == phase_id:
                problems.append(f"{phase_id}: depends on {other!r}, which is not another phase")
        phases[phase_id] = PlanPhase(
            id=phase_id,
            title=title,
            status=statuses.get(phase_id, ""),
            depends_on=tuple(d for d in depends if d in sections and d != phase_id),
            text="\n".join(line.rstrip("\r") for line in body).strip(),
            manual_checks=fields.get("manual checks", ""),
        )
    if not sections:
        problems.append("Phases: there is no `### P1 — <title>` section")
    problems += _cycles(phases)

    questions = []
    for _, cells in open_rows:
        needed = _id_list(cells[3])
        if not needed or any(n not in sections for n in needed):
            problems.append(
                f"Open questions: `Needed by` of {cells[1]!r} must name phases, got {cells[3]!r}"
            )
        questions.append(Question(cells[1], cells[2], tuple(needed)))

    if problems:
        raise PlanFileError(source, problems)
    start, end = span("Handoff")
    return PlanFile(
        topic=topic,
        goal=head["goal"],
        docs=docs,
        phases=phases,
        questions=tuple(questions),
        decisions=tuple(cells for _, cells in decisions),
        handoff="\n".join(line.rstrip("\r") for line in lines[start:end]).strip(),
    )


def _head_fields(lines: Sequence[str]) -> dict[str, str]:
    """Like ``_fields``, but a blank line ends a value (free text may follow)."""
    found: dict[str, str] = {}
    name = ""
    for raw in lines:
        line = raw.rstrip("\r")
        match = _FIELD.match(line)
        if match:
            name = match[1].strip().lower()
            found[name] = match[2].strip()
        elif not line.strip() or line.startswith("#"):
            name = ""
        elif name:
            found[name] = f"{found[name]} {line.strip()}".strip()
    return found


def _docs(value: str, problems: list[str]) -> tuple[str, ...]:
    value = value.strip().rstrip(".")
    if value.lower() in _NOTHING:
        return ()
    paths = []
    for part in value.split(","):
        path = part.strip().strip("`").strip()
        if not path:
            continue
        posix = PurePosixPath(path.replace("\\", "/"))
        if posix.is_absolute() or PureWindowsPath(path).drive or ".." in posix.parts:
            problems.append(f"Docs: {path!r} must be a path inside the repo")
        paths.append(posix.as_posix())
    return tuple(paths)


def _phase_sections(
    lines: Sequence[str], span: tuple[int, int], problems: list[str]
) -> dict[str, tuple[str, list[str]]]:
    """Phase ID -> (title, its lines including the heading)."""
    start, end = span
    heads: list[tuple[int, str, str]] = []
    for index, line in _outside_fences(lines):
        if start <= index < end and line.startswith("### "):
            match = _PHASE_HEADING.fullmatch(line.strip())
            if match:
                heads.append((index, match[1], match[2].strip()))
            else:
                problems.append(f"Phases, line {index + 1}: expected `### P1 — <title>`")
    found: dict[str, tuple[str, list[str]]] = {}
    for n, (index, phase_id, title) in enumerate(heads):
        stop = heads[n + 1][0] if n + 1 < len(heads) else end
        if phase_id in found:
            problems.append(f"Phases: {phase_id} appears twice")
        found[phase_id] = (title, list(lines[index:stop]))
    return found


def _cycles(phases: dict[str, PlanPhase]) -> list[str]:
    done: set[str] = set()
    while True:
        ready = [p.id for p in phases.values() if p.id not in done and set(p.depends_on) <= done]
        if not ready:
            break
        done.update(ready)
    stuck = [p for p in phases if p not in done]
    return [f"Phases: {', '.join(stuck)} depend on each other in a circle"] if stuck else []


# ---------------------------------------------------------------- write-back


def cell(text: str) -> str:
    """``text`` as one table cell."""
    return " ".join(text.split()).replace("|", "\\|")


def record_phase_done(
    text: str,
    phase_id: str,
    handoff: Sequence[str],
    decisions: Sequence[tuple[str, str, str]] = (),
    status: str = "done",
) -> str:
    """The plan with ``phase_id`` marked ``status``, ``decisions`` added and the handoff replaced.

    Raises PlanFileError if the plan doesn't parse, before or after.
    """
    parse_plan(text)
    lines = text.split("\n")
    # Every inserted or rewritten line ends the way the file's lines do.
    cr = "\r" if "\r\n" in text else ""

    def span(name: str) -> tuple[int, int]:
        return _sections(lines)[name.lower()][0]

    for index, line in _table_lines(lines, span("Progress"))[2:]:
        cells = _cells(line)
        if cells and cells[0].strip() == phase_id:
            cells[2] = f" {status} "
            lines[index] = f"|{'|'.join(cells)}|{cr}"

    if decisions:
        rows = [f"| {' | '.join(cell(v) for v in row)} |{cr}" for row in decisions]
        after = _table_lines(lines, span("Decisions"))[-1][0] + 1
        lines[after:after] = rows

    start, end = span("Handoff")
    body = [f"{line}{cr}" for line in ["", *handoff, ""]]
    lines[start:end] = body
    updated = "\n".join(lines)
    parse_plan(updated)
    return updated

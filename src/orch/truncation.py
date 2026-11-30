"""Shrink long command output before it is sent to a model.

Keeps what a model needs to fix a failure: the start (which command, config), every line that
looks like a failure with a little context, and the tail (summary, final error). Everything
else is replaced by "[... N lines omitted ...]" markers.
"""

from __future__ import annotations

import re

DEFAULT_MAX_CHARS = 12_000
MAX_LINE_CHARS = 400  # minified bundles and base64 blobs produce absurd single lines
CONTEXT_BEFORE = 2
CONTEXT_AFTER = 4

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)")

FAILURE_PATTERN = re.compile(
    r"\b(error|errors|fail|failed|failing|failure|fatal|exception|traceback|panic|"
    r"assert\w*|expected|unexpected|cannot|could not|undefined|segmentation fault|"
    r"not ok|E\d{3,4}|TS\d{4})\b"
    r"|\u2717|\u2716|\u00d7|ERR!|FAIL\b|^E\s{2,}",  # check marks used by test reporters
    re.IGNORECASE,
)


def clean(text: str) -> str:
    """Strip ANSI colours, resolve carriage-return progress bars, normalise newlines."""
    text = _ANSI.sub("", text).replace("\r\n", "\n")
    lines = [line.rsplit("\r", 1)[-1] for line in text.split("\n")]
    return "\n".join(lines)


def _clip(line: str) -> str:
    if len(line) <= MAX_LINE_CHARS:
        return line
    return line[:MAX_LINE_CHARS] + f" [... {len(line) - MAX_LINE_CHARS} chars cut]"


def truncate_output(text: str, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """Return ``text`` cleaned and, if needed, cut down to about ``max_chars`` characters."""
    text = clean(text)
    if len(text) <= max_chars:
        return text

    lines = [_clip(line) for line in text.split("\n")]
    budget = int(max_chars * 0.9)  # the rest is for omission markers
    head_budget = int(budget * 0.15)
    tail_budget = int(budget * 0.40)
    keep: set[int] = set()

    def take(indices: range | list[int], limit: int) -> int:
        used = 0
        for i in indices:
            if i in keep:
                continue
            cost = len(lines[i]) + 1
            if used + cost > limit:
                break
            keep.add(i)
            used += cost
        return used

    used = take(range(len(lines)), head_budget)
    used += take(range(len(lines) - 1, -1, -1), tail_budget)

    remaining = budget - used
    for i, line in enumerate(lines):
        if remaining <= 0:
            break
        if i in keep or not FAILURE_PATTERN.search(line):
            continue
        window = list(range(max(0, i - CONTEXT_BEFORE), min(len(lines), i + CONTEXT_AFTER + 1)))
        remaining -= take(window, remaining)

    out: list[str] = []
    skipped = 0
    for i, line in enumerate(lines):
        if i in keep:
            if skipped:
                out.append(f"[... {skipped} lines omitted ...]")
                skipped = 0
            out.append(line)
        else:
            skipped += 1
    if skipped:
        out.append(f"[... {skipped} lines omitted ...]")
    result = "\n".join(out)
    if len(result) > max_chars:  # many tiny gaps: markers overflowed the reserve
        half = max_chars // 2 - 20
        result = result[:half] + "\n[... cut ...]\n" + result[-half:]
    return result

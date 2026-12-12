"""Glob matching for ``protected_paths``.

Semantics (deliberately small and predictable):

- Patterns are matched against repo-relative POSIX paths and are anchored at the repo root:
  ``AGENTS.md`` matches only the root file, ``*.md`` only root-level Markdown files.
- ``*`` and ``?`` never cross a ``/``.
- ``**`` as a whole segment matches any number of directories (including none):
  ``**/auth/**`` matches ``auth/x.py`` and ``src/api/auth/x.py``.
- A trailing ``/`` means "everything under this directory": ``build/`` == ``build/**``.
- Every other character is literal.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from functools import lru_cache


def normalize(path: str) -> str:
    path = path.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def _translate_segment(segment: str) -> str:
    out = []
    for ch in segment:
        if ch == "*":
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(ch))
    return "".join(out)


@lru_cache(maxsize=512)
def _compile(pattern: str, flags: int = 0) -> re.Pattern[str]:
    pattern = normalize(pattern)
    if pattern.endswith("/"):
        pattern += "**"
    segments = pattern.split("/")
    parts: list[str] = []
    for index, segment in enumerate(segments):
        last = index == len(segments) - 1
        if segment == "**":
            parts.append(".*" if last else "(?:[^/]+/)*")
        else:
            parts.append(_translate_segment(segment) + ("" if last else "/"))
    return re.compile("".join(parts), flags)


def glob_match(pattern: str, path: str, *, ignore_case: bool = False) -> bool:
    flags = re.IGNORECASE if ignore_case else 0
    return _compile(pattern, flags).fullmatch(normalize(path)) is not None


def protected_hits(paths: Iterable[str], patterns: Iterable[str]) -> dict[str, str]:
    """Map each path that matches a protected pattern to the first pattern it matched.

    Ignores case: on Windows and macOS ``agents.md`` and ``AGENTS.md`` are the same file.
    """
    pattern_list = list(patterns)
    hits: dict[str, str] = {}
    for path in paths:
        for pattern in pattern_list:
            if glob_match(pattern, path, ignore_case=True):
                hits[normalize(path)] = pattern
                break
    return hits

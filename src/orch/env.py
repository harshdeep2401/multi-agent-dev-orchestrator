"""Read secrets from the process environment and the target repo's ``.env``.

Values from ``.env`` are kept in this object only; they are never copied into
``os.environ``, so they do not leak into child processes (e.g. the target
repo's test commands) unless a caller passes them on deliberately.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values

DOTENV_FILENAME = ".env"

Source = Literal["environment", ".env"]


@dataclass(frozen=True)
class Env:
    environ: Mapping[str, str] = field(default_factory=dict)
    dotenv: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, repo_root: Path, environ: Mapping[str, str] | None = None) -> Env:
        path = repo_root / DOTENV_FILENAME
        values: dict[str, str] = {}
        if path.is_file():
            values = {k: v for k, v in dotenv_values(path).items() if v is not None}
        return cls(environ=dict(os.environ if environ is None else environ), dotenv=values)

    def get(self, name: str) -> str | None:
        """Process environment wins over .env. Empty values count as unset."""
        value = self.environ.get(name) or self.dotenv.get(name)
        return value or None

    def source(self, name: str) -> Source | None:
        if self.environ.get(name):
            return "environment"
        if self.dotenv.get(name):
            return ".env"
        return None

    def values_for(self, names: list[str] | set[str]) -> list[str]:
        """The set values of the given variables (for redaction)."""
        return [v for v in (self.get(n) for n in names) if v]

from __future__ import annotations

import pytest

from orch.paths import glob_match, normalize, protected_hits


@pytest.mark.parametrize(
    ("pattern", "path"),
    [
        ("AGENTS.md", "AGENTS.md"),
        ("orchestrator.yaml", "./orchestrator.yaml"),
        ("prisma/schema.prisma", "prisma/schema.prisma"),
        ("**/auth/**", "auth/login.ts"),
        ("**/auth/**", "src/api/auth/login.ts"),
        ("**/auth/**", "a/b/c/auth/d/e.py"),
        (".github/workflows/**", ".github/workflows/ci.yml"),
        (".github/workflows/**", ".github/workflows/nested/x.yml"),
        ("*.md", "README.md"),
        ("src/*.py", "src/app.py"),
        ("src/?.py", "src/a.py"),
        ("**/*.sql", "migrations/001.sql"),
        ("**/*.sql", "001.sql"),
        ("a/**/b", "a/b"),
        ("a/**/b", "a/x/y/b"),
        ("build/", "build/out/x.js"),
        ("**", "anything/at/all"),
        ("src\\secret\\**", "src/secret/key.pem"),
        ("**/auth/**", "src\\auth\\x.ts"),
    ],
)
def test_matches(pattern: str, path: str) -> None:
    assert glob_match(pattern, path)


@pytest.mark.parametrize(
    ("pattern", "path"),
    [
        ("AGENTS.md", "docs/AGENTS.md"),  # anchored at the repo root
        ("*.md", "docs/README.md"),  # * never crosses /
        ("src/*.py", "src/pkg/app.py"),
        ("src/?.py", "src/ab.py"),
        ("**/auth/**", "authors/x.py"),
        ("**/auth/**", "src/oauth/x.py"),
        ("**/auth/**", "auth"),  # a file named auth, not a directory
        (".github/workflows/**", ".github/dependabot.yml"),
        ("prisma/schema.prisma", "prisma/schema.prisma.bak"),
        ("a.b", "aXb"),  # dots are literal
        ("[abc].py", "a.py"),  # brackets are literal
        ("build/", "build"),
    ],
)
def test_does_not_match(pattern: str, path: str) -> None:
    assert not glob_match(pattern, path)


def test_normalize() -> None:
    assert normalize("./a\\b/c") == "a/b/c"
    assert normalize("/x") == "x"


def test_protected_hits_reports_first_matching_pattern() -> None:
    hits = protected_hits(
        ["src/auth/x.ts", "README.md", ".github/workflows/ci.yml", "orchestrator.yaml"],
        ["orchestrator.yaml", "**/auth/**", ".github/**", "**"],
    )
    assert hits == {
        "src/auth/x.ts": "**/auth/**",
        "README.md": "**",
        ".github/workflows/ci.yml": ".github/**",
        "orchestrator.yaml": "orchestrator.yaml",
    }


def test_protected_hits_empty() -> None:
    assert protected_hits(["a.py"], []) == {}
    assert protected_hits([], ["**"]) == {}

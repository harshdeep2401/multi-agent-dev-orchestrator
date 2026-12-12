"""Logging helpers. Everything written to the console or to run logs goes through ``redact``."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

REDACTED = "***REDACTED***"

# Shapes of common credentials, redacted even when we don't know the exact value.
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"),  # Anthropic
    re.compile(r"sk-(?:proj-|svcacct-)?[A-Za-z0-9_\-]{16,}"),  # OpenAI
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),  # GitHub tokens
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_\-]{30,}\b"),  # Telegram bot token
    re.compile(r"https://(?:\w+\.)?discord(?:app)?\.com/api/webhooks/\S+"),
)

# Very short values would cause false-positive redaction all over the output.
_MIN_SECRET_LEN = 6


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    """Replace known secret values and credential-shaped strings with a placeholder."""
    # Longest first so a secret that contains another is fully replaced.
    for secret in sorted({s for s in secrets if len(s) >= _MIN_SECRET_LEN}, key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text


def redact_file(path: Path, secrets: Iterable[str] = ()) -> None:
    """Mask secrets in a file in place. Bytes that aren't UTF-8 are kept as they are."""
    original = path.read_bytes().decode("utf-8", errors="surrogateescape")
    masked = redact(original, secrets)
    if masked != original:
        path.write_bytes(masked.encode("utf-8", errors="surrogateescape"))

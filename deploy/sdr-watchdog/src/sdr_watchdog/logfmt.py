"""logfmt journal lines: ``event=<name> key=value ...``, one line per event, flushed."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TextIO

FieldValue = str | int | float | bool | None

STDERR_EXCERPT_MAX = 200


def excerpt(text: str, limit: int = STDERR_EXCERPT_MAX) -> str:
    """Collapse whitespace and truncate ``text`` to at most ``limit`` characters."""
    collapsed = " ".join(text.split())
    return collapsed[:limit]


def _render(value: FieldValue) -> str:
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return f"{value:.1f}"
    return str(value)


def _quote(text: str) -> str:
    needs = (
        text == "" or any(ch in text for ch in ' "=\\') or any(not ch.isprintable() for ch in text)
    )
    if not needs:
        return text
    escaped = (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    escaped = "".join(ch if ch.isprintable() else f"\\x{ord(ch):02x}" for ch in escaped)
    return f'"{escaped}"'


def format_event(event: str, fields: Mapping[str, FieldValue]) -> str:
    parts = [f"event={_quote(event)}"]
    parts.extend(f"{key}={_quote(_render(value))}" for key, value in fields.items())
    return " ".join(parts)


class Logger:
    """Writes one logfmt line per event to ``stream`` and flushes it."""

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream

    def event(self, event: str, fields: Mapping[str, FieldValue] | None = None) -> None:
        self._stream.write(format_event(event, fields or {}) + "\n")
        self._stream.flush()

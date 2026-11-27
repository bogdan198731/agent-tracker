"""Deterministic blocker identity for retry circuit breakers.

Agents may describe the same failure with different timestamps, process ids, paths,
or line numbers.  Automatic retries need a stable identity so an unchanged external
condition cannot keep buying fresh model turns.  The normalized text and its digest
are execution evidence: they are persisted on the ticket and cleared only by a
successful gate or a human requeue.
"""

from __future__ import annotations

import hashlib
import re


_WINDOWS_ROOT = re.compile(r"(?i)\b[A-Z]:[/\\](?:[^\s:'\"<>|]+[/\\])+")
_ISO_TIME = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ][0-9:.+-]+Z?\b", re.I)
_CLOCK_TIME = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?\b")
_UUID = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.I)
_LONG_ID = re.compile(r"\b(?:[0-9a-f]{12,}|\d{6,})\b", re.I)
_PROCESS_ID = re.compile(r"\b(pid|process(?: id)?|processid)\s*[:=#]?\s*\d+\b", re.I)
_LINE_NUMBER = re.compile(r"(?i)(\.[a-z][a-z0-9]{0,9}):\d+(?::\d+)?\b")


def normalize(text: str | None) -> str:
    """Remove volatile diagnostics while retaining the actual failed condition."""
    value = (text or "").replace("\\", "/").lower()
    value = _WINDOWS_ROOT.sub("<workspace>/", value)
    value = _ISO_TIME.sub("<time>", value)
    value = _CLOCK_TIME.sub("<time>", value)
    value = _LINE_NUMBER.sub(r"\1:<line>", value)
    value = _PROCESS_ID.sub(r"\1 <id>", value)
    value = _UUID.sub("<id>", value)
    value = _LONG_ID.sub("<id>", value)
    return " ".join(value.split())[:8000]


def fingerprint(text: str | None) -> str:
    """A short, auditable identity for a deterministic failure or preflight block."""
    normalized = normalize(text)
    if not normalized:
        return ""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:20]


def repeated(execution: dict, kind: str, text: str | None) -> bool:
    """Whether this gate failed exactly as it did on the previous work attempt."""
    current = fingerprint(text)
    return bool(current and execution.get("last_blocker_kind") == kind
                and execution.get("last_blocker_fingerprint") == current)


def evidence(kind: str, text: str | None, *, repeated_blocker: bool = False) -> dict:
    """Execution-zone fields persisted with the state transition."""
    excerpt = (text or "").strip()[-5000:]
    return {
        "last_blocker_kind": kind,
        "last_blocker_fingerprint": fingerprint(text),
        "last_blocker_text": excerpt,
        "repeat_blocker": bool(repeated_blocker),
    }


def cleared() -> dict:
    return {
        "last_blocker_kind": None,
        "last_blocker_fingerprint": None,
        "last_blocker_text": None,
        "repeat_blocker": False,
        "nonrecoverable_blocker": False,
    }

"""Identifiers of the event register.

Two kinds. A record made from a source gets a *deterministic* identifier, so
processing the same revision of the same document twice writes the same rows
(the unique index then makes the second write a no-op). A record people refer
to gets a *permanent* identifier that is issued once and never reused: an
event keeps its ``event_uuid`` and its readable ``event_code`` through every
edit, merge and re-processing.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Optional
from uuid import uuid4

__all__ = [
    "assertion_id",
    "development_id",
    "event_code",
    "graph_key",
    "new_uuid",
    "obligation_instance_id",
    "project_code",
    "run_id",
]

_CODE = re.compile(r"[^A-Z0-9]")


def _digest(*parts: Any) -> str:
    return hashlib.sha256("|".join(str(part) for part in parts).encode("utf-8")).hexdigest()


def new_uuid() -> str:
    return uuid4().hex


def run_id(document_id: str, canonical_revision: int, extractor: str) -> str:
    """One run per revision of a document per extractor version."""
    return _digest("run.v1", document_id, canonical_revision, extractor)


def assertion_id(
    document_id: str,
    canonical_revision: int,
    extractor: str,
    page_number: int,
    start: int,
    end: int,
    kind: str,
    event_type: Optional[str] = None,
) -> str:
    """One assertion per place in one revision per extractor version."""
    return _digest(
        "asr.v1", document_id, canonical_revision, extractor, page_number, start, end, kind, event_type or "-"
    )


def development_id(event_uuid: str, source_assertion_id: str) -> str:
    """One development per statement per event: a statement is attached to an event at most once."""
    return _digest("dev.v1", event_uuid, source_assertion_id)


def obligation_instance_id(entry_id: str, trigger_development_id: str) -> str:
    """One occurrence of a provision entry per triggering development."""
    return _digest("obl.v1", entry_id, trigger_development_id)


def project_code(raw: Any, project_id: Any) -> str:
    """The project's code as it appears in an Event ID: capitals and digits, at most 16.

    Falls back to the start of the project identifier when the project has no
    usable code, so an Event ID can always be issued.
    """
    code = _CODE.sub("", str(raw or "").upper())[:16]
    if code:
        return code
    return (_CODE.sub("", str(project_id or "").upper())[:8]) or "PROJECT"


def event_code(code: str, sequence: int) -> str:
    if sequence < 1:
        raise ValueError("An Event ID number starts at 1")
    return f"EVT-{code}-{sequence:06d}"


def graph_key(organization_id: str, project_id: str, kind: str, record_id: str) -> str:
    """Key of a register record in the knowledge graph. Same form as the other layers."""
    return f"{organization_id}:{project_id}:{kind}:{record_id}"

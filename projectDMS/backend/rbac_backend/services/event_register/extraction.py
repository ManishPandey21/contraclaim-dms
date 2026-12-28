"""Where the statement extractor of Phase 2 plugs into a run.

The register does not read letters itself. An extractor, registered here
under its versioned name, turns the page-grounded facts of one revision of a
document into ``chronology_assertions`` through ``RegisterStore.record_assertion``.
A run names its extractor; when none is installed under that name the run
still places whatever statements are already on record for the revision, and
says so in its counts.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Dict, Mapping, Optional

__all__ = ["DEFAULT_EXTRACTOR", "Extractor", "extractor_for", "register_extractor"]

#: The name runs are queued under: the letter statement extractor of Phase 2.
DEFAULT_EXTRACTOR = "letter_statements@1"

#: ``await extractor(db, key, document, run)`` records the statements of the
#: run's revision and returns how many it recorded as new.
Extractor = Callable[[Any, Mapping[str, str], Mapping[str, Any], Mapping[str, Any]], Awaitable[int]]

_EXTRACTORS: Dict[str, Extractor] = {}


def register_extractor(name: str, extractor: Extractor) -> None:
    if not name or len(name) < 3:
        raise ValueError("An extractor is registered under its versioned name")
    _EXTRACTORS[name] = extractor


def extractor_for(name: str) -> Optional[Extractor]:
    return _EXTRACTORS.get(name)

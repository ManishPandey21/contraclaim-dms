"""Which projects the register works for.

Two settings decide it. ``EVENT_REGISTER_ENABLED`` is the switch for the whole
environment. ``EVENT_REGISTER_SCOPES`` names the projects: while it is empty no
document of any project is processed, and once it names projects only those
are processed and only those can be read. A pilot therefore touches the one
project it names and nothing else.
"""

from __future__ import annotations

from typing import Any, FrozenSet, Optional, Tuple

__all__ = ["listed_scopes", "processing_allowed", "reading_allowed"]

EVERY_PROJECT = "*"


def listed_scopes(raw: Any) -> Tuple[bool, FrozenSet[Tuple[str, str]]]:
    """``(every project, the listed (organisation, project) pairs)`` from the setting's text."""
    every = False
    pairs = set()
    for part in str(raw or "").split(","):
        item = part.strip()
        if not item:
            continue
        if item == EVERY_PROJECT:
            every = True
            continue
        organization_id, separator, project_id = item.partition(":")
        if separator and organization_id.strip() and project_id.strip():
            pairs.add((organization_id.strip(), project_id.strip()))
    return every, frozenset(pairs)


def _settings(settings: Optional[Any]) -> Any:
    if settings is not None:
        return settings
    from ...core.config import settings as live

    return live


def processing_allowed(organization_id: Any, project_id: Any, settings: Optional[Any] = None) -> bool:
    """Whether documents of this project may be processed into the register."""
    config = _settings(settings)
    if not getattr(config, "EVENT_REGISTER_ENABLED", False) or not organization_id or not project_id:
        return False
    every, pairs = listed_scopes(getattr(config, "EVENT_REGISTER_SCOPES", ""))
    return every or (str(organization_id), str(project_id)) in pairs


def reading_allowed(organization_id: Any, project_id: Any, settings: Optional[Any] = None) -> bool:
    """Whether this project's register may be read. An empty list restricts nothing: there is nothing to read."""
    config = _settings(settings)
    every, pairs = listed_scopes(getattr(config, "EVENT_REGISTER_SCOPES", ""))
    return every or not pairs or (str(organization_id), str(project_id)) in pairs

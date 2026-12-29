"""What an expert allocation may carry, and how its state is read.

An expert allocation ties one ContraClaim Staff account to one organisation, and
either one of its projects or the whole organisation. This module holds the
fixed vocabulary the allocation screen offers (service roles, the permissions
an allocation may name, a starting permission list per role) and the one reading
of an allocation's state that the listing shows.

Nothing here grants access. ``ScopeService`` alone decides whether an allocation
is live for a request; ``allocation_state`` describes a stored row to a person.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..core.permissions import CLIENT_DMS_PERMISSIONS, DRAFTING_PERMISSIONS
from ..initial_data.default_permissions import DEFAULT_PERMISSIONS
from ..models.rbac_monetization import AssignmentRole

#: Platform-wide administration is held through a role, never through an
#: allocation, and a wildcard would make one allocation mean "everything here".
NOT_ALLOCATABLE = frozenset({"*", "drafting.admin", "dms.admin"})

#: The permissions an allocation may name: the two domains in which
#: ``PolicyService`` consults an allocation at all.
ALLOCATABLE_PERMISSIONS: List[str] = [
    permission
    for permission in [*DRAFTING_PERMISSIONS, *CLIENT_DMS_PERMISSIONS]
    if permission not in NOT_ALLOCATABLE
]
_ALLOCATABLE = frozenset(ALLOCATABLE_PERMISSIONS)

#: The three permissions that sign a stage of a letter. Separation of duties is
#: enforced per letter by the approval chain; an allocation naming more than
#: one of them is reported so the administrator sees it.
STAGE_SIGNING_PERMISSIONS = (
    "drafting.draft.submit_for_review",
    "drafting.review.approve",
    "drafting.final.approve",
)

_VIEWING = ["dms.document.view", "dms.document.download"]

#: role value -> label, description and the permission list the screen starts
#: from. The list is a starting point the administrator edits; what is stored on
#: the allocation is the whole grant.
ROLE_PRESETS: Dict[str, Dict[str, Any]] = {
    AssignmentRole.DRAFTER.value: {
        "label": "Drafter",
        "description": "Prepares drafts and submits them for review.",
        "permissions": _VIEWING
        + [
            "drafting.request.create",
            "drafting.request.view",
            "drafting.request.accept",
            "drafting.draft.create",
            "drafting.draft.edit",
            "drafting.draft.submit_for_review",
            "drafting.skill.read",
        ],
    },
    AssignmentRole.REVIEWER.value: {
        "label": "Reviewer",
        "description": "Reviews a submitted draft and approves it or returns it.",
        "permissions": _VIEWING
        + [
            "drafting.request.view",
            "drafting.review.perform",
            "drafting.review.approve",
            "drafting.review.return_for_revision",
            "drafting.final.view",
        ],
    },
    AssignmentRole.SENIOR_REVIEWER.value: {
        "label": "Senior Reviewer",
        "description": "Reviews drafts as a senior reviewer.",
        "permissions": _VIEWING
        + [
            "drafting.request.view",
            "drafting.review.perform",
            "drafting.review.approve",
            "drafting.review.return_for_revision",
            "drafting.final.view",
        ],
    },
    AssignmentRole.APPROVER.value: {
        "label": "Approver",
        "description": "Gives the final approval of a reviewed letter.",
        "permissions": _VIEWING
        + [
            "drafting.request.view",
            "drafting.final.view",
            "drafting.final.approve",
        ],
    },
    AssignmentRole.CONTRACT_EXPERT.value: {
        "label": "Contract Expert",
        "description": "Advises on and prepares drafts; signs no stage.",
        "permissions": _VIEWING
        + [
            "dms.contract.clause.read",
            "drafting.request.view",
            "drafting.request.accept",
            "drafting.draft.create",
            "drafting.draft.edit",
            "drafting.skill.read",
            "drafting.final.view",
        ],
    },
    AssignmentRole.CONTRACT_MANAGER.value: {
        "label": "Contract Manager",
        "description": "Oversees the drafting work of a project; signs no stage.",
        "permissions": _VIEWING
        + [
            "dms.contract.clause.read",
            "drafting.request.create",
            "drafting.request.view",
            "drafting.final.view",
            "drafting.audit.view",
        ],
    },
    AssignmentRole.DRAFTING_MANAGER.value: {
        "label": "Drafting Manager",
        "description": "Assigns and follows drafting work; signs no stage.",
        "permissions": _VIEWING
        + [
            "drafting.request.create",
            "drafting.request.view",
            "drafting.request.accept",
            "drafting.request.assign",
            "drafting.final.view",
            "drafting.audit.view",
        ],
    },
}

_PERMISSION_LABELS: Dict[str, str] = {
    str(row.get("_id")): str(row.get("name") or row.get("_id")) for row in DEFAULT_PERMISSIONS
}

_GROUP_LABELS = {
    "drafting.request": "Drafting requests",
    "drafting.draft": "Drafting",
    "drafting.review": "Review",
    "drafting.final": "Final approval",
    "drafting.audit": "Drafting audit",
    "drafting.workflow": "Drafting workflow",
    "drafting.skill": "Drafting skills",
    "dms.document": "Documents",
    "dms.contract": "Contract documents",
}


def is_allocatable(permission: str) -> bool:
    return permission in _ALLOCATABLE


def permission_catalogue() -> List[Dict[str, str]]:
    """Every permission an allocation may name, with a label and a group."""
    rows: List[Dict[str, str]] = []
    for permission in ALLOCATABLE_PERMISSIONS:
        prefix = ".".join(permission.split(".")[:2])
        domain = "Drafting" if permission.startswith("drafting.") else "Client records"
        rows.append(
            {
                "name": permission,
                "label": _PERMISSION_LABELS.get(permission, permission),
                "group": _GROUP_LABELS.get(prefix, f"{domain}: other"),
            }
        )
    return rows


def role_catalogue() -> List[Dict[str, Any]]:
    return [
        {
            "value": value,
            "label": preset["label"],
            "description": preset["description"],
            "default_permissions": list(preset["permissions"]),
        }
        for value, preset in ROLE_PRESETS.items()
    ]


def stage_signing_conflict(permissions: List[str]) -> List[str]:
    """The stage-signing permissions in ``permissions`` when there is more than one."""
    held = [permission for permission in STAGE_SIGNING_PERMISSIONS if permission in set(permissions)]
    return held if len(held) > 1 else []


def as_utc_naive(value: Any) -> Optional[datetime]:
    """A stored date as the naive UTC ``datetime`` the access check compares.

    Returns ``None`` for anything that is not a ``datetime``: the access check
    matches dates only, so a date stored as text never admits anyone.
    """
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def allocation_state(row: Dict[str, Any], now: Optional[datetime] = None) -> str:
    """How a stored allocation stands right now, in the words the screen uses.

    ``active`` is the only state that gives access. It mirrors
    ``ScopeService.active_expert_allocations``: status ``active``, the present
    moment inside the dates, and no conflict-of-interest hold. ``held`` names a
    row that waits for that review; ``unreadable_dates`` names a row whose date
    was stored as text. The access check refuses both.
    """
    now = now or datetime.utcnow()
    status = str(row.get("status") or "").strip().lower()
    if status == "revoked":
        return "revoked"
    if status == "expired":
        return "expired"
    if status != "active":
        return "suspended"
    for field in ("start_date", "end_date"):
        if row.get(field) is not None and as_utc_naive(row.get(field)) is None:
            return "unreadable_dates"
    start, end = as_utc_naive(row.get("start_date")), as_utc_naive(row.get("end_date"))
    if end is not None and end < now:
        return "expired"
    if (row.get("conflict_review") or {}).get("state") == "held":
        return "held"
    if start is not None and start > now:
        return "scheduled"
    return "active"

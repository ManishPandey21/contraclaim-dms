"""The Event Lifecycle Engine.

Reads the developments of an event, the occurrences of contractual provisions
attached to it and its claim links, and says which steps in the life of the
event are on record. It stores nothing and decides nothing: a step is
"on record" because a document says so, and each step names the developments
it rests on.

Steps, in the order they are reported (an event need not pass through all, or
in this order):

``obligation_identified``  a provision entry has an occurrence for the event;
``event_occurred``         an occurrence or instruction is recorded;
``notice_given``           a notice is recorded;
``response_received``      a response is recorded;
``continuing_impact``      a continuing impact is recorded;
``potential_claim``        an early-warning assessment refers to the event
                           (counted only when the caller may see it);
``claim_submitted``        a claim submission is recorded or a claim is linked;
``assessment_made``        an attributed assessment is recorded;
``determination_issued``   a determination held as a decision document whose
                           source is verified and which is in force;
``determination_reported`` a party refers to a determination that is not held
                           as such a document;
``resolved``               a resolution is recorded.

The state of an obligation is computed the same way, from its dates:
``pending``, ``met``, ``met_late``, ``missed`` or ``not_determinable``. A
missed date is reported as a date that passed without a recorded response. It
is not a finding of breach or of a time bar; the most the register says is
"indicates potential breach", as an assessment.
"""

from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Mapping, Optional

from ...models.event_register import DevelopmentKind, RecordState, ReviewState, TimeUnit

__all__ = [
    "MET",
    "MET_LATE",
    "MISSED",
    "NOT_DETERMINABLE",
    "PENDING",
    "STEPS",
    "due_date",
    "event_lifecycle",
    "obligation_state",
    "provision_readable_for_reliance",
]

PENDING, MET, MET_LATE, MISSED, NOT_DETERMINABLE = "pending", "met", "met_late", "missed", "not_determinable"

STEPS = (
    "obligation_identified",
    "event_occurred",
    "notice_given",
    "response_received",
    "continuing_impact",
    "potential_claim",
    "claim_submitted",
    "assessment_made",
    "determination_reported",
    "determination_issued",
    "resolved",
)

_STEP_OF = {
    DevelopmentKind.OCCURRENCE.value: "event_occurred",
    DevelopmentKind.INSTRUCTION.value: "event_occurred",
    DevelopmentKind.NOTICE.value: "notice_given",
    DevelopmentKind.RESPONSE.value: "response_received",
    DevelopmentKind.CONTINUING_IMPACT.value: "continuing_impact",
    DevelopmentKind.CLAIM_SUBMISSION.value: "claim_submitted",
    DevelopmentKind.ASSESSMENT.value: "assessment_made",
    DevelopmentKind.RESOLUTION.value: "resolved",
}


def _value(raw: Any) -> str:
    return str(getattr(raw, "value", raw) or "")


def _as_date(raw: Any) -> Optional[date]:
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str) and raw:
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            return None
    return None


def _add_months(start: date, months: int) -> date:
    index = start.month - 1 + months
    year, month = start.year + index // 12, index % 12 + 1
    return date(year, month, min(start.day, calendar.monthrange(year, month)[1]))


def due_date(trigger: Any, time_limit: Optional[Mapping[str, Any]]) -> Optional[date]:
    """The trigger date plus the entry's time limit, in calendar terms.

    ``None`` when either is missing or the limit is in working days: the
    register holds no working calendar, and guessing one would invent a date.
    """
    start = _as_date(trigger)
    if start is None or not time_limit:
        return None
    try:
        number = int(time_limit.get("number"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    unit = _value(time_limit.get("unit"))
    if unit == TimeUnit.DAYS.value:
        return start + timedelta(days=number)
    if unit == TimeUnit.WEEKS.value:
        return start + timedelta(weeks=number)
    if unit == TimeUnit.MONTHS.value:
        return _add_months(start, number)
    if unit == TimeUnit.YEARS.value:
        return _add_months(start, number * 12)
    return None


def provision_readable_for_reliance(
    entry: Optional[Mapping[str, Any]],
    clause_is_current_and_authorised: bool,
) -> bool:
    """Whether an entry may be relied on: verified by a different person, and its clause still stands."""
    if not entry:
        return False
    proposer = str(entry.get("proposed_by") or "")
    verifier = str(entry.get("verified_by") or "")
    return bool(
        clause_is_current_and_authorised
        and _value(entry.get("state") or "active") == RecordState.ACTIVE.value
        and _value(entry.get("review_state")) == ReviewState.VERIFIED.value
        and verifier
        and verifier != proposer
        and not entry.get("reassessment_required")
    )


def obligation_state(
    instance: Mapping[str, Any],
    entry: Optional[Mapping[str, Any]],
    *,
    as_of: date,
    entry_reliable: bool,
) -> Dict[str, Any]:
    """The state of one occurrence on a given day, with the basis of the due date shown."""
    limit = (entry or {}).get("time_limit")
    trigger = _as_date(instance.get("trigger_date"))
    response = _as_date(instance.get("response_date"))
    due = due_date(trigger, limit)
    basis: Dict[str, Any] = {
        "trigger_date": trigger.isoformat() if trigger else None,
        "trigger_date_type": instance.get("trigger_date_type"),
        "time_limit": dict(limit) if limit else None,
        "clause_no": (entry or {}).get("clause_no"),
    }
    if due is None:
        if not entry:
            reason = "The contractual provision is not on record"
        elif not limit:
            reason = "The provision states no time limit"
        elif trigger is None:
            reason = "The date the time runs from is not identified"
        else:
            reason = "The time limit is in working days and no working calendar is held"
        state = MET if response and not limit and entry else NOT_DETERMINABLE
        return {"state": state, "due_date": None, "basis": basis, "reason": reason if state != MET else None,
                "response_date": response.isoformat() if response else None, "reliable": entry_reliable,
                "days_late": None, "days_remaining": None}
    if response is not None:
        late = (response - due).days
        state = MET if late <= 0 else MET_LATE
        return {"state": state, "due_date": due.isoformat(), "basis": basis, "reason": None,
                "response_date": response.isoformat(), "reliable": entry_reliable,
                "days_late": max(late, 0), "days_remaining": None}
    remaining = (due - as_of).days
    state = PENDING if remaining >= 0 else MISSED
    return {"state": state, "due_date": due.isoformat(), "basis": basis,
            "reason": None if state == PENDING else "The date passed with no response on record",
            "response_date": None, "reliable": entry_reliable,
            "days_late": None, "days_remaining": remaining if state == PENDING else None}


def event_lifecycle(
    developments: Iterable[Mapping[str, Any]],
    *,
    obligation_instances: Iterable[Mapping[str, Any]] = (),
    reliable_decision_ids: Iterable[str] = (),
    linked_claim_ids: Iterable[str] = (),
    potential_claim_ids: Iterable[str] = (),
) -> Dict[str, Any]:
    """Which steps are on record for one event, and what each rests on."""
    reliable = {str(item) for item in reliable_decision_ids}
    reached: Dict[str, List[str]] = {}

    def note(step: str, basis: Any) -> None:
        reached.setdefault(step, []).append(str(basis))

    for instance in obligation_instances:
        note("obligation_identified", instance.get("instance_id"))
    for development in developments:
        kind = _value(development.get("kind"))
        identifier = development.get("development_id")
        if kind == DevelopmentKind.DETERMINATION.value:
            held = str(development.get("decision_id") or "")
            note("determination_issued" if held and held in reliable else "determination_reported", identifier)
        elif kind in _STEP_OF:
            note(_STEP_OF[kind], identifier)
    for claim_id in linked_claim_ids:
        note("claim_submitted", f"claim:{claim_id}")
    for potential_id in potential_claim_ids:
        note("potential_claim", f"potential_claim:{potential_id}")

    steps = [{"step": step, "on_record": step in reached, "basis": reached.get(step, [])} for step in STEPS]
    latest = next((step for step in reversed(STEPS) if step in reached), None)
    return {"steps": steps, "latest_step": latest, "computed": True}

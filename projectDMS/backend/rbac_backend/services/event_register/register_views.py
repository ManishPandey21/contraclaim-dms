"""The thirteen views of the register and the chronology as of a date. Pure functions.

No view has data of its own. Each is a selection, a grouping and an order over
the same events and developments, read through one of the three readings
(Live Working, Reviewed, Evidence-grade). A view never adds a conclusion: the
responsibility view, for one, sets out who alleges what, who assessed what and
what a verified decision document determined, in three separate columns, and
leaves a column empty rather than fill it from another.

``as_of_date`` reads the chronology as it stood on a day: developments whose
document is dated on or before that day, each with the review it had by the
end of that day. A document dated on or before the day but recorded in the
system afterwards is shown apart, as subsequently discovered. That distinction
exists only from the day the register started recording for the project: for
an earlier day everything was recorded afterwards, so nothing is set apart.
"""

from __future__ import annotations

from datetime import date, datetime, time, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ...models.event_register import RecordState, ReviewState
from .classification import is_claim_related

__all__ = ["CATALOGUE", "VIEW_KEYS", "arrange", "as_it_stood", "catalogue"]

_UNGROUPED = "not_identified"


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


def _aware(raw: Any) -> Optional[datetime]:
    if not isinstance(raw, datetime):
        return None
    return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# As of a date
# --------------------------------------------------------------------------- #
_REVIEW_ACTIONS = {"reviewed": ReviewState.REVIEWED.value, "verified": ReviewState.VERIFIED.value,
                   "rejected": ReviewState.REJECTED.value}
_REVIEW_FIELDS = ("review_state", "reviewed_by", "reviewed_at", "verified_by", "verified_at")


def as_it_stood(development: Mapping[str, Any], revisions: Iterable[Mapping[str, Any]],
                as_of_date: date, register_started: Optional[date] = None) -> Optional[Dict[str, Any]]:
    """One development as it stood at the end of a day, or ``None`` when it is dated later.

    The document's date decides whether it belongs (falling back to the
    development's own date). Its review is rebuilt from its history: only what
    people had done by the end of that day counts. ``subsequently_discovered``
    is set when the system recorded it after that day.
    """
    dated = _as_date(development.get("document_date")) or _as_date(development.get("development_date"))
    if dated is None or dated > as_of_date:
        return None
    end_of_day = datetime.combine(as_of_date, time.max, tzinfo=timezone.utc)
    recorded = _aware(development.get("recorded_at"))
    row = dict(development)
    for name in _REVIEW_FIELDS:
        row.pop(name, None)
    row["review_state"] = ReviewState.UNREVIEWED.value
    row["state"] = RecordState.ACTIVE.value
    row["review_flags"] = [f for f in development.get("review_flags") or []
                           if f not in {"source_changed", "source_metadata_changed"}]
    for revision in sorted(revisions, key=lambda r: int(r.get("revision") or 0)):
        at = _aware(revision.get("at"))
        if at is None or at > end_of_day:
            continue
        action = str(revision.get("action") or "")
        after = revision.get("after") or {}
        if action in _REVIEW_ACTIONS:
            row["review_state"] = _REVIEW_ACTIONS[action]
            for name in _REVIEW_FIELDS:
                if after.get(name) is not None:
                    row[name] = after[name]
        elif action == "review_carried":
            for name in _REVIEW_FIELDS:
                if after.get(name) is not None:
                    row[name] = after[name]
        elif action == "flagged_stale":
            row["state"] = RecordState.STALE.value
    superseded = _aware(development.get("superseded_at"))
    if superseded is not None and superseded <= end_of_day:
        return None
    row["subsequently_discovered"] = bool(
        recorded is not None and recorded > end_of_day
        and register_started is not None and as_of_date >= register_started
    )
    return row


# --------------------------------------------------------------------------- #
# The catalogue
# --------------------------------------------------------------------------- #
def _first_date(event: Mapping[str, Any]) -> Tuple[bool, str]:
    dates = sorted(str(d.get("development_date")) for d in event.get("developments") or [] if d.get("development_date"))
    return (not dates, dates[0] if dates else "")


def _links(event: Mapping[str, Any], *kinds: str) -> List[Tuple[str, str]]:
    found = {
        (str(link.get("target_type")), str(link.get("target_id")))
        for development in event.get("developments") or []
        for link in development.get("links") or []
        if link.get("target_type") in kinds and link.get("target_id")
    }
    # Links a person or a rule made between the event itself and a claim or variation.
    found |= {
        (str(link.get("target_type")), str(link.get("target_id")))
        for link in event.get("record_links") or []
        if link.get("target_type") in kinds and link.get("target_id")
    }
    return sorted(found)


def _codes(event: Mapping[str, Any]) -> List[str]:
    return sorted({str(c) for d in event.get("developments") or [] for c in d.get("issue_codes") or [] if c})


def _group(events: Sequence[Mapping[str, Any]], keys_of: Callable[[Mapping[str, Any]], Iterable[str]],
           *, keep_ungrouped: bool = True) -> List[Dict[str, Any]]:
    groups: Dict[str, List[Mapping[str, Any]]] = {}
    for event in events:
        keys = [k for k in keys_of(event) if k] or ([_UNGROUPED] if keep_ungrouped else [])
        for key in keys:
            groups.setdefault(key, []).append(event)
    ordered = sorted(groups, key=lambda k: (k == _UNGROUPED, k))
    return [{"key": k, "label": "Not identified" if k == _UNGROUPED else k,
             "events": sorted(groups[k], key=_first_date), "total": len(groups[k])} for k in ordered]


def _flat(events: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    return [{"key": "all", "label": "All", "events": sorted(events, key=_first_date), "total": len(events)}]


def _master(events, **_):
    return _flat(events)


def _event(events, reference: Optional[str] = None, **_):
    wanted = str(reference or "").strip().upper()
    chosen = [e for e in events if wanted in {str(e.get("event_code", "")).upper(), str(e.get("event_uuid", "")).upper()}]
    return _flat(chosen)


def _issue(events, **_):
    return _group(events, lambda e: list(e.get("issue_uuids") or []) or _codes(e))


def _linked(*kinds: str):
    def arrange_linked(events, **_):
        return _group(events, lambda e: [f"{k} {v}" for k, v in _links(e, *kinds)], keep_ungrouped=False)

    return arrange_linked


def _suggested_claim_category(event: Mapping[str, Any]) -> str:
    """The claim category the event's letters were read as carrying. A suggestion, used only to sort."""
    entry = ((event.get("classification") or {}).get("fields") or {}).get("claim_category") or {}
    value = str(entry.get("value") or "")
    return value if is_claim_related(value) else ""


def _delay(events, **_):
    def keys(event: Mapping[str, Any]) -> List[str]:
        linked = [f"{k} {v}" for k, v in _links(event, "hindrance", "eot_submission", "key_date")]
        if linked:
            return linked
        text = " ".join([str(event.get("category") or ""), str(event.get("issue_nature") or ""),
                         _suggested_claim_category(event), *_codes(event)]).lower()
        return ["delay, not linked to a hindrance or EOT submission"] if ("delay" in text or "eot" in text) else []

    return _group(events, keys, keep_ungrouped=False)


def _payment(events, **_):
    def is_payment(event: Mapping[str, Any]) -> bool:
        text = " ".join([str(event.get("category") or ""), str(event.get("issue_nature") or ""),
                         _suggested_claim_category(event), *_codes(event)]).lower()
        return "payment" in text or "ipc" in text or "retention" in text

    return _flat([e for e in events if is_payment(e)])


def _place(events, group: Optional[str] = None, **_):
    field = "asset_type" if group == "asset" else "location"
    return _group(events, lambda e: [str(e.get(field) or "")])


def _compliance(events, **_):
    rows = [e for e in events if e.get("obligations")]
    return _group(rows, lambda e: sorted({str(o["computed"]["state"]) for o in e["obligations"]}))


def _responsibility(events, **_):
    """Three columns that are never merged: alleged, assessed, determined."""
    out = []
    for event in sorted(events, key=_first_date):
        alleged, assessed, determined = [], [], []
        for development in event.get("developments") or []:
            entry = {"development_id": development.get("development_id"), "summary": development.get("summary"),
                     "date": development.get("development_date"), "citation": development.get("citation"),
                     "label": development.get("label")}
            if development.get("decision_reliable"):
                determined.append({**entry, "decision_id": development.get("decision_id")})
            elif development.get("kind") == "assessment":
                assessed.append({**entry, "assessed_by": development.get("asserted_by")})
            elif development.get("stance") in {"alleges", "denies", "disputes", "admits"}:
                alleged.append({**entry, "stance": development.get("stance"), "stated_by": development.get("asserted_by")})
        if alleged or assessed or determined:
            out.append({**event, "responsibility": {"as_alleged": alleged, "as_assessed": assessed,
                                                    "as_determined": determined}})
    return [{"key": "all", "label": "All", "events": out, "total": len(out)}]


def _dispute(events, **_):
    def in_dispute(event: Mapping[str, Any]) -> bool:
        return bool(_links(event, "arbitration_case", "conciliation", "dispute")) or any(
            d.get("decision_id") or d.get("kind") in {"determination", "resolution"}
            for d in event.get("developments") or [])

    return _flat([e for e in events if in_dispute(e)])


def _correspondence(events, **_):
    rows = [
        {**development, "event_code": event.get("event_code"), "event_uuid": event.get("event_uuid"),
         "event_title": event.get("title")}
        for event in events for development in event.get("developments") or []
    ]
    rows.sort(key=lambda r: (r.get("document_date") is None, str(r.get("document_date") or ""),
                             str(r.get("development_date") or "")))
    return [{"key": "all", "label": "All", "developments": rows, "total": len(rows)}]


def _pending(events, **_):
    """Requests and instructions with nothing later on the event from another party, and open deadlines."""
    items: List[Dict[str, Any]] = []
    for event in events:
        developments = sorted(event.get("developments") or [], key=lambda d: str(d.get("development_date") or ""))
        for index, development in enumerate(developments):
            if development.get("stance") not in {"requests", "instructs"}:
                continue
            asker = (development.get("asserted_by") or {}).get("party_role")
            answered = any(
                (later.get("asserted_by") or {}).get("party_role") not in {None, asker}
                and later.get("kind") in {"response", "notice", "claim_submission", "assessment", "determination"}
                for later in developments[index + 1:]
            )
            if not answered:
                items.append({"kind": "open_request" if development["stance"] == "requests" else "open_instruction",
                              "event_code": event.get("event_code"), "event_uuid": event.get("event_uuid"),
                              "date": development.get("development_date"), "summary": development.get("summary"),
                              "stated_by": development.get("asserted_by"), "citation": development.get("citation"),
                              "label": development.get("label"), "due_date": None})
        for obligation in event.get("obligations") or []:
            computed = obligation.get("computed") or {}
            if computed.get("state") in {"pending", "missed"}:
                items.append({"kind": "deadline", "event_code": event.get("event_code"),
                              "event_uuid": event.get("event_uuid"), "date": computed.get("basis", {}).get("trigger_date"),
                              "summary": (obligation.get("provision") or {}).get("required_action"),
                              "provision": obligation.get("provision"), "computed": computed,
                              "due_date": computed.get("due_date")})
    items.sort(key=lambda r: (r.get("due_date") is None, str(r.get("due_date") or ""), str(r.get("date") or "")))
    return [{"key": "all", "label": "All", "items": items, "total": len(items)}]


#: key, title, what it reads, the function that arranges it, the parameter it takes.
CATALOGUE: Tuple[Tuple[str, str, str, Callable[..., List[Dict[str, Any]]], Optional[str]], ...] = (
    ("master", "Master project chronology", "All events of the project, in date order", _master, None),
    ("event", "Event-wise", "One event and its developments, date-wise", _event, "reference"),
    ("issue", "Issue-wise", "Events grouped by issue", _issue, None),
    ("claim", "Claim-wise", "Events grouped by the claim their statements are linked to", _linked("claim"), None),
    ("delay_eot", "Delay and EOT", "Events linked to hindrances, EOT submissions or key dates, and delay events", _delay, None),
    ("variation", "Variation", "Events grouped by the variation their statements are linked to", _linked("variation"), None),
    ("payment", "Payment", "Events about payment", _payment, None),
    ("location_asset", "Location-wise and asset-wise", "Events grouped by location, or by asset with group=asset", _place, "group"),
    ("compliance", "Contractual compliance", "Events with occurrences of contractual provisions, by state on the day", _compliance, None),
    ("responsibility", "Responsibility-wise",
     "Responsibility as alleged, as assessed and as determined, in separate columns", _responsibility, None),
    ("dispute", "Dispute, conciliation and arbitration",
     "Events with a decision document, a reported determination or resolution, or a dispute link", _dispute, None),
    ("correspondence", "Correspondence", "Developments in order of correspondence date", _correspondence, None),
    ("pending", "Pending action and deadline register",
     "Requests and instructions not yet answered on record, and deadlines that are open or have passed", _pending, None),
)
VIEW_KEYS = tuple(row[0] for row in CATALOGUE)
_ARRANGE = {row[0]: row[3] for row in CATALOGUE}


def catalogue() -> List[Dict[str, Any]]:
    return [{"key": key, "title": title, "reads": reads, "parameter": parameter}
            for key, title, reads, _fn, parameter in CATALOGUE]


def arrange(view_key: str, events: Sequence[Mapping[str, Any]], *, reference: Optional[str] = None,
            group: Optional[str] = None) -> List[Dict[str, Any]]:
    """The groups of one view over events already read through a reading."""
    if view_key not in _ARRANGE:
        raise ValueError(f"Unknown view '{view_key}'")
    return _ARRANGE[view_key](list(events), reference=reference, group=group)

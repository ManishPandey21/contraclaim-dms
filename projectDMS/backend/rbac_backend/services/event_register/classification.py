"""Classification of register events from what a letter's upload already extracted.

Every letter carries descriptive values taken from it when it was processed:
asset type, location, work type, issue nature, claim category, the
responsibility the letter was read as alleging, its place in a chain of
correspondence and an event it was read as concerning. This module carries
those values to the events the letter's own statements were placed on.

What it does, and what it never does:

* every value is kept per letter, with the letter it was read from and whether
  a person corrected it there. It is a suggestion to a reviewer, unreviewed;
* the four descriptive fields of an event (asset type, location, work type,
  issue nature) are filled from the letters while no person has set them and
  the event has not been reviewed. The value most letters agree on is used; a
  value a person corrected on the letter outranks one that was only extracted.
  Letters that differ raise a flag, they are not averaged away;
* the responsibility read from a letter is what that letter was read as
  alleging. It stays with that letter, is never rolled up into a value of the
  event and never becomes a finding;
* the event a letter was read as concerning never attaches or merges anything.
  When it reads like the title of another event, a reviewer is told the two
  may be the same event;
* a letter classifies only the events its own statements sit on. A letter that
  cites another letter does not classify that letter's events;
* an absent value stays absent. Nothing is inferred to fill it.

A later run of the same letter replaces that letter's reading; a letter whose
statements have left an event takes its reading with it.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ...models.event_register import RecordState, ReviewState
from ..metadata_integrity import effective_human_edited_fields

__all__ = [
    "CLASSIFIER",
    "DESCRIPTIVE_FIELDS",
    "SUGGESTED_FIELDS",
    "DIFFERS",
    "POSSIBLY_SAME_EVENT",
    "enabled",
    "letter_reading",
    "summarise",
    "is_claim_related",
    "reads_like",
    "decide",
    "classify_document",
    "classify_project",
]

CLASSIFIER = "letter_metadata@1"
#: Fields of the event itself that a run may fill while no person has.
DESCRIPTIVE_FIELDS: Tuple[str, ...] = ("asset_type", "location", "work_type", "issue_nature")
#: Kept as suggestions only; the event has no field of its own for them.
SUGGESTED_FIELDS: Tuple[str, ...] = ("claim_category", "reference_chain")
_FIELDS = DESCRIPTIVE_FIELDS + SUGGESTED_FIELDS

BASIS_EXTRACTED = "extracted_from_letter"
BASIS_CORRECTED = "corrected_by_person_on_letter"

#: Review flags on an event.
DIFFERS = "classification_differs_between_letters"
POSSIBLY_SAME_EVENT = "letter_suggests_same_event_as_another"
_OWN_FLAGS = frozenset({DIFFERS, POSSIBLY_SAME_EVENT})

_LIMITS = {"asset_type": 120, "location": 300, "work_type": 120, "issue_nature": 120}
_NOTHING = frozenset({
    "", "-", "--", "n/a", "na", "nil", "none", "null", "unknown", "unidentified", "not identified",
    "not specified", "not stated", "not mentioned", "not applicable", "not available", "tbd",
})
_NOT_A_CLAIM = frozenset({"not claim related", "not claim-related", "non claim", "non-claim", "no claim"})
_WORD = re.compile(r"[a-z0-9]+")
_COMMON = frozenset({"the", "of", "a", "an", "and", "for", "to", "in", "on", "by", "with", "letter", "regarding"})
_CHECKED = frozenset({ReviewState.REVIEWED.value, ReviewState.VERIFIED.value})


def enabled(settings: Optional[Any] = None) -> bool:
    """Whether runs classify events. Off unless ``EVENT_REGISTER_CLASSIFICATION`` is set."""
    config = settings
    if config is None:
        from ...core.config import settings as config  # type: ignore[no-redef]
    return bool(getattr(config, "EVENT_REGISTER_CLASSIFICATION", False))


def _text(value: Any) -> Optional[str]:
    if value is None or isinstance(value, (list, dict)):
        return None
    text = " ".join(str(value).split())
    return None if text.casefold() in _NOTHING else text


def _same(value: Optional[str]) -> str:
    return " ".join(_WORD.findall(str(value or "").casefold()))


def is_claim_related(value: Optional[str]) -> bool:
    """Whether a suggested claim category names a kind of claim at all."""
    return bool(_text(value)) and str(value).strip().casefold() not in _NOT_A_CLAIM


def letter_reading(document: Mapping[str, Any], *, canonical_revision: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """What one letter's extracted metadata says, or ``None`` when it says nothing usable."""
    stored = document.get("metadata")
    snapshot: Mapping[str, Any] = stored if isinstance(stored, Mapping) else {}
    corrected = set(effective_human_edited_fields(document))

    def read(name: str, *others: str) -> Optional[str]:
        for source in (document, snapshot):
            for key in (name, *others):
                text = _text(source.get(key))
                if text:
                    return text
        return None

    def basis(name: str) -> str:
        return BASIS_CORRECTED if name in corrected else BASIS_EXTRACTED

    values: Dict[str, Dict[str, str]] = {}
    for name in _FIELDS:
        text = read(name)
        if text:
            values[name] = {"value": text[: _LIMITS.get(name, 200)], "basis": basis(name)}
    reading: Dict[str, Any] = {
        "document_id": str(document.get("_id")),
        "letter_no": _text(document.get("letterNo")) or _text(snapshot.get("letter_no")),
        "document_date": _text(document.get("date")),
        "sender_as_recorded": _text(document.get("from")) or _text(snapshot.get("from_company")),
        "canonical_revision": canonical_revision,
        "values": values,
    }
    alleged = read("alleged_responsibility", "responsibility")
    if alleged:
        # What the letter was read as alleging. It names no one as responsible.
        reading["responsibility_as_read_from_letter"] = {"value": alleged[:200], "basis": basis("alleged_responsibility")}
    concerning = read("linked_event_suggested")
    if concerning:
        reading["event_suggested_by_letter"] = concerning[:300]
    if not values and not alleged and not concerning:
        return None
    return reading


def summarise(letters: Sequence[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """For each field, the value the letters most support and the values that differ from it."""
    out: Dict[str, Dict[str, Any]] = {}
    for name in _FIELDS:
        groups: Dict[str, Dict[str, Any]] = {}
        for letter in letters:
            entry = (letter.get("values") or {}).get(name) or {}
            value = _text(entry.get("value"))
            if not value:
                continue
            group = groups.setdefault(_same(value) or value.casefold(), {
                "value": value, "letters": 0, "corrected": 0, "first": "9999"})
            group["letters"] += 1
            group["corrected"] += int(entry.get("basis") == BASIS_CORRECTED)
            first = str(letter.get("document_date") or "9999")
            if first < group["first"]:
                group["first"], group["value"] = first, value
        if not groups:
            continue
        ranked = sorted(groups.values(), key=lambda g: (-g["corrected"], -g["letters"], g["first"], g["value"]))
        best = ranked[0]
        out[name] = {
            "value": best["value"], "letters_agreeing": best["letters"],
            "letters_with_a_value": sum(g["letters"] for g in ranked),
            "basis": BASIS_CORRECTED if best["corrected"] else BASIS_EXTRACTED,
            "other_values": sorted(g["value"] for g in ranked[1:]),
        }
    return out


def _words(text: Optional[str]) -> Set[str]:
    return {w for w in _WORD.findall(str(text or "").casefold()) if w not in _COMMON and len(w) > 2}


def reads_like(suggested: Optional[str], title: Optional[str]) -> bool:
    """Whether the event a letter was read as concerning reads like another event's title."""
    a, b = _words(suggested), _words(title)
    if len(a) < 2 or len(b) < 2:
        return False
    shared = len(a & b)
    return shared >= 2 and shared / min(len(a), len(b)) >= 0.75


def decide(event: Mapping[str, Any], document_id: str, reading: Optional[Mapping[str, Any]],
           similar: Iterable[Mapping[str, Any]] = ()) -> Optional[Dict[str, Any]]:
    """The change one letter's reading makes to one event, or ``None`` when it makes none.

    ``reading`` is ``None`` when the letter no longer has a statement on the
    event, or has no usable metadata: its earlier reading is then removed.
    Returns ``{"set": {...}, "review_flags": [...]}``.
    """
    current = dict(event.get("classification") or {})
    letters = [dict(row) for row in current.get("letters") or [] if str(row.get("document_id")) != str(document_id)]
    if reading:
        letters.append(dict(reading))
    letters.sort(key=lambda row: (str(row.get("document_date") or "9999"), str(row.get("document_id"))))
    fields = summarise(letters)

    held = set(event.get("human_edited_fields") or [])
    frozen = str(event.get("review_state") or "") in _CHECKED
    was_applied = set(current.get("applied") or [])
    change: Dict[str, Any] = {}
    applied: List[str] = []
    for name in DESCRIPTIVE_FIELDS:
        if name in held:
            continue  # a person's value: a run never touches it
        suggested = (fields.get(name) or {}).get("value")
        mine = name in was_applied
        if frozen:
            if mine:
                applied.append(name)
            continue  # a reviewed event keeps its description; the suggestion is still recorded
        if suggested and (mine or not event.get(name)):
            applied.append(name)
            if event.get(name) != suggested:
                change[name] = suggested
        elif mine and not suggested and event.get(name):
            change[name] = None  # no letter supports it any longer

    suggestions = [dict(row) for row in current.get("possibly_same_event") or []
                   if str(row.get("suggested_in_document_id")) != str(document_id)]
    suggestions += [dict(row) for row in similar]
    suggestions.sort(key=lambda row: (str(row.get("event_code")), str(row.get("suggested_in_document_id"))))

    flags = set(event.get("review_flags") or []) - _OWN_FLAGS
    if any(entry["other_values"] for entry in fields.values()):
        flags.add(DIFFERS)
    if suggestions:
        flags.add(POSSIBLY_SAME_EVENT)

    classification: Optional[Dict[str, Any]] = None
    if letters or suggestions:
        classification = {"classifier": CLASSIFIER, "letters": letters, "fields": fields,
                          "applied": sorted(applied), "possibly_same_event": suggestions}
    before = {k: v for k, v in current.items() if k not in ("updated_at", "run_id")} or None
    if classification == before and not change and sorted(flags) == sorted(event.get("review_flags") or []):
        return None
    return {"set": {**change, "classification": classification}, "review_flags": sorted(flags)}


async def classify_document(store: Any, key: Mapping[str, str], document: Mapping[str, Any], *,
                            canonical_revision: Optional[int] = None, run_id: Optional[str] = None,
                            dry_run: bool = False) -> Dict[str, Any]:
    """Bring the classification of every event this letter bears on up to date.

    Returns ``{"events": [uuids changed], "classified": n, "letter_has_metadata": bool}``.
    """
    from .store import DEVELOPMENTS, EVENTS

    db, document_id = store.db, str(document.get("_id"))
    reading = letter_reading(document, canonical_revision=canonical_revision)
    sits_on = {str(d["event_uuid"]) async for d in db[DEVELOPMENTS].find(
        {**key, "citation.document_id": document_id, "state": RecordState.ACTIVE.value,
         "review_state": {"$ne": ReviewState.REJECTED.value}}, {"event_uuid": 1}) if d.get("event_uuid")}
    known = {str(e["event_uuid"]) async for e in db[EVENTS].find(
        {**key, "classification.letters.document_id": document_id}, {"event_uuid": 1})}
    known |= {str(e["event_uuid"]) async for e in db[EVENTS].find(
        {**key, "classification.possibly_same_event.suggested_in_document_id": document_id}, {"event_uuid": 1})}

    titles: List[Dict[str, Any]] = []
    concerning = (reading or {}).get("event_suggested_by_letter")
    if concerning and sits_on:
        titles = [e async for e in db[EVENTS].find(
            {**key, "state": RecordState.ACTIVE.value}, {"event_uuid": 1, "event_code": 1, "title": 1})]
        titles = [e for e in titles if reads_like(concerning, e.get("title"))]

    changed: List[str] = []
    for event_uuid in sorted(sits_on | known):
        here = reading if event_uuid in sits_on else None
        similar = [] if here is None else [
            {"event_uuid": str(other["event_uuid"]), "event_code": other.get("event_code"), "title": other.get("title"),
             "suggested_in_document_id": document_id, "as_read_from_letter": concerning}
            for other in titles if str(other["event_uuid"]) != event_uuid]
        if dry_run:
            event = await db[EVENTS].find_one({**key, "event_uuid": event_uuid})
            if event and event.get("state") == RecordState.ACTIVE.value and decide(event, document_id, here, similar):
                changed.append(event_uuid)
            continue
        if await store.classify_event(key, event_uuid=event_uuid, document_id=document_id, reading=here,
                                      similar=similar, run_id=run_id):
            changed.append(event_uuid)
    return {"events": changed, "classified": len(changed), "letter_has_metadata": reading is not None}


async def classify_project(store: Any, key: Mapping[str, str], *, dry_run: bool = True,
                           settings: Optional[Any] = None) -> Dict[str, int]:
    """Classify the events of letters already read, without reading any letter again.

    Sends nothing to a model and records no statement: it reads each letter's
    stored metadata and the developments already placed. A dry run changes nothing.
    """
    from . import register_graph, scope
    from .store import DEVELOPMENTS

    counts = {"letters": 0, "letters_without_metadata": 0, "events_classified": 0}
    if not scope.processing_allowed(key["organization_id"], key["project_id"], settings) or not enabled(settings):
        counts["skipped_not_switched_on"] = 1
        return counts
    document_ids = sorted({str(value) for value in await store.db[DEVELOPMENTS].distinct(
        "citation.document_id", {**key, "state": RecordState.ACTIVE.value}) if value})
    touched: Set[str] = set()
    for document_id in document_ids:
        document = await _document(store.db, document_id)
        if not document or document.get("lifecycle_state") == "deleted":
            continue
        if str(document.get("organization_id") or "") != key["organization_id"] or str(
                document.get("project_id") or "") != key["project_id"]:
            continue
        outcome = await classify_document(store, key, document, dry_run=dry_run)
        counts["letters"] += 1
        counts["letters_without_metadata"] += int(not outcome["letter_has_metadata"])
        touched |= set(outcome["events"])
    counts["events_classified"] = len(touched)
    if touched and not dry_run:
        await register_graph.after_change(store.db, key, sorted(touched))
    return counts


async def _document(db: Any, document_id: str) -> Optional[Dict[str, Any]]:
    from ..canonical_evidence_service import _find_document

    return await _find_document(db, document_id)

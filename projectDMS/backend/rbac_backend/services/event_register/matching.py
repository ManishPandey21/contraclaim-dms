"""Statement-to-event matching. Pure functions: no database, no model call.

Each statement is matched on its own content. Three rules follow from the
owner's instruction that a letter referring to another letter does not
inherit that letter's events:

* a cited document only makes the events that document supports *candidates*.
  A statement is attached to one of them only when something in the statement
  itself also points there (the same claim or variation, the same issue, the
  same clause, or wording close to the event's);
* the other statements of the same letter are matched separately. One letter
  can feed several events, or open new ones;
* matching never merges two events. When a statement fits two events about
  equally, or fits one only loosely, it opens its own event and carries the
  flag ``possible_duplicate`` with the candidates, for a person to decide.

Every score comes with the reasons that produced it, which are stored on the
development so a reviewer can see why it sits where it does.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ...models.event_register import DevelopmentKind

__all__ = [
    "ATTACH_AT",
    "CANDIDATE_AT",
    "MARGIN",
    "MATCHER_VERSION",
    "EventProfile",
    "MatchDecision",
    "decide",
    "development_date",
    "development_kind",
    "event_title",
    "profile_of",
    "score",
    "statement_features",
]

MATCHER_VERSION = "statement_match.v2"
#: A statement is attached at or above this score, given a content signal and a clear lead.
ATTACH_AT = 0.60
#: Below ``ATTACH_AT`` but at or above this, the event is recorded as a possible duplicate.
CANDIDATE_AT = 0.40
#: What a shared named particular adds.
NAMED = 0.20
#: What two accounts of a meeting held on the same date add. One meeting is one event, whoever tells of it.
SAME_MEETING = 0.50
#: The issue of a letter is its own event: it is never joined with another letter's, however alike they read.
OWN_ACT = "letter_issued"
#: The lead the best candidate needs over the next one.
MARGIN = 0.15

#: Record links that tie a statement to an event by identity, not by wording.
_LINK_TYPES = frozenset({"claim", "variation", "hindrance", "key_date", "eot_submission"})
_WORD = re.compile(r"[a-z0-9]+")
_STOP = frozenset(
    "the a an of to in on at for and or by with from that this is are was were be been has have had "
    "it its as we you our your their they not no ref letter dated date vide above subject regarding "
    "reference please kindly same said shall will would may".split()
)


def _value(raw: Any) -> str:
    return str(getattr(raw, "value", raw) or "")


def _tokens(*texts: Any) -> FrozenSet[str]:
    words: Set[str] = set()
    for text in texts:
        words.update(w for w in _WORD.findall(str(text or "").lower()) if len(w) > 2 and w not in _STOP)
    return frozenset(words)


_YEAR = re.compile(r"^(19|20)\d\d$")


def _particulars(text: Any, clause_numbers: Iterable[str] = ()) -> FrozenSet[str]:
    """The numbered particulars of a statement: a station, a chainage, a pier, a drawing number.

    Two statements in the same words about "Station 4" and "Station 7" are
    about different things. Years and the numbers of the clauses the statement
    names are left out: they do not tell two matters apart.
    """
    skip = {part for number in clause_numbers for part in _WORD.findall(str(number).lower())}
    return frozenset(
        w for w in _WORD.findall(str(text or "").lower())
        if any(ch.isdigit() for ch in w) and not _YEAR.match(w) and w not in skip
    )


def _named_particulars(text: Any, clause_numbers: Iterable[str] = ()) -> FrozenSet[str]:
    """Particulars with the word that names them: "station 4", "pier p14", "junction 3".

    A bare number shared by two statements says little ("Station 4" and
    "Section 4"); the same named particular says they concern the same place
    or thing. It still does not say they concern the same matter, so it counts
    as one signal among others and is never enough alone.
    """
    skip = {part for number in clause_numbers for part in _WORD.findall(str(number).lower())}
    words = _WORD.findall(str(text or "").lower())
    found: Set[str] = set()
    for before, word in zip(words, words[1:]):
        if not any(ch.isdigit() for ch in word) or _YEAR.match(word) or word in skip:
            continue
        if before.isalpha() and len(before) > 2 and before not in _STOP and before not in _NOT_A_NAME:
            found.add(f"{before} {word}")
    return frozenset(found)


_NOT_A_NAME = frozenset({"clause", "sub", "para", "paragraph", "item", "page", "rs", "inr", "within", "than", "about"})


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


def _clause_numbers(mentions: Iterable[Mapping[str, Any]]) -> FrozenSet[str]:
    return frozenset(
        str(m.get("clause_no") or m.get("base_clause_no") or "").strip()
        for m in mentions or [] if (m.get("clause_no") or m.get("base_clause_no"))
    )


def _links(references: Iterable[Mapping[str, Any]]) -> Tuple[FrozenSet[Tuple[str, str]], FrozenSet[str]]:
    """``(record links, cited documents)`` of a statement's references."""
    links: Set[Tuple[str, str]] = set()
    cited: Set[str] = set()
    for ref in references or []:
        kind, target = str(ref.get("target_type") or ""), str(ref.get("target_id") or "")
        if kind in _LINK_TYPES and target:
            links.add((kind, target))
        if ref.get("document_id"):
            cited.add(str(ref["document_id"]))
    return frozenset(links), frozenset(cited)


@dataclass(frozen=True)
class EventProfile:
    """What is known about an event from the statements already attached to it."""

    event_uuid: str
    words: FrozenSet[str] = frozenset()
    issue_codes: FrozenSet[str] = frozenset()
    clause_numbers: FrozenSet[str] = frozenset()
    links: FrozenSet[Tuple[str, str]] = frozenset()
    #: Numbered particulars named by the event's title and statements.
    particulars: FrozenSet[str] = frozenset()
    #: The same, with the word that names each ("station 4").
    named_particulars: FrozenSet[str] = frozenset()
    #: Documents whose statements already support the event.
    source_documents: FrozenSet[str] = frozenset()
    category: str = ""
    dates: Tuple[date, ...] = ()
    #: Dates the event's statements themselves give for something that happened.
    stated_dates: FrozenSet[date] = frozenset()


@dataclass(frozen=True)
class MatchDecision:
    #: The event to attach to, or ``None`` to open a new one.
    event_uuid: Optional[str]
    score: float
    reasons: Tuple[str, ...] = ()
    #: Close candidates a person should look at; set when a new event is opened beside them.
    candidates: Tuple[Dict[str, Any], ...] = ()
    flags: Tuple[str, ...] = field(default_factory=tuple)

    def as_record(self) -> Dict[str, Any]:
        return {"matcher": MATCHER_VERSION, "score": round(self.score, 3), "reasons": list(self.reasons),
                "candidates": [dict(c) for c in self.candidates]}


def _stated(assertion: Mapping[str, Any]) -> FrozenSet[date]:
    return frozenset(d for m in assertion.get("dates") or [] if (m or {}).get("date_type") == "occurrence"
                     and (m or {}).get("precision", "exact") == "exact" for d in [_as_date((m or {}).get("value"))] if d)


def statement_features(assertion: Mapping[str, Any]) -> Dict[str, Any]:
    links, cited = _links(assertion.get("references") or [])
    dates = [d for d in (_as_date((m or {}).get("value")) for m in assertion.get("dates") or []) if d]
    clauses = _clause_numbers(assertion.get("clause_mentions") or [])
    return {
        "words": _tokens(assertion.get("proposition")),
        "particulars": _particulars(assertion.get("proposition"), clauses),
        "named_particulars": _named_particulars(assertion.get("proposition"), clauses),
        "issue_codes": frozenset(str(c) for c in assertion.get("issue_codes") or [] if c),
        "clause_numbers": clauses,
        "links": links,
        "cited": cited,
        "event_type": str(assertion.get("event_type") or ""),
        "dates": tuple(dates),
        "stated_dates": _stated(assertion),
        "document_id": str((assertion.get("citation") or {}).get("document_id") or ""),
    }


def profile_of(event: Mapping[str, Any], developments: Iterable[Mapping[str, Any]],
               assertions: Mapping[str, Mapping[str, Any]]) -> EventProfile:
    words = set(_tokens(event.get("title"), event.get("description")))
    issue_codes: Set[str] = set()
    clauses: Set[str] = set()
    links: Set[Tuple[str, str]] = set()
    documents: Set[str] = set()
    dates: List[date] = []
    particulars: Set[str] = set()
    named: Set[str] = set()
    stated: Set[date] = set()
    for development in developments:
        found = _as_date(development.get("development_date"))
        if found:
            dates.append(found)
        document_id = str((development.get("citation") or {}).get("document_id") or "")
        if document_id:
            documents.add(document_id)
        assertion = assertions.get(str(development.get("assertion_id") or ""))
        if not assertion:
            continue
        features = statement_features(assertion)
        issue_codes |= features["issue_codes"]
        clauses |= features["clause_numbers"]
        links |= features["links"]
        particulars |= features["particulars"]
        named |= features["named_particulars"]
        words |= features["words"]
        stated |= features["stated_dates"]
    particulars |= _particulars(event.get("title"), clauses)
    named |= _named_particulars(event.get("title"), clauses)
    return EventProfile(
        event_uuid=str(event["event_uuid"]), words=frozenset(words), issue_codes=frozenset(issue_codes),
        clause_numbers=frozenset(clauses), links=frozenset(links), particulars=frozenset(particulars),
        named_particulars=frozenset(named), source_documents=frozenset(documents),
        category=str(event.get("category") or ""), dates=tuple(sorted(dates)),
        stated_dates=frozenset(stated),
    )


def score(features: Mapping[str, Any], profile: EventProfile) -> Tuple[float, Tuple[str, ...], bool]:
    """``(score, reasons, may be attached)`` of one statement against one event.

    The last value is true when something in the statement itself points to
    the event and nothing in it points away: a statement that names different
    numbered particulars from the event's is never attached on wording alone.
    """
    total = 0.0
    reasons: List[str] = []
    content = False
    same_record = bool(features["links"] & profile.links)
    if same_record:
        total += 0.45
        content = True
        reasons.append("same linked record: " + ", ".join(sorted(f"{k} {v}" for k, v in features["links"] & profile.links)))
    shared_codes = features["issue_codes"] & profile.issue_codes
    if shared_codes:
        total += 0.25
        content = True
        reasons.append("same issue: " + ", ".join(sorted(shared_codes)))
    shared_clauses = features["clause_numbers"] & profile.clause_numbers
    if shared_clauses:
        total += 0.15
        content = True
        reasons.append("same clause: " + ", ".join(sorted(shared_clauses)))
    if features["event_type"] and features["event_type"] == profile.category:
        total += 0.10
        reasons.append("same kind of event")
    same_meeting = bool(features["event_type"] == profile.category == "meeting"
                        and (features.get("stated_dates") or frozenset()) & profile.stated_dates)
    if same_meeting:
        total += SAME_MEETING
        content = True
        reasons.append("the same meeting date")
    shared_named = (features.get("named_particulars") or frozenset()) & profile.named_particulars
    if shared_named:
        total += NAMED
        content = True
        reasons.append("names the same particular: " + ", ".join(sorted(shared_named)))
    shared_words = features["words"] & profile.words
    union = features["words"] | profile.words
    # An event gathers the words of every statement attached to it, so the share is
    # taken of the statement's own words as well: a short answer is not penalised for
    # the length of what it answers.
    own = len(shared_words) / len(features["words"]) if features["words"] else 0.0
    overlap = max(len(shared_words) / len(union) if union else 0.0, own * 0.75 if len(shared_words) >= 3 else 0.0)
    if overlap >= 0.5:
        total += 0.30
        content = True
        reasons.append("wording close to the event")
    elif overlap >= 0.3:
        total += 0.15
        content = True
        reasons.append("wording partly shared with the event")
    if features["cited"] & profile.source_documents:
        # Makes the event a candidate. Never enough alone: see the module note.
        total += 0.25
        reasons.append("cites a document that supports the event")
    if features["dates"] and profile.dates:
        gap = min(abs((a - b).days) for a in features["dates"] for b in profile.dates)
        if gap <= 30:
            total += 0.10
            reasons.append("dates within 30 days")
        elif gap > 180:
            total -= 0.15
            reasons.append("dates more than 180 days apart")
    mine, theirs = features.get("particulars") or frozenset(), profile.particulars
    if mine and theirs and not (mine & theirs) and not same_record and not same_meeting:
        content = False
        reasons.append("names different particulars: " + ", ".join(sorted(mine)) + " against " + ", ".join(sorted(theirs)))
    return max(0.0, min(total, 1.0)), tuple(reasons), content


def decide(features: Mapping[str, Any], profiles: Sequence[EventProfile]) -> MatchDecision:
    """Where one statement belongs among the project's events."""
    if features["event_type"] == OWN_ACT:
        return MatchDecision(event_uuid=None, score=0.0, reasons=("the issue of a letter is its own event",))
    profiles = [profile for profile in profiles if profile.category != OWN_ACT]
    ranked = sorted(
        ((value, reasons, content, profile.event_uuid)
         for profile in profiles
         for value, reasons, content in [score(features, profile)]),
        key=lambda row: (-row[0], row[3]),
    )
    if not ranked or ranked[0][0] < CANDIDATE_AT:
        return MatchDecision(event_uuid=None, score=ranked[0][0] if ranked else 0.0,
                             reasons=("no existing event fits the statement",))
    best_score, best_reasons, best_content, best_event = ranked[0]
    runner_up = ranked[1][0] if len(ranked) > 1 else 0.0
    if best_score >= ATTACH_AT and best_content and best_score - runner_up >= MARGIN:
        return MatchDecision(event_uuid=best_event, score=best_score, reasons=best_reasons)
    close = tuple(
        {"event_uuid": event_uuid, "score": round(value, 3), "reasons": list(reasons)}
        for value, reasons, _content, event_uuid in ranked[:3] if value >= CANDIDATE_AT
    )
    if best_score >= ATTACH_AT and not best_content:
        why = "nothing in the statement itself ties it to the existing event, or it names different particulars"
    elif best_score >= ATTACH_AT:
        why = "the statement fits more than one event about equally"
    else:
        why = "the statement fits an existing event only loosely"
    return MatchDecision(event_uuid=None, score=best_score, reasons=(why,), candidates=close,
                         flags=("possible_duplicate",))


_KIND_BY_WORD = (
    ("determination", DevelopmentKind.DETERMINATION),
    ("assessment", DevelopmentKind.ASSESSMENT),
    ("settlement", DevelopmentKind.RESOLUTION),
    ("resolution", DevelopmentKind.RESOLUTION),
    ("claim", DevelopmentKind.CLAIM_SUBMISSION),
    ("continuing", DevelopmentKind.CONTINUING_IMPACT),
    ("notice", DevelopmentKind.NOTICE),
    ("instruction", DevelopmentKind.INSTRUCTION),
)
_KIND_BY_STANCE = {
    "notifies": DevelopmentKind.NOTICE,
    "instructs": DevelopmentKind.INSTRUCTION,
    "denies": DevelopmentKind.RESPONSE,
    "disputes": DevelopmentKind.RESPONSE,
    "admits": DevelopmentKind.RESPONSE,
}


def development_kind(assertion: Mapping[str, Any]) -> str:
    """Which step of an event's life a statement records. A proposal, shown unreviewed."""
    event_type = str(assertion.get("event_type") or "").lower()
    for word, kind in _KIND_BY_WORD:
        if word in event_type:
            return kind.value
    stance = _value(assertion.get("stance"))
    if stance in _KIND_BY_STANCE:
        return _KIND_BY_STANCE[stance].value
    if _value(assertion.get("kind")) in {"record", "joint_record"}:
        return DevelopmentKind.OCCURRENCE.value
    return DevelopmentKind.OTHER.value


#: "during the meeting held on 04.05.2026": when that meeting was, not when the thing now stated happened.
_BACKGROUND = r"\b(?:meeting|discussions?|inspection|visit|hearing)\b[^.;]{0,60}?"
_TITLE_LEN = 160


def event_title(assertion: Mapping[str, Any]) -> str:
    """A new event's title: the statement's restatement, cut at a word so that it reads as a heading."""
    text = " ".join(str(assertion.get("proposition") or "").split())
    if len(text) <= _TITLE_LEN:
        return text
    return text[:_TITLE_LEN].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"


def _is_background(assertion: Mapping[str, Any], mention: Mapping[str, Any]) -> bool:
    written = str(mention.get("text_as_written") or "")
    return bool(written and str(assertion.get("event_type") or "") != "meeting" and re.search(
        _BACKGROUND + re.escape(written), str(assertion.get("proposition") or ""), re.I))


_DATE_ORDER = ("occurrence", "notified", "received", "period_start", "document")


def development_date(assertion: Mapping[str, Any], document_date: Any = None) -> Dict[str, Any]:
    """The date a development is placed at, which kind of date it is, and any flag.

    The date the thing happened is preferred to the date it was written about.
    Where the statement gives no date, the letter's own date is used and said
    to be the document date. Two different occurrence dates are not chosen
    between: the first is used and ``ambiguous_date`` is raised. The date of a
    letter or memorandum a party cites, and the date of a meeting it only
    refers back to, are not the date of what the party states.
    """
    by_type: Dict[str, List[date]] = {}
    for mention in assertion.get("dates") or []:
        found = _as_date((mention or {}).get("value"))
        if found and (mention or {}).get("precision", "exact") != "not_stated" and not (
            mention.get("date_type") == "occurrence" and document_date and _is_background(assertion, mention)
        ):
            by_type.setdefault(str(mention.get("date_type")), []).append(found)
    in_statement = by_type.get("document") or []
    own_date = _as_date(document_date)
    if own_date and _value(assertion.get("kind")) == "position":
        by_type.pop("document", None)
    letter_date = own_date or (in_statement[0] if in_statement else None)
    flags: List[str] = []
    for date_type in _DATE_ORDER:
        values = by_type.get(date_type) or []
        if values:
            if date_type == "occurrence" and len(set(values)) > 1:
                flags.append("ambiguous_date")
            return {"development_date": values[0], "date_type": date_type, "document_date": letter_date, "flags": flags}
    if letter_date:
        return {"development_date": letter_date, "date_type": "document", "document_date": letter_date, "flags": flags}
    return {"development_date": None, "date_type": None, "document_date": None, "flags": flags}

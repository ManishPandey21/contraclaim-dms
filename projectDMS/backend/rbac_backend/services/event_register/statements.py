"""Statements a letter makes, read page by page (event register, Phase 2).

One letter says several things. Each is taken as its own statement, at its own
place on one page of one revision, and each is the statement **of the party
who wrote the letter**. Nothing here decides whether a statement is true.

Two sources, kept apart by ``origin``:

``rule``      the patterns below. A sentence is taken only when it carries a
              recognised cue (the writer alleges, denies, disputes, admits,
              reserves, requests, instructs, undertakes or notifies).
``ai_model``  proposals of a model (``accept_model_proposals``). A proposal is
              kept only when the words it quotes are found on the page it
              cites; its place is then taken from the page, never from the
              model. Everything else is dropped and counted.

What a letter contends is always a ``position``. The only ``record`` taken
from a letter is the letter's own act: that this party issued this letter.
"The Employer delayed access" in a Contractor's letter is the Contractor's
allegation, never a record that access was delayed.

Pure functions: nothing in this module reads or writes a database.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ...models.event_register import AssertionKind, Origin, PartyRole, ReviewState, Stance
from . import identifiers

__all__ = [
    "EXTRACTOR_ID",
    "EXTRACTOR_VERSION",
    "MAX_STATEMENTS",
    "MODEL_EXTRACTOR_ID",
    "PageText",
    "accept_model_proposals",
    "extract_statements",
    "find_dates",
    "normalise_party",
    "resolve_party",
]

EXTRACTOR_ID = "letter_statements"
EXTRACTOR_VERSION = "1"
MODEL_EXTRACTOR_ID = "letter_statements_model"
#: A letter that yields more than this is cut here and flagged, not processed further.
MAX_STATEMENTS = 400

_MIN_LEN, _MAX_LEN = 25, 1200


@dataclass(frozen=True)
class PageText:
    """One page of the canonical text. ``start`` is where the page begins in the document text."""

    page_number: int
    start: int
    text: str
    needs_review: bool = False


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Parties
# --------------------------------------------------------------------------- #
_PARTY_NOISE = re.compile(
    r"\b(m/s\.?|messrs\.?|pvt\.?|private|ltd\.?|limited|llp|inc\.?|co\.?|company|corporation|corp\.?|the)\b", re.I
)
_NON_WORD = re.compile(r"[^a-z0-9]+")


def normalise_party(label: Any) -> str:
    """A sender string reduced to what identifies it: case, punctuation and company suffixes removed."""
    text = _PARTY_NOISE.sub(" ", str(label or "").lower())
    return _NON_WORD.sub(" ", text).strip()


def resolve_party(label: Any, party_roles: Iterable[Mapping[str, Any]]) -> Tuple[Dict[str, Any], List[str]]:
    """Who a sender string is under the Contract, from the project's party role map.

    The role comes only from the map. A string the map does not hold, or holds
    twice, stays ``unidentified`` and is flagged; it is never guessed from the
    name or from the kind of upload.
    """
    shown = str(label or "").strip()[:300] or None
    wanted = normalise_party(label)
    unidentified = {"party_role": PartyRole.UNIDENTIFIED.value, "party_label": shown, "party_key": None}
    if not wanted:
        return unidentified, ["unidentified_party"]
    matches = []
    for row in party_roles:
        names = [row.get("party_key"), row.get("party_label"), *(row.get("aliases") or [])]
        if wanted in {normalise_party(name) for name in names if name}:
            matches.append(row)
    if not matches:
        return unidentified, ["unidentified_party"]
    if len({str(row.get("party_key")) for row in matches}) > 1:
        return unidentified, ["ambiguous_party"]
    row = matches[0]
    role = str(row.get("party_role") or PartyRole.UNIDENTIFIED.value)
    flags: List[str] = []
    if role == PartyRole.UNIDENTIFIED.value:
        flags.append("unidentified_party")
    elif str(row.get("review_state") or "") not in {ReviewState.REVIEWED.value, ReviewState.VERIFIED.value}:
        flags.append("party_role_unreviewed")
    return {"party_role": role, "party_label": str(row.get("party_label") or shown or "")[:300],
            "party_key": str(row.get("party_key"))}, flags


# --------------------------------------------------------------------------- #
# Dates, clauses, amounts, references
# --------------------------------------------------------------------------- #
_MONTHS = {name: index for index, names in enumerate(
    (("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"), ("may",), ("jun", "june"),
     ("jul", "july"), ("aug", "august"), ("sep", "sept", "september"), ("oct", "october"),
     ("nov", "november"), ("dec", "december")), start=1) for name in names}
_MONTH = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_DATE = re.compile(
    rf"(?P<numeric>\b(?P<d1>\d{{1,2}})[./-](?P<m1>\d{{1,2}})[./-](?P<y1>\d{{4}}|\d{{2}})\b)"
    rf"|(?P<dmy>\b(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?\s+(?P<m2>{_MONTH})\.?,?\s+(?P<y2>\d{{4}})\b)"
    rf"|(?P<mdy>\b(?P<m3>{_MONTH})\.?\s+(?P<d3>\d{{1,2}})(?:st|nd|rd|th)?,?\s+(?P<y3>\d{{4}})\b)"
    rf"|(?P<my>\b(?P<m4>{_MONTH})\.?,?\s+(?P<y4>\d{{4}})\b)",
    re.I,
)
_DUE_BEFORE = re.compile(r"(?:\bby|\bon or before|\blatest by|\bnot later than|\bbefore|\bwithin .{0,20}\bof)\s*$", re.I)
_DOCUMENT_BEFORE = re.compile(r"(?:\bdated|\bdt\.?|\bletter of|\bof even date)\s*:?\s*$", re.I)
_RECEIVED_BEFORE = re.compile(r"(?:\breceived(?: by us)? on|\breceipt on)\s*$", re.I)
_FROM_BEFORE = re.compile(r"(?:\bfrom|\bsince|\bw\.?e\.?f\.?|\bwith effect from|\bcommencing)\s*$", re.I)
_TO_BEFORE = re.compile(r"(?:\bto|\btill|\buntil|\bupto|\bup to)\s*$", re.I)


def _year(raw: str) -> int:
    value = int(raw)
    return value if value > 99 else 2000 + value


def find_dates(text: str) -> List[Dict[str, Any]]:
    """Dates written in a statement, each with what kind of date its wording makes it.

    Numeric dates are read day first, as Indian correspondence writes them. A
    date that cannot exist (31.02.2026) is kept as written with no value.
    """
    found: List[Dict[str, Any]] = []
    for match in _DATE.finditer(text):
        precision, value = "exact", None
        try:
            if match.group("numeric"):
                value = date(_year(match.group("y1")), int(match.group("m1")), int(match.group("d1")))
            elif match.group("dmy"):
                value = date(int(match.group("y2")), _MONTHS[match.group("m2").lower().rstrip(".")], int(match.group("d2")))
            elif match.group("mdy"):
                value = date(int(match.group("y3")), _MONTHS[match.group("m3").lower().rstrip(".")], int(match.group("d3")))
            else:
                precision = "month"
                value = date(int(match.group("y4")), _MONTHS[match.group("m4").lower().rstrip(".")], 1)
        except (ValueError, KeyError):
            precision, value = "not_stated", None
        before = text[max(0, match.start() - 40):match.start()]
        if _DOCUMENT_BEFORE.search(before):
            date_type = "document"
        elif _DUE_BEFORE.search(before):
            date_type = "due"
        elif _RECEIVED_BEFORE.search(before):
            date_type = "received"
        elif _FROM_BEFORE.search(before):
            date_type = "period_start"
        elif _TO_BEFORE.search(before) and found and found[-1]["date_type"] == "period_start":
            date_type = "period_end"
        else:
            date_type = "occurrence"
        found.append({"date_type": date_type, "value": value.isoformat() if value else None,
                      "text_as_written": match.group(0)[:120], "precision": precision})
    return found


_CLAUSE = re.compile(
    r"\b(?:sub-?clause|clause|cl\.|article|section|gcc|scc|pcc|copa)\s*(?:no\.?\s*)?\d+(?:\.\d+)*(?:\s*\([a-z0-9]{1,4}\))*",
    re.I,
)
_CLAUSE_NO = re.compile(r"\d+(?:\.\d+)*(?:\s*\([a-z0-9]{1,4}\))*", re.I)
_AMOUNT = re.compile(r"(?:rs\.?|inr|₹)\s*(?P<value>\d[\d,]*(?:\.\d+)?)\s*(?P<scale>crores?|lakhs?|lacs?|million|billion)?", re.I)
_QUANTITY = re.compile(r"\b(?P<value>\d{1,4})\s*(?P<unit>days?|weeks?|months?)\b", re.I)
_REFERENCE = re.compile(
    r"\b(?:letter|ref(?:erence)?|lr\.?)\s*(?:no\.?)?\s*[:\-]?\s*(?P<number>[A-Z0-9][A-Z0-9/\-.]{4,60}[A-Z0-9])"
    r"(?:\s*(?:dated|dt\.?)\s*(?P<date>[0-9A-Za-z./,\- ]{6,24}?\d{4}))?",
    re.I,
)


def _mentions(text: str, offset: int) -> Dict[str, List[Dict[str, Any]]]:
    # ``clause_no`` is the number as the letter writes it. It is text: which authorised clause it
    # means, if any, is a separate reviewed link.
    clauses = [{"text_as_written": m.group(0)[:120], "clause_no": number.group(0) if number else None,
                "start": offset + m.start(), "end": offset + m.end()}
               for m in _CLAUSE.finditer(text) for number in [_CLAUSE_NO.search(m.group(0))]]
    amounts: List[Dict[str, Any]] = []
    for m in _AMOUNT.finditer(text):
        try:
            value = float(m.group("value").replace(",", ""))
        except ValueError:
            continue
        amounts.append({"value": value, "currency": "INR", "scale": (m.group("scale") or "").lower() or None,
                        "start": offset + m.start(), "end": offset + m.end()})
    for m in _QUANTITY.finditer(text):
        amounts.append({"quantity": int(m.group("value")), "unit": m.group("unit").lower().rstrip("s") + "s",
                        "start": offset + m.start(), "end": offset + m.end()})
    references = [{"letter_no_raw": m.group("number")[:80], "date_raw": (m.group("date") or "").strip()[:40] or None}
                  for m in _REFERENCE.finditer(text) if re.search(r"\d", m.group("number"))]
    return {"clause_mentions": clauses, "amounts": amounts, "references": references}


# --------------------------------------------------------------------------- #
# Sentences
# --------------------------------------------------------------------------- #
_ABBREVIATION = re.compile(
    r"(?:\b(?:no|nos|m/s|cl|dt|ltd|pvt|co|sub|ref|rs|viz|i\.e|e\.g|etc|vs|mr|mrs|ms|dr|er|sh|smt|w\.e\.f|approx|para|fig|vol)\.)$",
    re.I,
)
_BREAK = re.compile(r"(?<=[.;?!])[\"”’)]?\s+(?=[\"“‘(]?[A-Z0-9])|\n\s*\n|\n(?=\s*(?:\d{1,2}[.)]|[a-z][.)]|[-•*])\s)")
_SKIP_LINE = re.compile(
    r"^\s*(?:sub(?:ject)?\s*[:.\-]|ref(?:erence)?s?\s*[:.\-]|dear\b|to\s*[,:]?\s*$|kind\s+att|yours\b|thanking\b|"
    r"encl|c\.?c\.?\s*[:.]|copy to|for and on behalf|authori[sz]ed signatory|page \d+ of \d+)",
    re.I,
)


def _sentences(text: str) -> Iterable[Tuple[int, int]]:
    """Spans of the sentences of one page, in order. A full stop after an abbreviation does not end one."""
    start = 0
    for match in _BREAK.finditer(text):
        if match.group(0).strip("\"”’) \t") == "" and "\n" not in match.group(0) and _ABBREVIATION.search(
            text[start:match.start()]
        ):
            continue
        yield start, match.start()
        start = match.end()
    yield start, len(text)


def _trim(text: str, start: int, end: int) -> Tuple[int, int]:
    while start < end and text[start] in " \t\r\n-•*":
        start += 1
    while end > start and text[end - 1] in " \t\r\n":
        end -= 1
    return start, end


# --------------------------------------------------------------------------- #
# Cues
# --------------------------------------------------------------------------- #
def _cue(pattern: str) -> "re.Pattern[str]":
    return re.compile(pattern, re.I)


#: Checked in this order; the first that matches gives the stance. ``strong``
#: cues say what the writer is doing in so many words; ``weak`` ones are read
#: from the wording and start with a lower confidence.
_CUES: Tuple[Tuple[str, "re.Pattern[str]", bool], ...] = (
    (Stance.DENIES.value, _cue(r"\b(?:we|contractor|employer|engineer|authority)\b.{0,30}\b(?:deny|denies|denied|reject|rejects|rejected|refute|refutes|refuted)\b|\bis (?:hereby )?(?:denied|rejected|refuted)\b|\b(?:do|does|cannot|can)\s*not accept\b|\bnot acceptable\b|\bstands? rejected\b"), True),
    (Stance.DISPUTES.value, _cue(r"\b(?:dispute[sd]?|disagree[sd]?|contest(?:s|ed)?)\b|\b(?:is|are) (?:factually )?(?:incorrect|not correct|wrong|misconceived|baseless|untenable)\b|\bwithout any basis\b"), True),
    (Stance.RESERVES.value, _cue(r"\breserv(?:e|es|ed|ing)\b.{0,40}\brights?\b|\bwithout prejudice\b"), True),
    (Stance.ADMITS.value, _cue(r"\bwe (?:hereby )?(?:admit|acknowledge|concede)\b|\bit is (?:admitted|acknowledged|conceded)\b|\bwe accept that\b|\bwe regret (?:the|that|our)\b"), True),
    (Stance.NOTIFIES.value, _cue(r"\b(?:hereby|this is to) (?:notify|inform|intimate|give notice)\b|\bgive(?:s)? (?:you )?notice\b|\bnotice is hereby given\b|\bthis (?:letter )?(?:is|constitutes|shall be treated as) (?:a |our )?notice\b|\bwe (?:notify|intimate)\b"), True),
    (Stance.INSTRUCTS.value, _cue(r"\byou are (?:hereby )?(?:instructed|directed|required|advised) to\b|\bwe (?:hereby )?(?:instruct|direct)\b|\bis (?:hereby )?(?:instructed|directed) to\b"), True),
    (Stance.REQUESTS.value, _cue(r"\b(?:we|it is) (?:hereby |once again |again )?request(?:ed)?\b|\byou are (?:hereby |once again )?requested\b|\bkindly\b|\bplease (?:arrange|issue|provide|release|approve|confirm|grant|hand ?over|expedite)\b"), True),
    (Stance.UNDERTAKES.value, _cue(r"\bwe (?:hereby )?(?:undertake|assure|commit)\b|\bwe (?:shall|will) (?:submit|complete|resume|commence|mobili[sz]e|rectify|comply|provide|hand ?over|issue|pay|release)\b"), True),
    (Stance.ALLEGES.value, _cue(r"\b(?:is|are|was|were|being|been) (?:delayed|held up|hindered|obstructed|stopped|suspended)\b|\bdelay(?:s|ed)? (?:by|due to|on account of|attributable to|caused by|in)\b|\bfail(?:ed|ure|s)? (?:to|of|on the part)\b|\b(?:has|have|had) not (?:yet )?(?:been )?(?:provided|handed|issued|released|paid|approved|given|made|received|completed|shifted|cleared)\b|\bnot (?:yet )?(?:been )?(?:handed over|made available|provided|issued|released|paid)\b|\battributable to\b|\bin (?:breach|default|violation)\b|\bbreach of\b|\bhindrance\b|\b(?:are|is) entitled to\b|\bwe (?:hereby )?claim\b|\bcaused by\b|\bon account of\b|\bdue to (?:the |your |non|late|delay)"), False),
)
_STRONG_ALLEGATION = _cue(r"\bfail(?:ed|ure)\b|\bin (?:breach|default)\b|\bbreach of\b|\battributable to\b|\bwe (?:hereby )?claim\b|\bentitled to\b|\bdelay(?:s|ed)? (?:by|due to|on account of|attributable to|caused by)\b")
#: The writer repeats what someone else said. Taken only when the same sentence answers it.
_REPORTED = _cue(
    r"\byou(?:r (?:letter|office|goodself|good self))? (?:have |has |had )?(?:stated|alleged|claimed|contended|mentioned|intimated|informed)\b"
    r"|\bas (?:alleged|claimed|contended|stated) (?:by|in)\b|\byour (?:contention|allegation|claim|statement) that\b"
    r"|\bit (?:has been|is) (?:alleged|contended|claimed) (?:by|in)\b|\bvide your letter\b.{0,80}\b(?:stated|alleged|claimed|contended)\b"
)
_ANSWERING = frozenset({Stance.DENIES.value, Stance.DISPUTES.value, Stance.ADMITS.value})

_EVENT_TYPES: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("extension_of_time", _cue(r"\bextension of time\b|\bEOT\b|\btime for completion\b")),
    ("access_handover", _cue(r"\bhand(?:ing|ed)? ?over\b|\baccess to\b|\bright of way\b|\bROW\b|\bpossession of (?:the )?site\b|\bwork ?front\b|\bencumbrance")),
    ("land_utilities", _cue(r"\butilit(?:y|ies)\b|\bshifting of\b|\bland acquisition\b|\btree cutting\b|\bforest clearance\b")),
    ("drawings_design", _cue(r"\bdrawings?\b|\bGFC\b|\bdesign\b")),
    ("payment", _cue(r"\bpayment\b|\bIPC\b|\binterim payment\b|\binvoice\b|\bbill\b|\bretention\b|\bmobili[sz]ation advance\b")),
    ("variation", _cue(r"\bvariation\b|\bchange of scope\b|\bextra item\b|\badditional work\b|\bdeviation\b")),
    ("suspension", _cue(r"\bsuspen(?:d|sion)\b|\bstoppage\b|\bstop work\b")),
    ("claim", _cue(r"\bnotice of claim\b|\bwe (?:hereby )?claim\b|\badditional (?:cost|payment)\b|\bprolongation\b|\bcompensation\b")),
    ("quality", _cue(r"\bnon-?conformance\b|\bNCR\b|\bdefect|\brectif|\bquality\b")),
    ("approval", _cue(r"\bapproval\b|\bconsent\b|\bno objection\b|\bNOC\b")),
    ("termination", _cue(r"\bterminat")),
    ("progress", _cue(r"\bprogress\b|\bprogramme\b|\bmilestone\b|\bslow\b")),
)


def _classify(sentence: str) -> Optional[Tuple[str, bool]]:
    reported = bool(_REPORTED.search(sentence))
    for stance, pattern, strong in _CUES:
        if not pattern.search(sentence):
            continue
        if reported and stance not in _ANSWERING:
            continue
        if stance == Stance.ALLEGES.value:
            strong = bool(_STRONG_ALLEGATION.search(sentence))
        return stance, strong
    return None


def _event_type(sentence: str) -> Optional[str]:
    for name, pattern in _EVENT_TYPES:
        if pattern.search(sentence):
            return name
    return None


_VERB = {
    Stance.ALLEGES.value: "alleges", Stance.ADMITS.value: "admits", Stance.DENIES.value: "denies",
    Stance.DISPUTES.value: "disputes", Stance.RESERVES.value: "reserves", Stance.REQUESTS.value: "requests",
    Stance.INSTRUCTS.value: "instructs", Stance.UNDERTAKES.value: "undertakes", Stance.NOTIFIES.value: "notifies",
}


def _who(party: Mapping[str, Any]) -> str:
    role = str(party.get("party_role") or "")
    if role and role != PartyRole.UNIDENTIFIED.value:
        return role.capitalize()
    return str(party.get("party_label") or "The writer")


def _proposition(party: Mapping[str, Any], stance: str, sentence: str) -> str:
    """A short restatement that always names whose statement it is. Never shown as the source's words."""
    body = " ".join(sentence.split())
    text = f"{_who(party)} {_VERB.get(stance, 'states')}: {body}"
    return text if len(text) <= 300 else text[:299].rstrip() + "…"


# --------------------------------------------------------------------------- #
# Extraction
# --------------------------------------------------------------------------- #
def _base(document: Mapping[str, Any], page: PageText, start: int, end: int, extractor: str) -> Dict[str, Any]:
    quote = page.text[start:end]
    return {
        "citation": {
            "document_id": str(document["document_id"]),
            "canonical_revision": int(document.get("canonical_revision") or 0),
            "canonical_sha256": document.get("canonical_sha256"),
            "page_number": page.page_number,
            "start": page.start + start,
            "end": page.start + end,
            "page_content_sha256": _sha(page.text),
            "quote_sha256": _sha(quote),
            "quote_len": len(quote),
        },
        "extraction": {
            "extractor_id": extractor,
            "extractor_version": EXTRACTOR_VERSION,
            "run_id": identifiers.run_id(str(document["document_id"]), int(document.get("canonical_revision") or 0),
                                         f"{extractor}@{EXTRACTOR_VERSION}"),
        },
    }


def _statement(document: Mapping[str, Any], page: PageText, start: int, end: int, *, kind: str, stance: Optional[str],
               party: Mapping[str, Any], party_flags: Sequence[str], origin: str, extractor: str, confidence: float,
               event_type: Optional[str], proposition: str, extra_flags: Sequence[str] = ()) -> Dict[str, Any]:
    sentence = page.text[start:end]
    row = _base(document, page, start, end, extractor)
    flags = set(party_flags) | set(extra_flags)
    if page.needs_review:
        flags.add("page_needs_review")
        confidence -= 0.2
    confidence = round(max(0.05, min(0.95, confidence)), 2)
    if confidence < 0.6:
        flags.add("low_confidence")
    row.update({
        "assertion_id": identifiers.assertion_id(
            row["citation"]["document_id"], row["citation"]["canonical_revision"], f"{extractor}@{EXTRACTOR_VERSION}",
            page.page_number, row["citation"]["start"], row["citation"]["end"], kind, event_type),
        "kind": kind,
        "event_type": event_type,
        "dates": find_dates(sentence),
        "asserted_by": dict(party),
        "stance": stance,
        "proposition": proposition,
        "issue_codes": [],
        "origin": origin,
        "confidence": confidence,
        "review_state": ReviewState.UNREVIEWED.value,
        "review_flags": sorted(flags),
        **_mentions(sentence, page.start + start),
    })
    row["extraction"]["method"] = "deterministic" if origin == Origin.RULE.value else "llm"
    return row


def _letter_record(document: Mapping[str, Any], pages: Sequence[PageText], party: Mapping[str, Any],
                   party_flags: Sequence[str]) -> Optional[Dict[str, Any]]:
    """The letter's own act, cited to where its number is written. None when the number is not on a page."""
    number = str(document.get("letter_no") or "").strip()
    if len(number) < 4:
        return None
    for page in pages:
        at = page.text.find(number)
        if at < 0:
            continue
        recipient = str(document.get("recipient") or "").strip()
        dated = str(document.get("letter_date") or "").strip()
        text = f"{_who(party)} issued letter {number}" + (f" dated {dated}" if dated else "") + (
            f" to {recipient}" if recipient else "")
        row = _statement(document, page, at, at + len(number), kind=AssertionKind.RECORD.value, stance=None,
                         party=party, party_flags=party_flags, origin=Origin.RULE.value, extractor=EXTRACTOR_ID,
                         confidence=0.9, event_type="letter_issued", proposition=text[:300])
        if dated:
            row["dates"] = [{"date_type": "document", "value": dated[:10] if re.match(r"\d{4}-\d{2}-\d{2}", dated) else None,
                             "text_as_written": dated[:120], "precision": "exact"}]
        return row
    return None


def extract_statements(document: Mapping[str, Any], pages: Sequence[PageText],
                       party_roles: Iterable[Mapping[str, Any]] = ()) -> Dict[str, Any]:
    """The statements of one letter by the rules, in page order.

    ``document`` gives ``document_id``, ``canonical_revision``, ``canonical_sha256``, ``sender`` and, where
    known, ``recipient``, ``letter_no`` and ``letter_date``. Returns
    ``{"statements": [...], "truncated": bool, "sender": {...}}``.
    """
    party, party_flags = resolve_party(document.get("sender"), list(party_roles))
    statements: List[Dict[str, Any]] = []
    record = _letter_record(document, pages, party, party_flags)
    if record:
        statements.append(record)
    truncated = False
    for page in pages:
        for raw_start, raw_end in _sentences(page.text):
            start, end = _trim(page.text, raw_start, raw_end)
            sentence = page.text[start:end]
            if not (_MIN_LEN <= len(sentence) <= _MAX_LEN) or _SKIP_LINE.match(sentence):
                continue
            found = _classify(sentence)
            if not found:
                continue
            stance, strong = found
            if len(statements) >= MAX_STATEMENTS:
                truncated = True
                break
            confidence = (0.8 if strong else 0.55) + (0.05 if _DATE.search(sentence) else 0.0)
            extra = ["admission_needs_review"] if stance == Stance.ADMITS.value else []
            statements.append(_statement(
                document, page, start, end, kind=AssertionKind.POSITION.value, stance=stance, party=party,
                party_flags=party_flags, origin=Origin.RULE.value, extractor=EXTRACTOR_ID, confidence=confidence,
                event_type=_event_type(sentence), proposition=_proposition(party, stance, sentence), extra_flags=extra,
            ))
        if truncated:
            break
    return {"statements": statements, "truncated": truncated, "sender": {**party, "flags": list(party_flags)}}


# --------------------------------------------------------------------------- #
# Model proposals
# --------------------------------------------------------------------------- #
_SPACE = re.compile(r"\s+")


def _locate(page_text: str, quote: str) -> Optional[Tuple[int, int]]:
    """Where the quoted words are on the page; line breaks and runs of spaces may differ. None if absent."""
    wanted = _SPACE.sub(" ", quote).strip()
    if len(wanted) < _MIN_LEN:
        return None
    at = page_text.find(wanted)
    if at >= 0:
        return at, at + len(wanted)
    pattern = r"\s+".join(re.escape(word) for word in wanted.split(" "))
    match = re.search(pattern, page_text)
    return (match.start(), match.end()) if match else None


def accept_model_proposals(document: Mapping[str, Any], pages: Sequence[PageText],
                           proposals: Iterable[Mapping[str, Any]], party_roles: Iterable[Mapping[str, Any]] = (), *,
                           model: Optional[str] = None, prompt_version: Optional[str] = None,
                           already: Iterable[Mapping[str, Any]] = ()) -> Dict[str, Any]:
    """Keep the model's proposals whose quoted words are on the page they cite. Drop and count the rest.

    A proposal gives ``page_number``, ``quote`` and ``stance`` (and may give ``event_type``). Its place is
    taken from the page. It is always a ``position`` of the letter's writer: a model cannot propose a
    record, a party other than the writer, or any standing. A place the rules already took is left alone.
    """
    party, party_flags = resolve_party(document.get("sender"), list(party_roles))
    by_number = {page.page_number: page for page in pages}
    taken = {(row["citation"]["page_number"], row["citation"]["start"], row["citation"]["end"]) for row in already}
    stances = {item.value for item in Stance}
    kept: List[Dict[str, Any]] = []
    dropped: Dict[str, int] = {}

    def drop(reason: str) -> None:
        dropped[reason] = dropped.get(reason, 0) + 1

    for proposal in proposals:
        if len(kept) >= MAX_STATEMENTS:
            drop("over_limit")
            continue
        try:
            page = by_number.get(int(proposal.get("page_number")))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            page = None
        stance = str(proposal.get("stance") or "").lower()
        if page is None:
            drop("page_not_in_document")
            continue
        if stance not in stances:
            drop("stance_not_recognised")
            continue
        place = _locate(page.text, str(proposal.get("quote") or ""))
        if place is None or place[1] - place[0] > _MAX_LEN:
            drop("quote_not_on_cited_page")
            continue
        start, end = place
        if (page.page_number, page.start + start, page.start + end) in taken:
            drop("already_taken_by_rule")
            continue
        taken.add((page.page_number, page.start + start, page.start + end))
        sentence = page.text[start:end]
        event_type = str(proposal.get("event_type") or "")[:80] or _event_type(sentence)
        extra = ["admission_needs_review"] if stance == Stance.ADMITS.value else []
        row = _statement(document, page, start, end, kind=AssertionKind.POSITION.value, stance=stance, party=party,
                         party_flags=party_flags, origin=Origin.AI_MODEL.value, extractor=MODEL_EXTRACTOR_ID,
                         confidence=0.6, event_type=event_type, proposition=_proposition(party, stance, sentence),
                         extra_flags=extra)
        row["extraction"].update({"model": model, "prompt_version": prompt_version})
        kept.append(row)
    return {"statements": kept, "dropped": dropped}

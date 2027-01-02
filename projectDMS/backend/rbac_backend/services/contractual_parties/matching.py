"""Who a sender or recipient written on a letter is, among the project's contractual parties.

Pure functions; nothing here reads or writes a database.

Three outcomes, and only three:

``matched``     the text is, after case, punctuation and company suffixes are
                removed, one of the names the project has registered for
                exactly one party. Nothing is guessed.
``proposed``    the text is close to a registered name (scan damage, a missing
                word, an abbreviation, an email domain) or is registered for
                more than one party. A person confirms or corrects it; until
                then the document has no resolved party.
``unresolved``  nothing registered is close.

A role is never read from the text. It comes from the party record a name
resolves to, and from that record's appointments on the letter's date. The
words "Employer" or "Contractor" in a sender line, the kind of upload, and the
role of the account that uploaded it decide nothing.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from difflib import SequenceMatcher
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ...models.event_register import PartyRole, ReviewState
from ..event_register.statements import normalise_party

__all__ = [
    "MATCHED",
    "PROPOSED",
    "UNRESOLVED",
    "MATCHER_VERSION",
    "identify",
    "is_active",
    "names_of",
    "role_on",
    "roles_on",
]

MATCHED, PROPOSED, UNRESOLVED = "matched", "proposed", "unresolved"
MATCHER_VERSION = "party_names.v1"

#: A name at least this close to a registered one is put to a person as a proposal.
PROPOSAL_FLOOR = 0.82
#: The runner-up must be this far behind for a single proposal; otherwise every close party is listed.
CLEAR_LEAD = 0.05
MAX_CANDIDATES = 5
#: Shorter than this, a normalised name is matched exactly or not at all: "abc" is close to too many things.
MIN_FUZZY_LENGTH = 5

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_CHECKED = {ReviewState.REVIEWED.value, ReviewState.VERIFIED.value}


def _as_date(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def is_active(party: Mapping[str, Any]) -> bool:
    """Records written before the field existed are active."""
    return party.get("active") is not False


def names_of(party: Mapping[str, Any]) -> List[str]:
    """Every name the party answers to, as registered."""
    names = [party.get("party_label"), party.get("short_name"), party.get("abbreviation"), *(party.get("aliases") or [])]
    seen: Set[str] = set()
    out: List[str] = []
    for name in names:
        text = " ".join(str(name or "").split())
        if text and text.lower() not in seen:
            seen.add(text.lower())
            out.append(text)
    return out


def _normal_names(party: Mapping[str, Any]) -> Set[str]:
    # The key is a name too: records made before this module matched on it.
    return {normal for normal in (normalise_party(name) for name in [party.get("party_key"), *names_of(party)]) if normal}


def roles_on(party: Mapping[str, Any], on: Any = None) -> List[Dict[str, Any]]:
    """The appointments of the party in force on a date (today's record when no date is known).

    An appointment with no dates is in force throughout. A party with no
    appointments has its primary role only.
    """
    day = _as_date(on)
    out: List[Dict[str, Any]] = []
    for item in party.get("appointments") or []:
        if item.get("active") is False:
            continue
        start, end = _as_date(item.get("effective_from")), _as_date(item.get("effective_to"))
        if day is not None and ((start and day < start) or (end and day > end)):
            continue
        out.append({"appointment_id": item.get("appointment_id"), "role": item.get("role"),
                    "authority": item.get("authority"), "document_ids": list(item.get("document_ids") or [])})
    return out


def role_on(party: Mapping[str, Any], on: Any = None) -> Tuple[str, List[str]]:
    """``(role, flags)``: the role the party held on a date.

    The primary role when it is among the appointments in force, or when the
    party has none recorded. When appointments are recorded and none was in
    force on the date, the role is not assumed from a different period: the
    primary role is returned with the flag ``outside_appointment_dates``.
    """
    primary = str(party.get("party_role") or PartyRole.UNIDENTIFIED.value)
    recorded = [item for item in party.get("appointments") or [] if item.get("active") is not False]
    if not recorded:
        return primary, []
    current = [str(item.get("role")) for item in roles_on(party, on)]
    if not current:
        return primary, ["outside_appointment_dates"]
    # One organisation can hold two roles at once (an Employer whose officer is the Engineer). The
    # name on a letter does not say in which capacity it was written: a person sets that per letter.
    return (primary if primary in current else current[0]), (["several_roles_held"] if len(set(current)) > 1 else [])


def roles_held(party: Mapping[str, Any]) -> Set[str]:
    """Every role a person registered for the party, at any date."""
    held = {str(item.get("role")) for item in party.get("appointments") or [] if item.get("active") is not False}
    held.add(str(party.get("party_role") or PartyRole.UNIDENTIFIED.value))
    return held - {PartyRole.UNIDENTIFIED.value}


def _reference(value: Any) -> str:
    return "".join(ch for ch in str(value or "").upper() if ch.isalnum())


def letter_number_owners(letter_no: Any, parties: Iterable[Mapping[str, Any]]) -> Set[str]:
    """The parties whose registered letter number prefix the number starts with (longest prefix wins)."""
    number = _reference(letter_no)
    best, owners = 0, set()
    for row in parties:
        for prefix in row.get("letter_number_prefixes") or []:
            normal = _reference(prefix)
            if normal and number.startswith(normal):
                if len(normal) > best:
                    best, owners = len(normal), {str(row.get("party_key"))}
                elif len(normal) == best:
                    owners.add(str(row.get("party_key")))
    return owners


def _domain(text: Any) -> Optional[str]:
    found = _EMAIL.search(str(text or ""))
    return found.group(1).lower() if found else None


def _closeness(wanted: str, name: str) -> float:
    """How close two normalised names are, 0 to 1. Whole-word containment counts for an abbreviation-free short form."""
    if not wanted or not name:
        return 0.0
    ratio = SequenceMatcher(None, wanted, name).ratio()
    a, b = wanted.split(), name.split()
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    # Every word of the shorter name is a word of the longer one, in order, and it is not a single common word.
    if len(short) >= 2 and len(" ".join(short)) >= MIN_FUZZY_LENGTH:
        position = 0
        for word in short:
            try:
                position = long.index(word, position) + 1
            except ValueError:
                break
        else:
            ratio = max(ratio, 0.9)
    # The same letters with the spaces in other places: "GUL SAM" and "GULSAM".
    if wanted.replace(" ", "") == name.replace(" ", ""):
        ratio = max(ratio, 0.97)
    return ratio


def _candidate(party: Mapping[str, Any], score: float, method: str, matched_name: Optional[str], on: Any) -> Dict[str, Any]:
    role, flags = role_on(party, on)
    return {
        "party_key": str(party.get("party_key")),
        "party_label": party.get("party_label"),
        "party_role": role,
        "score": round(float(score), 3),
        "method": method,
        "matched_name": matched_name,
        "active": is_active(party),
        "flags": flags,
    }


def identify(label: Any, parties: Iterable[Mapping[str, Any]], *, on: Any = None,
             email: Any = None) -> Dict[str, Any]:
    """Match one sender or recipient text against the project's parties.

    ``on`` is the letter's date, for the role in force then. ``email`` is any
    text that may hold the correspondent's address; a registered domain can
    support a proposal and can never resolve a party by itself.

    The result always carries ``original`` exactly as given: the text on the
    document is not replaced by the registered name anywhere.
    """
    rows = list(parties)
    original = None if label is None else str(label)
    wanted = normalise_party(label)
    result: Dict[str, Any] = {
        "original": original, "normalised": wanted, "state": UNRESOLVED, "party_key": None, "party_label": None,
        "party_role": PartyRole.UNIDENTIFIED.value, "method": None, "score": None, "candidates": [], "flags": [],
        "matcher": MATCHER_VERSION,
    }
    if not wanted and not _domain(email):
        result["flags"] = ["no_name_on_document"]
        return result

    exact = [row for row in rows if wanted and wanted in _normal_names(row)]
    keys = {str(row.get("party_key")) for row in exact}
    if len(keys) == 1:
        row = exact[0]
        role, flags = role_on(row, on)
        if role == PartyRole.UNIDENTIFIED.value:
            flags.append("role_not_set")
        elif str(row.get("review_state") or "") not in _CHECKED:
            flags.append("party_role_unreviewed")
        if not is_active(row):
            flags.append("party_inactive")
        result.update(state=MATCHED, party_key=str(row.get("party_key")), party_label=row.get("party_label"),
                      party_role=role, method="registered_name", score=1.0, flags=flags,
                      candidates=[_candidate(row, 1.0, "registered_name", original, on)])
        return result
    if len(keys) > 1:
        result.update(state=PROPOSED, method="registered_name", flags=["ambiguous_party"],
                      candidates=[_candidate(row, 1.0, "registered_name", original, on) for row in exact][:MAX_CANDIDATES])
        return result

    scored: List[Tuple[float, str, Optional[str], Mapping[str, Any]]] = []
    domain = _domain(email) or _domain(label)
    for row in rows:
        best, best_name = 0.0, None
        if len(wanted) >= MIN_FUZZY_LENGTH:
            for name in names_of(row):
                normal = normalise_party(name)
                if len(normal) < MIN_FUZZY_LENGTH:
                    continue
                score = _closeness(wanted, normal)
                if score > best:
                    best, best_name = score, name
        method = "close_spelling"
        domains = {str(item).lower().lstrip("@") for item in row.get("email_domains") or []}
        if domain and domain in domains:
            # A domain supports a proposal; a shared or forwarded address must not decide who wrote a letter.
            best, method = max(best, 0.9), ("email_domain" if best < PROPOSAL_FLOOR else "close_spelling_and_email_domain")
            best_name = best_name or domain
        if best >= PROPOSAL_FLOOR:
            scored.append((best, method, best_name, row))
    if not scored:
        return result
    scored.sort(key=lambda item: (-item[0], str(item[3].get("party_key"))))
    top = scored[0][0]
    close = [item for item in scored if top - item[0] < CLEAR_LEAD][:MAX_CANDIDATES]
    result.update(
        state=PROPOSED, method=close[0][1], score=round(top, 3),
        flags=["ambiguous_party"] if len(close) > 1 else [],
        candidates=[_candidate(row, score, method, name, on) for score, method, name, row in close],
    )
    return result


def spellings(documents: Sequence[Mapping[str, Any]]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """Group the sender and recipient texts of documents by side and normalised form."""
    out: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for document in documents:
        for side, field in (("sender", "from"), ("recipient", "to")):
            label = document.get(field)
            normal = normalise_party(label)
            if not normal:
                continue
            entry = out.setdefault((side, normal), {"side": side, "normalised": normal, "as_written": {}, "letters": 0})
            text = " ".join(str(label).split())[:300]
            entry["as_written"][text] = entry["as_written"].get(text, 0) + 1
            entry["letters"] += 1
    return out

"""A contract's own order of priority, and what a clause says once amended.

Two questions a drafter asks of a contract, answered from records and never
from a rule built into this code:

* *Which document prevails?* A :class:`PrecedenceProfile` holds the order of
  priority exactly as one contract states it (its own lettering, gaps and all)
  and is configured per project. Nothing here knows any contract's order.
* *What does this clause require now?* :func:`effective_provisions` sets a
  General Conditions clause beside the Special Conditions items that touch it,
  one answer per part of the Special Conditions. Parts are never merged and
  none prevails over another: which part governs depends on the work a matter
  concerns, and where that is not settled the answer says so.

Everything returned is a reading for a person to confirm. An effect the
document does not state is reported as unstated, never guessed.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from enum import Enum

from .document_structure import ModificationEffect

__all__ = [
    "DisciplineRule",
    "EffectiveProvision",
    "EffectiveStatus",
    "Modification",
    "PrecedenceEntry",
    "PrecedenceError",
    "PrecedenceProfile",
    "applicable_parts",
    "clean_profile_fields",
    "effective_provisions",
    "order_statement",
]


class PrecedenceError(ValueError):
    """The profile cannot answer, and says why. Never a silent default."""


@dataclass(frozen=True)
class PrecedenceEntry:
    #: The contract's own marker, verbatim: "(a)", "(g)" ... Gaps are kept.
    label: str
    #: The document as the contract names it.
    name: str
    #: The classes of stored document this entry covers ("special_conditions",
    #: "general_conditions", "employers_requirements" ...). Empty when the
    #: document is not held in the system.
    document_classes: tuple[str, ...] = ()


@dataclass(frozen=True)
class PrecedenceProfile:
    """One contract's order of priority, highest first, as the contract states it."""

    organization_id: str
    project_id: str
    contract_id: str
    #: Where the order is stated ("GCC Sub-Clause 1.5, Vol-2, PDF page 13").
    source_reference: str
    entries: tuple[PrecedenceEntry, ...]
    #: The contract's instruction for a discrepancy, verbatim when it has one.
    discrepancy_rule: str = ""
    #: False until a person has confirmed the order against the contract.
    confirmed: bool = False

    def __post_init__(self) -> None:
        labels = [entry.label for entry in self.entries]
        if len(labels) != len(set(labels)):
            raise PrecedenceError("an order of priority cannot repeat a marker")
        seen: dict[str, str] = {}
        for entry in self.entries:
            for document_class in entry.document_classes:
                if document_class in seen:
                    raise PrecedenceError(
                        f"document class {document_class!r} is placed twice "
                        f"({seen[document_class]} and {entry.label})"
                    )
                seen[document_class] = entry.label

    def rank(self, document_class: str) -> int | None:
        """Position in the order, 0 highest; None when the order does not place it."""
        for index, entry in enumerate(self.entries):
            if document_class in entry.document_classes:
                return index
        return None

    def entry_for(self, document_class: str) -> PrecedenceEntry | None:
        rank = self.rank(document_class)
        return None if rank is None else self.entries[rank]

    def compare(self, first: str, second: str) -> int | None:
        """-1 when ``first`` prevails, 1 when ``second`` does, 0 when level.

        None when the order does not place one of them: that is a matter for
        review, not something to settle by leaving one out.
        """
        a, b = self.rank(first), self.rank(second)
        if a is None or b is None:
            return None
        return -1 if a < b else (1 if a > b else 0)


def clean_profile_fields(
    *,
    organization_id: str,
    project_id: str,
    contract_id: str,
    source_reference: str,
    entries: Sequence[Mapping[str, object]],
    discrepancy_rule: str = "",
    discipline_rules: Sequence[Mapping[str, object]] | None = None,
) -> dict[str, Any]:
    """An order of priority as typed by a person, made ready to store.

    One set of rules for every way an order reaches the record (first
    recording, a proposed change). Raises :class:`PrecedenceError` with a
    sentence a person can act on; changes nothing about the wording.
    """
    reference = (source_reference or "").strip()
    if not reference:
        raise PrecedenceError("Say where the contract states its order of priority")
    if not entries:
        raise PrecedenceError("An order of priority needs at least one entry")
    clean_entries: list[dict[str, Any]] = []
    for entry in entries:
        label = str(entry.get("label") or "").strip()
        name = str(entry.get("name") or "").strip()
        if not label or not name:
            raise PrecedenceError("Every entry needs the contract's marker and the document's name")
        raw_classes = entry.get("document_classes") or []
        classes = [str(c).strip() for c in (raw_classes if isinstance(raw_classes, (list, tuple)) else []) if str(c).strip()]
        clean_entries.append({"label": label, "name": name, "document_classes": classes})
    rules: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rule in discipline_rules or []:
        discipline = str(rule.get("discipline") or "").strip().lower()
        part = str(rule.get("special_conditions_part") or "").strip()
        if not discipline or not part:
            raise PrecedenceError("Every discipline rule names a discipline and a part")
        if discipline in seen:
            raise PrecedenceError(f"discipline {discipline!r} is given two rules")
        seen.add(discipline)
        rules.append(
            {
                "discipline": discipline,
                "special_conditions_part": part,
                "description": str(rule.get("description") or "").strip(),
            }
        )
    # Building the profile runs its own checks (repeated marker, class placed twice).
    PrecedenceProfile(
        organization_id=organization_id,
        project_id=project_id,
        contract_id=contract_id,
        source_reference=reference,
        entries=tuple(
            PrecedenceEntry(str(e["label"]), str(e["name"]), tuple(e["document_classes"]))
            for e in clean_entries
        ),
        discrepancy_rule=discrepancy_rule or "",
    )
    return {
        "source_reference": reference,
        "entries": clean_entries,
        "discrepancy_rule": (discrepancy_rule or "").strip(),
        "discipline_rules": rules,
    }


def order_statement(profile: PrecedenceProfile) -> str:
    """The order in one line, highest first, in the contract's own markers and names."""
    return "; ".join(f"{entry.label} {entry.name}" for entry in profile.entries)


@dataclass(frozen=True)
class DisciplineRule:
    """Project configuration: which part of the Special Conditions a kind of work reads."""

    discipline: str
    special_conditions_part: str
    description: str = ""


def applicable_parts(
    rules: Sequence[DisciplineRule], disciplines: Iterable[str]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The parts to read for a matter, and the disciplines no rule covers.

    No discipline given means the matter is contract-wide or undetermined:
    every configured part is returned, to be evaluated separately. A discipline
    with no rule is returned in the second tuple so the caller can flag it; it
    is never mapped to a part by guess.
    """
    wanted = [d.strip().lower() for d in disciplines if d and d.strip()]
    by_discipline = {
        rule.discipline.strip().lower(): rule.special_conditions_part for rule in rules
    }
    all_parts = tuple(dict.fromkeys(rule.special_conditions_part for rule in rules))
    if not wanted:
        return all_parts, ()
    parts: list[str] = []
    unknown: list[str] = []
    for discipline in dict.fromkeys(wanted):
        part = by_discipline.get(discipline)
        if part is None:
            unknown.append(discipline)
        elif part not in parts:
            parts.append(part)
    return tuple(parts), tuple(unknown)


@dataclass(frozen=True)
class Modification:
    """One Special Conditions item touching a General Conditions clause."""

    part: str | None
    item_no: str
    base_clause_no: str
    effect: ModificationEffect
    effect_phrase: str
    text: str
    page_start: int
    page_end: int
    #: True once a person has confirmed this reading of the item.
    verified: bool = False


class EffectiveStatus(str, Enum):
    UNCHANGED = "unchanged"
    SUPPLEMENTED = "supplemented"
    PARTIALLY_MODIFIED = "partially_modified"
    SUBSTITUTED = "substituted"
    DELETED = "deleted"
    #: The part says the clause does not apply.
    NOT_APPLICABLE = "not_applicable"
    #: The readings cannot be combined into one answer without a person.
    NEEDS_REVIEW = "needs_review"


_STATUS_BY_EFFECT: Mapping[ModificationEffect, EffectiveStatus] = {
    ModificationEffect.DELETES: EffectiveStatus.DELETED,
    ModificationEffect.DISAPPLIES: EffectiveStatus.NOT_APPLICABLE,
    ModificationEffect.SUBSTITUTES: EffectiveStatus.SUBSTITUTED,
    ModificationEffect.PARTIALLY_MODIFIES: EffectiveStatus.PARTIALLY_MODIFIED,
    ModificationEffect.SUPPLEMENTS: EffectiveStatus.SUPPLEMENTED,
    ModificationEffect.READ_WITH: EffectiveStatus.SUPPLEMENTED,
}


@dataclass(frozen=True)
class EffectiveProvision:
    """A General Conditions clause as one part of the Special Conditions leaves it.

    Both wordings are kept. The base text is never rewritten: for a partial
    modification the amended passage is not spliced in, because which words
    the amendment displaces is a reading of the contract.
    """

    base_clause_no: str
    part: str | None
    status: EffectiveStatus
    #: Whether the base wording still applies at all under this part.
    base_text_applies: bool
    modifications: tuple[Modification, ...]
    review_reasons: tuple[str, ...] = field(default=())

    @property
    def needs_review(self) -> bool:
        return bool(self.review_reasons)


def _for_part(
    base_clause_no: str, part: str | None, items: Sequence[Modification]
) -> EffectiveProvision:
    if not items:
        return EffectiveProvision(
            base_clause_no=base_clause_no,
            part=part,
            status=EffectiveStatus.UNCHANGED,
            base_text_applies=True,
            modifications=(),
        )
    reasons: list[str] = []
    statuses: list[EffectiveStatus] = []
    for item in items:
        status = _STATUS_BY_EFFECT.get(item.effect)
        if status is None:
            reasons.append(
                f"item {item.item_no} does not state how it affects clause {base_clause_no}"
            )
        else:
            statuses.append(status)
        if not item.verified:
            reasons.append(f"item {item.item_no} has not been verified")

    distinct = list(dict.fromkeys(statuses))
    whole = {
        EffectiveStatus.DELETED,
        EffectiveStatus.SUBSTITUTED,
        EffectiveStatus.NOT_APPLICABLE,
    }
    if len(items) > 1 and whole & set(distinct):
        # A deletion or whole replacement beside any other item on the same
        # clause cannot be ordered by this code.
        reasons.append(
            f"{len(items)} items of the same part touch clause {base_clause_no}, "
            "one of them replacing or deleting it"
        )
        status = EffectiveStatus.NEEDS_REVIEW
    elif not distinct:
        status = EffectiveStatus.NEEDS_REVIEW
    elif len(distinct) == 1:
        status = distinct[0]
    else:
        # Additions and partial changes together: the stronger describes the clause.
        status = (
            EffectiveStatus.PARTIALLY_MODIFIED
            if EffectiveStatus.PARTIALLY_MODIFIED in distinct
            else distinct[0]
        )

    base_applies = status not in whole
    return EffectiveProvision(
        base_clause_no=base_clause_no,
        part=part,
        status=status,
        base_text_applies=base_applies,
        modifications=tuple(items),
        review_reasons=tuple(dict.fromkeys(reasons)),
    )


def effective_provisions(
    base_clause_no: str,
    modifications: Iterable[Modification],
    parts: Sequence[str | None],
) -> list[EffectiveProvision]:
    """One answer per requested part, in the order requested.

    ``parts`` are the parts of the Special Conditions the matter reads (see
    :func:`applicable_parts`). An item of a part not requested is left out; an
    item whose part is unknown is reported under every part with a reason,
    because leaving it out could hide an amendment.
    """
    # A "NOT USED" item and a preamble change no clause.
    inert = (ModificationEffect.NOT_USED, ModificationEffect.PREAMBLE)
    relevant = [
        m
        for m in modifications
        if m.base_clause_no == base_clause_no and m.effect not in inert
    ]
    unplaced = [m for m in relevant if m.part is None]
    results: list[EffectiveProvision] = []
    for part in parts:
        own = [m for m in relevant if m.part is not None and m.part == part]
        provision = _for_part(base_clause_no, part, own + unplaced)
        if unplaced:
            extra = tuple(
                f"item {m.item_no} is not assigned to a part of the Special Conditions"
                for m in unplaced
            )
            provision = EffectiveProvision(
                base_clause_no=provision.base_clause_no,
                part=provision.part,
                status=provision.status,
                base_text_applies=provision.base_text_applies,
                modifications=provision.modifications,
                review_reasons=tuple(dict.fromkeys(provision.review_reasons + extra)),
            )
        results.append(provision)
    return results

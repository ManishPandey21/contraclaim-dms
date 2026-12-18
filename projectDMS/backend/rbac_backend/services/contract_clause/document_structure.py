"""Read the structure of a conditions-of-contract file: its parts and SCC items.

One uploaded file often binds several contractual documents together - the
General Conditions, one or more parts of the Special Conditions, and the forms
scheduled to them. Each of those has its own place in the contract's order of
priority, so a clause cannot be classified by the file it came from.

This module is pure text reading. It proposes; it decides nothing:

* :func:`propose_sections` reads page headings and proposes which pages belong
  to which part. A person confirms the proposal before anything relies on it.
* :func:`parse_special_condition_items` reads the numbered items of a Special
  Conditions part and says, in the document's own words, which General
  Conditions clause each one touches and how.

Nothing here knows a project, a contract or a discipline. The meaning of
"Part 1" (for example civil works) is taken from the document's own divider
page and kept as text; which part applies to which work is project
configuration, held elsewhere.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from enum import Enum

__all__ = [
    "ModificationEffect",
    "ProposedSection",
    "SectionKind",
    "SpecialConditionItem",
    "classify_effect",
    "parse_special_condition_items",
    "propose_sections",
]


class SectionKind(str, Enum):
    COVER = "cover"
    CONTENTS = "contents"
    GENERAL_CONDITIONS = "general_conditions"
    SPECIAL_CONDITIONS = "special_conditions"
    SCHEDULE = "schedule"
    UNCLASSIFIED = "unclassified"


@dataclass(frozen=True)
class ProposedSection:
    """A run of pages proposed as one part of the file."""

    kind: SectionKind
    page_start: int
    page_end: int
    #: The heading line that opened the section, verbatim. The basis a reviewer
    #: checks the proposal against.
    heading: str
    #: "1", "2" ... for a numbered part of the Special Conditions; else None.
    part: str | None = None
    #: What the document says the part is for ("for Civil works ..."), verbatim.
    part_scope: str | None = None
    #: The part or conditions this section belongs to, for contents and schedules.
    parent_kind: SectionKind | None = None
    parent_part: str | None = None
    #: "Schedule 1", "Schedule 1 A" ... for a schedule.
    label: str | None = None


class ModificationEffect(str, Enum):
    """How a Special Conditions item affects the General Conditions clause."""

    DELETES = "deletes"
    SUBSTITUTES = "substitutes"
    PARTIALLY_MODIFIES = "partially_modifies"
    SUPPLEMENTS = "supplements"
    READ_WITH = "read_with"
    ADDITIONAL = "additional_clause"
    #: The item gives text and no word saying what it does to the base clause.
    UNSTATED = "unstated"


@dataclass(frozen=True)
class SpecialConditionItem:
    """One numbered item of a Special Conditions part."""

    item_no: str
    #: The General Conditions clause the heading names; None for an additional clause.
    base_clause_no: str | None
    title: str
    effect: ModificationEffect
    #: The words the effect was read from, verbatim; empty when unstated.
    effect_phrase: str
    page_start: int
    page_end: int
    text: str
    #: Other General Conditions clauses the body names as modified, with effect.
    further_effects: tuple[tuple[str, ModificationEffect, str], ...] = field(default=())
    #: Always true: the reading is a proposal for a person to confirm.
    human_review_required: bool = True


# --------------------------------------------------------------------------- #
# Sections
# --------------------------------------------------------------------------- #

_GCC_RE = re.compile(r"^\s*general\s+conditions\s+of\s+contract\b", re.IGNORECASE)
_SCC_RE = re.compile(
    r"^\s*(?:special|particular)\s+conditions\s+of\s+contract\b", re.IGNORECASE
)
_PART_RE = re.compile(
    r"^\s*part\s*[-\u2013]?\s*(\d+|[ivx]+)\s*[:\-\u2013]?\s*(.*)$", re.IGNORECASE
)
_CONTENTS_RE = re.compile(
    r"^\s*(?:table\s+of\s+contents|contents|list\s+of\s+schedules)\s*$", re.IGNORECASE
)
_SCHEDULE_RE = re.compile(
    r"^\s*schedule\s*[-\u2013]?\s*(\d+)\s*([A-Za-z])?\s*$", re.IGNORECASE
)
_VOLUME_RE = re.compile(r"^\s*volume\s*[-\u2013]?\s*\w+\s*$", re.IGNORECASE)


def _head_lines(text: str, limit: int = 6) -> list[str]:
    lines = [line.strip() for line in (text or "").splitlines()]
    return [line for line in lines if line][:limit]


def _read_page(text: str) -> dict:
    """What the first lines of one page say it opens. No state, no guessing."""
    head = _head_lines(text)
    found: dict = {"head": head}
    if not head:
        return found
    for index, line in enumerate(head):
        if _CONTENTS_RE.match(line):
            found["contents"] = line
        schedule = _SCHEDULE_RE.match(line)
        if schedule and "schedule" not in found:
            number, suffix = schedule.group(1), schedule.group(2)
            found["schedule"] = f"Schedule {number}" + (
                f" {suffix.upper()}" if suffix else ""
            )
            found["schedule_heading"] = line
        if _GCC_RE.match(line) and "gcc" not in found:
            found["gcc"] = line
        if _SCC_RE.match(line) and "scc" not in found:
            found["scc"] = line
            for follower in head[index + 1 : index + 3]:
                part = _PART_RE.match(follower)
                if part:
                    found["part"] = part.group(1)
                    found["part_scope"] = part.group(2).strip() or None
                    break
    # A cover names more than one set of conditions at once.
    found["cover"] = bool(found.get("gcc") and found.get("scc"))
    return found


def propose_sections(pages: Iterable[tuple[int, str]]) -> list[ProposedSection]:
    """Propose the parts of a file from its page headings.

    ``pages`` is ``(page_no, text)`` in any order. The result covers every page
    exactly once, in page order. A page that opens nothing continues the
    section before it. Text conditions start where a divider or running heading
    says so; a contents page or a schedule title page starts its own section and
    is attached to the conditions it sits in.
    """
    ordered = sorted(
        ((int(no), text or "") for no, text in pages), key=lambda item: item[0]
    )
    sections: list[dict] = []
    conditions_kind: SectionKind | None = None
    conditions_part: str | None = None
    conditions_scope: str | None = None

    def open_section(page_no: int, **values: object) -> None:
        sections.append({"page_start": page_no, "page_end": page_no, **values})

    for page_no, text in ordered:
        read = _read_page(text)
        head = read["head"]
        current = sections[-1] if sections else None

        if read.get("cover"):
            open_section(page_no, kind=SectionKind.COVER, heading=" / ".join(head[:3]))
            conditions_kind = None
            conditions_part = conditions_scope = None
            continue

        if read.get("scc"):
            part = read.get("part")
            starts_new_part = conditions_kind is not SectionKind.SPECIAL_CONDITIONS or (
                part is not None and part != conditions_part
            )
            if starts_new_part:
                conditions_kind = SectionKind.SPECIAL_CONDITIONS
                conditions_part = part
                conditions_scope = read.get("part_scope")
                open_section(
                    page_no,
                    kind=SectionKind.SPECIAL_CONDITIONS,
                    heading=read["scc"],
                    part=conditions_part,
                    part_scope=conditions_scope,
                )
                continue
        elif read.get("gcc") and conditions_kind is not SectionKind.GENERAL_CONDITIONS:
            conditions_kind = SectionKind.GENERAL_CONDITIONS
            conditions_part = conditions_scope = None
            if read.get("contents"):
                open_section(
                    page_no,
                    kind=SectionKind.CONTENTS,
                    heading=read["contents"],
                    parent_kind=conditions_kind,
                )
            else:
                open_section(
                    page_no, kind=SectionKind.GENERAL_CONDITIONS, heading=read["gcc"]
                )
            continue

        if read.get("schedule"):
            label = read["schedule"]
            if not (
                current
                and current.get("kind") is SectionKind.SCHEDULE
                and current.get("label") == label
            ):
                open_section(
                    page_no,
                    kind=SectionKind.SCHEDULE,
                    heading=read["schedule_heading"],
                    label=label,
                    parent_kind=conditions_kind,
                    parent_part=conditions_part,
                )
                continue

        if read.get("contents") and not (
            current and current.get("kind") is SectionKind.CONTENTS
        ):
            open_section(
                page_no,
                kind=SectionKind.CONTENTS,
                heading=read["contents"],
                parent_kind=conditions_kind,
                parent_part=conditions_part,
            )
            continue

        if current is None:
            open_section(
                page_no, kind=SectionKind.UNCLASSIFIED, heading=head[0] if head else ""
            )
            continue

        # A page that opens nothing. After contents, the conditions' own text
        # resumes; a contents table has no running heading to say so, so the
        # first page that is not a contents page ends it.
        if current["kind"] is SectionKind.CONTENTS and not read.get("contents"):
            is_contents_continuation = _looks_like_contents(text)
            if not is_contents_continuation and conditions_kind is not None:
                open_section(
                    page_no,
                    kind=conditions_kind,
                    heading=head[0] if head else "",
                    part=conditions_part,
                    part_scope=conditions_scope,
                )
                continue
        current["page_end"] = page_no

    return [ProposedSection(**section) for section in _merge_adjacent(sections)]


_DOT_LEADER_RE = re.compile(r"\.{4,}\s*\d+\s*$")
_ENDS_IN_PAGE_NO_RE = re.compile(r"\s\d{1,3}\s*$")


def _looks_like_contents(text: str) -> bool:
    """Most lines end in a page number: a contents table, not clause text."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if len(lines) < 5:
        return False
    hits = sum(
        1
        for line in lines
        if _DOT_LEADER_RE.search(line) or _ENDS_IN_PAGE_NO_RE.search(line)
    )
    return hits / len(lines) >= 0.6


def _merge_adjacent(sections: Sequence[dict]) -> list[dict]:
    """Join a divider page to the text of the same part that follows it."""
    merged: list[dict] = []
    for section in sections:
        previous = merged[-1] if merged else None
        same = (
            previous is not None
            and previous["kind"] is section["kind"]
            and section["kind"]
            in (SectionKind.GENERAL_CONDITIONS, SectionKind.SPECIAL_CONDITIONS)
            and previous.get("part") == section.get("part")
        )
        if same:
            previous["page_end"] = section["page_end"]
        else:
            merged.append(dict(section))
    return merged


# --------------------------------------------------------------------------- #
# Special Conditions items
# --------------------------------------------------------------------------- #

_CLAUSE_NO = r"\d+(?:\.\d+)*(?:\s*\([a-zA-Z0-9]+\))?"
_ITEM_RE = re.compile(
    rf"^\s*(\d{{1,3}})\.\s+(?:sub[-\s]?clause|clause)\s+({_CLAUSE_NO})\s*(.*)$",
    re.IGNORECASE,
)
_ADDITIONAL_RE = re.compile(
    r"^\s*(\d{1,3})\.\s+additional\s+clause\b\s*(.*)$", re.IGNORECASE
)
_BODY_REF_RE = re.compile(
    rf"(?:sub[-\s]?clause|clause)\s+({_CLAUSE_NO})", re.IGNORECASE
)

# Checked in this order. A whole-clause deletion or replacement is read before
# the weaker words, and "paragraph ... is replaced" before "is replaced", so a
# part of a clause is never reported as the whole of it.
_EFFECT_PATTERNS: tuple[tuple[ModificationEffect, re.Pattern], ...] = (
    (
        ModificationEffect.DELETES,
        re.compile(
            r"\b(?:stands?\s+deleted|is\s+deleted|are\s+deleted|shall\s+be\s+deleted|is\s+omitted)\b",
            re.IGNORECASE,
        ),
    ),
    (
        ModificationEffect.PARTIALLY_MODIFIES,
        re.compile(
            r"\b(?:(?:first|second|third|fourth|fifth|last|\d+(?:st|nd|rd|th))\s+)?"
            r"(?:para(?:graph)?|sentence|line|item|sub-?para(?:graph)?)\b[^\n]{0,80}?"
            r"\b(?:is|are|shall\s+be)\s+(?:superseded\s+and\s+)?(?:replaced|substituted|amended|modified)\b",
            re.IGNORECASE,
        ),
    ),
    (
        ModificationEffect.SUBSTITUTES,
        re.compile(
            r"\b(?:is|are|shall\s+be)\s+(?:superseded\s+and\s+)?(?:replaced|substituted)\b",
            re.IGNORECASE,
        ),
    ),
    (
        ModificationEffect.SUPPLEMENTS,
        re.compile(
            r"\b(?:in\s+addition\s+to|following\s+(?:is|are)\s+added|(?:is|are)\s+added|"
            r"add\s+the\s+following|supplements?\s+to|shall\s+be\s+added)\b",
            re.IGNORECASE,
        ),
    ),
    (
        ModificationEffect.PARTIALLY_MODIFIES,
        re.compile(r"\b(?:is|are|shall\s+be)\s+(?:amended|modified)\b", re.IGNORECASE),
    ),
    (
        ModificationEffect.READ_WITH,
        re.compile(r"\bread\s+in\s+conjunction\s+with\b", re.IGNORECASE),
    ),
)


def classify_effect(text: str) -> tuple[ModificationEffect, str]:
    """The effect an item states, and the words it was read from.

    Reads only the opening of the item, where the operative sentence sits; the
    replacement wording that follows often contains "replaced" or "added" in
    its own right and must not be read as the instruction.
    """
    opening = (text or "")[:400]
    for effect, pattern in _EFFECT_PATTERNS:
        match = pattern.search(opening)
        if match:
            start = opening.rfind("\n", 0, match.start()) + 1
            end = opening.find("\n", match.end())
            phrase = opening[start : end if end != -1 else len(opening)].strip()
            return effect, phrase
    return ModificationEffect.UNSTATED, ""


def _normalise_clause_no(raw: str) -> str:
    return re.sub(r"\s+", "", raw or "")


def parse_special_condition_items(
    pages: Iterable[tuple[int, str]],
) -> list[SpecialConditionItem]:
    """The numbered items of one Special Conditions part, in order.

    ``pages`` are the text pages of that part only (no contents, no schedules).
    An item runs from its heading to the next heading with a higher number; a
    numbered line that steps back is body text.
    """
    lines: list[tuple[int, str]] = []
    for page_no, text in sorted(pages, key=lambda item: int(item[0])):
        for line in (text or "").splitlines():
            lines.append((int(page_no), line.rstrip()))

    starts: list[dict] = []
    expected: int | None = None
    for index, (page_no, line) in enumerate(lines):
        item = _ITEM_RE.match(line)
        additional = None if item else _ADDITIONAL_RE.match(line)
        if not item and not additional:
            continue
        number = int((item or additional).group(1))
        # Sequence guard: headings count upwards. A heading whose number does
        # not exceed the last one is a numbered line inside an item's body.
        if expected is not None and number < expected:
            continue
        expected = number + 1
        starts.append(
            {
                "index": index,
                "page": page_no,
                "item_no": str(number),
                "base": _normalise_clause_no(item.group(2)) if item else None,
                "title": (
                    (item.group(3) if item else additional.group(2)) or ""
                ).strip(),
                "additional": bool(additional),
            }
        )

    items: list[SpecialConditionItem] = []
    for position, start in enumerate(starts):
        end_index = (
            starts[position + 1]["index"] if position + 1 < len(starts) else len(lines)
        )
        body_lines = lines[start["index"] + 1 : end_index]
        body = "\n".join(line for _, line in body_lines).strip()
        page_end = body_lines[-1][0] if body_lines else start["page"]

        if start["additional"]:
            stated, phrase = classify_effect(body)
            effect = (
                stated
                if stated is ModificationEffect.SUPPLEMENTS
                else ModificationEffect.ADDITIONAL
            )
            if effect is ModificationEffect.ADDITIONAL:
                phrase = ""
        else:
            effect, phrase = classify_effect(body)

        further: list[tuple[str, ModificationEffect, str]] = []
        seen = {start["base"]}
        for match in _BODY_REF_RE.finditer(body):
            other = _normalise_clause_no(match.group(1))
            if other in seen:
                continue
            window = body[max(0, match.start() - 80) : match.end() + 80]
            other_effect, other_phrase = classify_effect(window)
            if other_effect is ModificationEffect.UNSTATED:
                continue
            seen.add(other)
            further.append((other, other_effect, other_phrase))

        items.append(
            SpecialConditionItem(
                item_no=start["item_no"],
                base_clause_no=start["base"],
                title=start["title"],
                effect=effect,
                effect_phrase=phrase,
                page_start=start["page"],
                page_end=page_end,
                text=body,
                further_effects=tuple(further),
            )
        )
    return items

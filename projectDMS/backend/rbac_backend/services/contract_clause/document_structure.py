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

import html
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
    "sequence_gaps",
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
    #: The item says the clause, or the whole of it, does not apply.
    DISAPPLIES = "disapplies"
    ADDITIONAL = "additional_clause"
    #: The item is the part's preamble: how the part is to be read as a whole.
    PREAMBLE = "preamble"
    #: The document marks the item "NOT USED".
    NOT_USED = "not_used"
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

# A heading is the whole line. "…as specified in the\nSpecial Conditions of
# Contract." at the top of a page is a sentence ending, and opens nothing.
_GCC_RE = re.compile(
    r"^\s*general\s+conditions\s+of\s+contract\s*(?:\(\s*gcc\s*\))?\s*$", re.IGNORECASE
)
_SCC_RE = re.compile(
    r"^\s*(?:special|particular)\s+conditions\s+of\s+contract\s*"
    r"(?:\(\s*(?:scc|pcc)\s*\))?\s*$",
    re.IGNORECASE,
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


#: A page with no more lines than this is a title or divider page.
_TITLE_PAGE_LINES = 20
_HEAD_LIMIT = 6
_TITLE_HEAD_LIMIT = 14
#: A divider carries a heading and little else.
_DIVIDER_PAGE_LINES = 8


def _head_lines(text: str, limit: int | None = None) -> list[str]:
    """The opening lines of a page. A title page is read further down.

    Title and divider pages often carry the project's running title before the
    heading, so the heading can sit below the sixth line; a full page of text
    is read only at its top, where a running heading would be.
    """
    lines = [html.unescape(line).strip() for line in (text or "").splitlines()]
    lines = [line for line in lines if line]
    if limit is None:
        limit = _TITLE_HEAD_LIMIT if len(lines) <= _TITLE_PAGE_LINES else _HEAD_LIMIT
    return lines[:limit]


def _part_scope(first: str, followers: Sequence[str]) -> str | None:
    """The part's own description; continued over the next lines while a bracket is open."""
    scope = first.strip()
    for line in followers[:4]:
        if scope.count("(") <= scope.count(")") or _PART_RE.match(line):
            break
        scope = f"{scope} {line.strip()}"
    return scope or None


def _read_page(text: str) -> dict:
    """What the first lines of one page say it opens. No state, no guessing."""
    head = _head_lines(text)
    line_count = sum(1 for line in (text or "").splitlines() if line.strip())
    found: dict = {"head": head, "divider": line_count <= _DIVIDER_PAGE_LINES}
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
            for offset, follower in enumerate(head[index + 1 : index + 3]):
                part = _PART_RE.match(follower)
                if part:
                    found["part"] = part.group(1)
                    found["part_scope"] = _part_scope(
                        part.group(2), head[index + 2 + offset :]
                    )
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
                if read["divider"]:
                    # A divider page announces the part; it holds no provision.
                    open_section(
                        page_no,
                        kind=SectionKind.COVER,
                        heading=read["scc"],
                        part_scope=conditions_scope,
                        parent_kind=conditions_kind,
                        parent_part=conditions_part,
                    )
                else:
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
            elif read["divider"]:
                open_section(
                    page_no,
                    kind=SectionKind.COVER,
                    heading=read["gcc"],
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
        resumes_after = (SectionKind.CONTENTS, SectionKind.COVER)
        if current["kind"] in resumes_after and not read.get("contents"):
            is_contents_continuation = (
                current["kind"] is SectionKind.CONTENTS and _looks_like_contents(text)
            )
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
        if same and previous is not None:
            previous["page_end"] = section["page_end"]
        else:
            merged.append(dict(section))
    return merged


# --------------------------------------------------------------------------- #
# Special Conditions items
# --------------------------------------------------------------------------- #

_CLAUSE_NO = r"\d+(?:\.\d+)*(?:\s*\([a-zA-Z0-9]+\))?"
# "2. Clause 1.4 …", "12. Clauses 4.13 …", "5. Sub- Clause 3.3 …",
# "7. Sub- Clause. 4.2.4 …", "14. Sub Clause 4.27 …"
_CLAUSE_WORD = r"(?:sub\s*[-\u2013]?\s*)?clauses?\.?"
_ITEM_RE = re.compile(
    rf"^\s*(\d{{1,3}})\.\s+{_CLAUSE_WORD}\s+({_CLAUSE_NO})\s*(.*)$",
    re.IGNORECASE,
)
# A heading printed without the full stop after its number ("26 Clause 11.2.1").
# Taken as a heading only where it carries the very next item number, so a
# body line that happens to begin with a number is left as wording.
_ITEM_NO_STOP_RE = re.compile(
    rf"^\s*(\d{{1,3}})\s+{_CLAUSE_WORD}\s+({_CLAUSE_NO})\s*(.*)$",
    re.IGNORECASE,
)
_ADDITIONAL_RE = re.compile(
    r"^\s*(\d{1,3})\.\s+additional\s+clause\b\s*(.*)$", re.IGNORECASE
)
_PREAMBLE_RE = re.compile(r"^\s*(\d{1,3})\.\s+preamble\b\s*(.*)$", re.IGNORECASE)
_NOT_USED_ITEM_RE = re.compile(r"^\s*(\d{1,3})\.\s+(not\s+used)\s*\.?\s*$", re.IGNORECASE)
_NOT_USED_RE = re.compile(r"^\s*not\s+used\s*\.?\s*$", re.IGNORECASE)
# The second clause of a heading that names two: "13. Clauses 4.16 …" / "and 6.7 …"
_AND_CLAUSE_RE = re.compile(rf"^\s*and\s+({_CLAUSE_NO})\b\s*(.*)$", re.IGNORECASE)
_BODY_REF_RE = re.compile(
    rf"{_CLAUSE_WORD}\s+({_CLAUSE_NO})", re.IGNORECASE
)

# Checked in this order. A whole-clause deletion or replacement is read before
# the weaker words, and "paragraph ... is replaced" before "is replaced", so a
# part of a clause is never reported as the whole of it.
_PART_OF_CLAUSE = (
    r"(?:(?:first|second|third|fourth|fifth|last|\d+(?:st|nd|rd|th))\s+)?"
    r"(?:para(?:graph)?|sentence|line|item|sub-?para(?:graph)?)\b"
)
_NOT_APPLICABLE = r"(?:is\s+not|are\s+not|shall\s+not\s+be)\s+applicable"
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
            rf"\b{_PART_OF_CLAUSE}[^\n]{{0,80}}?"
            r"\b(?:(?:is|are|shall\s+be)\s+(?:superseded\s+and\s+)?(?:replaced|substituted|amended|modified)"
            rf"|{_NOT_APPLICABLE})\b",
            re.IGNORECASE,
        ),
    ),
    (
        # A lettered or numbered limb of a clause: "Clause 5.3.2 (b) of GCC is not applicable"
        ModificationEffect.PARTIALLY_MODIFIES,
        re.compile(
            rf"\bclause\s+\d+(?:\.\d+)*\s*\([a-z0-9]+\)[^\n]{{0,40}}?\b{_NOT_APPLICABLE}\b",
            re.IGNORECASE,
        ),
    ),
    (
        ModificationEffect.PARTIALLY_MODIFIES,
        re.compile(r"^\s*instead\s+of\b", re.IGNORECASE | re.MULTILINE),
    ),
    (
        ModificationEffect.SUBSTITUTES,
        re.compile(
            r"\b(?:(?:is|are|shall\s+be)\s+(?:superseded\s+and\s+)?(?:replaced|substituted)"
            r"|replace\s+the\s+(?:gcc\s+)?(?:sub[-\s]*)?clause"
            r"|supersedes?\s+(?:the\s+)?(?:gcc\s+)?(?:sub[-\s]*)?clauses?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        ModificationEffect.DISAPPLIES,
        re.compile(
            rf"\b{_NOT_APPLICABLE}\b|^\s*not\s+applicable\s*\.?\s*$",
            re.IGNORECASE | re.MULTILINE,
        ),
    ),
    (
        ModificationEffect.SUPPLEMENTS,
        re.compile(
            r"\b(?:in\s+addition\s+to|following\s+(?:is|are)\s+added|(?:is|are)\s+added|"
            # "supplements to Clause 4.4", never the noun in "supplements to the Site Safety Plan"
            r"add\s+the\s+following|shall\s+be\s+added|"
            r"supplements?\s+to\s+(?:the\s+)?(?:gcc\s+)?(?:sub[-\s]*)?clause)\b",
            re.IGNORECASE,
        ),
    ),
    (
        ModificationEffect.PARTIALLY_MODIFIES,
        re.compile(r"\b(?:is|are|shall\s+be)\s+(?:amended|modified)\b", re.IGNORECASE),
    ),
    (
        ModificationEffect.READ_WITH,
        re.compile(
            r"\b(?:shall\s+be\s+)?read\s+(?:in\s+conjunction\s+)?with\b", re.IGNORECASE
        ),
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


def _lines_around(body: str, start: int, end: int) -> str:
    """The whole lines a match spans: the sentence a reference stands in."""
    first = body.rfind("\n", 0, start) + 1
    last = body.find("\n", end)
    return body[first : last if last != -1 else len(body)]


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
        for line in html.unescape(text or "").splitlines():
            lines.append((int(page_no), line.rstrip()))

    starts: list[dict] = []
    expected: int | None = None
    for index, (page_no, line) in enumerate(lines):
        item = _ITEM_RE.match(line)
        if not item and expected is not None:
            unstopped = _ITEM_NO_STOP_RE.match(line)
            if unstopped and int(unstopped.group(1)) == expected:
                item = unstopped
        additional = None if item else _ADDITIONAL_RE.match(line)
        preamble = None if item or additional else _PREAMBLE_RE.match(line)
        not_used = None if item or additional or preamble else _NOT_USED_ITEM_RE.match(line)
        heading = item or additional or preamble or not_used
        if not heading:
            continue
        number = int(heading.group(1))
        # Sequence guard: headings count upwards. A heading whose number does
        # not exceed the last one is a numbered line inside an item's body.
        if expected is not None and number < expected:
            continue
        expected = number + 1
        if item:
            kind, title = "clause", item.group(3)
        elif additional:
            kind, title = "additional", additional.group(2)
        elif preamble:
            kind, title = "preamble", "Preamble"
        else:
            assert not_used is not None
            kind, title = "not_used", not_used.group(2)
        starts.append(
            {
                "index": index,
                "page": page_no,
                "item_no": str(number),
                "base": _normalise_clause_no(item.group(2)) if item else None,
                "title": (title or "").strip(),
                "kind": kind,
                # The preamble's wording begins on its heading line.
                "lead": (preamble.group(2) or "").strip() if preamble else "",
            }
        )

    items: list[SpecialConditionItem] = []
    for position, start in enumerate(starts):
        end_index = (
            starts[position + 1]["index"] if position + 1 < len(starts) else len(lines)
        )
        body_lines = lines[start["index"] + 1 : end_index]
        page_end = body_lines[-1][0] if body_lines else start["page"]
        further: list[tuple[str, ModificationEffect, str]] = []
        seen = {start["base"]}

        # A heading naming two clauses carries the second on the next line.
        second_base: str | None = None
        if start["kind"] == "clause" and body_lines:
            also = _AND_CLAUSE_RE.match(body_lines[0][1])
            if also:
                second_base = _normalise_clause_no(also.group(1))
                body_lines = [(body_lines[0][0], also.group(2)), *body_lines[1:]]
        body = "\n".join(line for _, line in body_lines).strip()
        if start["lead"]:
            body = f"{start['lead']}\n{body}".strip()
        title = start["title"]
        base = start["base"]

        if start["kind"] == "preamble":
            effect, phrase = ModificationEffect.PREAMBLE, ""
        elif start["kind"] == "not_used" or _NOT_USED_RE.match(title):
            effect, phrase = ModificationEffect.NOT_USED, title
        elif start["kind"] == "additional":
            # "Additional Clause … (Supplements to Clause 4.4 of GCC)": the
            # heading itself may tie the new clause to an existing one.
            tie = title
            stated, phrase = classify_effect(tie)
            if stated is ModificationEffect.UNSTATED and body_lines:
                # ... or the line under it may.
                tie = body_lines[0][1]
                stated, phrase = classify_effect(tie)
            named = _BODY_REF_RE.search(tie)
            if stated in (ModificationEffect.SUPPLEMENTS, ModificationEffect.READ_WITH) and named:
                effect, base = stated, _normalise_clause_no(named.group(1))
                seen.add(base)
            else:
                effect, phrase = ModificationEffect.ADDITIONAL, ""
        else:
            # The operative words can sit in the heading line itself
            # ("36. Sub-Clause 17.11 Clause 17.11 of GCC is replaced as under:").
            effect, phrase = classify_effect(title)
            if effect is ModificationEffect.UNSTATED:
                effect, phrase = classify_effect(body)

        if second_base and second_base not in seen:
            seen.add(second_base)
            further.append((second_base, effect, phrase))
        if effect not in (ModificationEffect.PREAMBLE, ModificationEffect.NOT_USED):
            for match in _BODY_REF_RE.finditer(body):
                other = _normalise_clause_no(match.group(1))
                if other in seen:
                    continue
                # Only the sentence the reference stands in says what happens
                # to that clause; a neighbouring sentence is about another.
                other_effect, other_phrase = classify_effect(
                    _lines_around(body, match.start(), match.end())
                )
                if other_effect is ModificationEffect.UNSTATED:
                    continue
                seen.add(other)
                further.append((other, other_effect, other_phrase))

        items.append(
            SpecialConditionItem(
                item_no=start["item_no"],
                base_clause_no=base,
                title=title,
                effect=effect,
                effect_phrase=phrase,
                page_start=start["page"],
                page_end=page_end,
                text=body,
                further_effects=tuple(further),
            )
        )
    return items


def sequence_gaps(items: Sequence[SpecialConditionItem]) -> list[int]:
    """Item numbers missing from 1..last: headings the text does not show.

    A gap is reported, never filled: the item may be laid out so that its
    heading was not read, or it may not be in the document at all.
    """
    numbers = {int(item.item_no) for item in items if item.item_no.isdigit()}
    return [n for n in range(1, max(numbers, default=0) + 1) if n not in numbers]

"""Rebuild the clause records of a file's General Conditions from the page layout.

The flat page text of conditions printed with a margin-title column mixes the
margin titles into the clause wording, and a clause detector working on that
text misses clauses.  For a document whose structure a person has CONFIRMED,
this reads the General Conditions pages of the stored PDF word by word
(``margin_layout``), writes one clause record per printed number with the
margin title as its title, and retires the earlier records of those pages.

Nothing is deleted: retired records stay in the collection, not current and
not authorised.  A record a person has edited or verified is never retired or
overwritten.  A clause whose start the page does not settle is marked for
human review.  New and changed records are NOT authorised for AI by this step.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

from .document_structure import SectionKind
from .margin_layout import MarginClause, PageReading, Word, read_pages

logger = logging.getLogger(__name__)

READER = "margin_layout"
CLAUSES = "contract_clauses"
# Identity namespace of the records this reader writes.  The same clause
# number is printed in the contents pages and in the Special Conditions; the
# namespace keeps the General Conditions record apart from those.
NAMESPACE = "general_conditions"
# Sections whose records this reader may write over or retire.  A record
# carrying any other section (contents, special conditions, schedules, ...)
# belongs to that section and is never touched here.
OWN_SECTIONS = ("", "general_conditions")

PageWords = List[Tuple[int, Sequence[Word]]]
WordSource = Callable[[Dict[str, Any], Sequence[Tuple[int, int]]], Awaitable[PageWords]]


class GeneralConditionsRebuildError(ValueError):
    """The rebuild cannot be done as asked; nothing was changed."""


@dataclass
class RebuildPlan:
    """What the page layout gave, before anything is written."""

    ranges: List[Tuple[int, int]]
    clauses: List[MarginClause] = field(default_factory=list)
    readings: List[PageReading] = field(default_factory=list)

    @property
    def pages_with_margin_titles(self) -> int:
        return sum(1 for reading in self.readings if reading.has_margin_layout)

    @property
    def unplaced(self) -> Dict[int, List[str]]:
        return {reading.page: reading.unplaced for reading in self.readings if reading.unplaced}


def general_conditions_ranges(sections: Sequence[Dict[str, Any]]) -> List[Tuple[int, int]]:
    return [
        (int(section["page_start"]), int(section["page_end"]))
        for section in sections
        if section.get("kind") == SectionKind.GENERAL_CONDITIONS.value
    ]


def read_pdf_words(path: Path, ranges: Sequence[Tuple[int, int]]) -> PageWords:
    """Words of the given page ranges with position, size and font (blocking)."""
    import pdfplumber

    out: PageWords = []
    with pdfplumber.open(str(path)) as pdf:
        count = len(pdf.pages)
        for start, end in ranges:
            for number in range(start, min(end, count) + 1):
                words = pdf.pages[number - 1].extract_words(extra_attrs=["size", "fontname"])
                out.append((number, words))
    return out


async def stored_pdf_words(document: Dict[str, Any], ranges: Sequence[Tuple[int, int]]) -> PageWords:
    """Open the document's stored file and read the words of the ranges."""
    filename = str(document.get("filename") or document.get("title") or "document.pdf")
    local = document.get("filepath_local") or document.get("file_path")
    path: Optional[Path] = None
    temporary = False
    try:
        if document.get("file_object_id"):
            from ..file_object_service import FileObjectService

            path = await FileObjectService().materialize_to_temp(
                str(document["file_object_id"]), suffix=Path(filename).suffix or ".pdf"
            )
            temporary = True
        elif local and Path(str(local)).exists():
            path = Path(str(local))
        if path is None:
            raise GeneralConditionsRebuildError("The stored file of this document is not available to read")
        if path.suffix.lower() != ".pdf":
            raise GeneralConditionsRebuildError("Only a PDF with a text layer can be read by page layout")
        return await asyncio.to_thread(read_pdf_words, path, list(ranges))
    finally:
        if temporary and path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:  # pragma: no cover - best effort
                logger.warning("could not remove temporary file %s", path)


def plan_rebuild(sections: Sequence[Dict[str, Any]], page_words: PageWords) -> RebuildPlan:
    """Read the pages; refuse a file that is not printed with margin titles."""
    ranges = general_conditions_ranges(sections)
    if not ranges:
        raise GeneralConditionsRebuildError("The confirmed structure has no General Conditions section")
    wanted = [
        (page, words)
        for page, words in page_words
        if any(start <= page <= end for start, end in ranges)
    ]
    if not any(words for _, words in wanted):
        raise GeneralConditionsRebuildError(
            "The General Conditions pages have no text layer to read (a scanned file cannot be read this way)"
        )
    clauses, readings = read_pages(wanted)
    plan = RebuildPlan(ranges=ranges, clauses=clauses, readings=readings)
    if not clauses:
        raise GeneralConditionsRebuildError("No numbered clause was found on the General Conditions pages")
    # The reader is for pages with a margin-title column.  Where hardly any
    # page has one, the file is laid out differently and the existing
    # records are better left as they are.
    if plan.pages_with_margin_titles * 4 < len(readings):
        raise GeneralConditionsRebuildError(
            "These General Conditions are not printed with a margin-title column; nothing was changed"
        )
    return plan


def _title(clause: MarginClause) -> Optional[str]:
    if clause.margin_title:
        return clause.margin_title
    # A chapter line such as "18 Service of Notices": the heading is its text.
    if clause.level == 1 and clause.text and "\n" not in clause.text and len(clause.text) <= 120:
        return clause.text
    return None


def _own_section(row: Dict[str, Any]) -> bool:
    """True where the record has no section yet or is a General Conditions one."""
    return str(row.get("contract_section") or "") in OWN_SECTIONS


async def apply_rebuild(
    db: Any,
    agent: Any,
    scope: Any,
    sections: Sequence[Dict[str, Any]],
    plan: RebuildPlan,
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Write the records of ``plan`` and retire the earlier ones of those pages."""
    from .agent import DetectedClause
    from .structure_service import clause_section_fields, section_for_page

    now = now or datetime.utcnow()
    collection = db[CLAUSES]
    document_id = str(scope.document_id)

    detected: List[Any] = []
    for clause in plan.clauses:
        heading_only = not clause.text.strip()
        text = clause.text if not heading_only else (clause.margin_title or "")
        detected.append(
            DetectedClause(
                clause_no=clause.number,
                clause_title=_title(clause),
                text=text,
                cleaned_text=text,
                page_start=clause.page_start,
                page_end=clause.page_end,
                confidence="medium" if clause.start_needs_review else "high",
                extraction_method="text",
            )
        )
    records, _summary = agent.build_records(scope, detected, [])
    storage_cls = type(agent.storage)
    for record in records:
        record.clause_uid = storage_cls.clause_uid(
            record.org_id,
            record.project_id,
            record.contract_id,
            record.document_id,
            record.clause_no,
            record.chunk_part,
            record.chunk_index,
            record.duplicate_ordinal,
            namespace=NAMESPACE,
        )
    by_number = {clause.number: clause for clause in plan.clauses}

    # A record a person has edited or verified is theirs: left exactly as it is.
    protected: Dict[str, Dict[str, Any]] = {}
    for row in await _rows(collection, {"document_id": document_id}):
        if row.get("manually_edited") or row.get("verified_by"):
            protected[str(row.get("clause_uid"))] = row

    written = {
        "inserted": 0,
        "updated": 0,
        "unchanged": 0,
        "kept_human_reviewed": 0,
        "refused_other_section": 0,
    }
    new_uids: List[str] = []
    review = 0
    for record in records:
        uid = str(record.clause_uid)
        new_uids.append(uid)
        if uid in protected:
            # Theirs: not written.  Same wording is simply unchanged.
            same = protected[uid].get("checksum") == record.checksum
            written["unchanged" if same else "kept_human_reviewed"] += 1
            continue
        # Authorisation is a person's decision about wording they could see.
        # It stands only where the wording is the same as before.
        before = await collection.find_one({"clause_uid": uid})
        if before is not None and not _own_section(before):
            # Another section's record: never written over by this reader.
            written["refused_other_section"] += 1
            logger.warning(
                "general conditions rebuild refused to overwrite clause %s of section %s",
                uid,
                before.get("contract_section"),
            )
            continue
        same_wording = bool(before and before.get("checksum") == record.checksum)
        record.is_authorised_for_ai = bool(same_wording and before and before.get("is_authorised_for_ai"))
        source = by_number.get(str(record.clause_no or ""))
        needs_review = bool(source and source.start_needs_review)
        if needs_review:
            record.human_review_required = True
            review += 1 if record.chunk_part == 1 else 0
        outcome = await agent.storage.save_clause(record)
        written[outcome] = written.get(outcome, 0) + 1
        extra: Dict[str, Any] = {
            **clause_section_fields(section_for_page(sections, record.page_start)),
            "text_reader": READER,
            "margin_title": source.margin_title if source else "",
            "heading_only": bool(source and not source.text.strip()),
            "start_needs_review": needs_review,
            "starts_mid_paragraph": bool(source and source.starts_mid_paragraph),
            "lines_taken_from_above": int(source.lines_taken_from_above) if source else 0,
            "is_current": True,
            "is_superseded": False,
            "updated_at": now,
        }
        await collection.update_one({"clause_uid": uid}, {"$set": extra})

    # Earlier records that start on these pages and were not written again.
    retired = 0
    kept = 0
    keep = set(new_uids)
    for row in await _rows(collection, {"document_id": document_id}):
        page = row.get("page_start")
        if not page or not any(start <= int(page) <= end for start, end in plan.ranges):
            continue
        uid = str(row.get("clause_uid"))
        if uid in keep or row.get("is_current") is False:
            continue
        if not _own_section(row):
            continue
        if uid in protected:
            kept += 1
            continue
        await collection.update_one(
            {"_id": row["_id"]},
            {
                "$set": {
                    "is_current": False,
                    "is_superseded": True,
                    "is_authorised_for_ai": False,
                    "retired_by_reader": READER,
                    "retired_at": now,
                    "updated_at": now,
                }
            },
        )
        retired += 1

    return {
        "reader": READER,
        "pages": [list(pair) for pair in plan.ranges],
        "clauses_read": len(plan.clauses),
        "records": written,
        "earlier_records_retired": retired,
        "earlier_records_kept_human_reviewed": kept,
        "clauses_needing_start_review": review,
        "clauses_starting_mid_paragraph": sorted(
            clause.number for clause in plan.clauses if clause.starts_mid_paragraph
        ),
        "clauses_with_lines_taken_from_above": sorted(
            clause.number for clause in plan.clauses if clause.lines_taken_from_above
        ),
        "heading_only_clauses": sorted(clause.number for clause in plan.clauses if not clause.text.strip()),
        "unplaced_words_by_page": {str(page): words for page, words in plan.unplaced.items()},
    }


async def _rows(collection: Any, query: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    async for row in collection.find(query):
        out.append(row)
    return out


__all__ = [
    "READER",
    "GeneralConditionsRebuildError",
    "RebuildPlan",
    "apply_rebuild",
    "general_conditions_ranges",
    "plan_rebuild",
    "read_pdf_words",
    "stored_pdf_words",
]

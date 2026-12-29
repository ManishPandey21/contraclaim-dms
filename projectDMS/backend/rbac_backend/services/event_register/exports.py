"""Exports of the register (Phase 7): an Excel workbook, a Word document and a PDF.

An export is a reading of the register written to a file. It adds nothing and
decides nothing:

* everything in it is read through ``EventRegisterService.read_view`` as the
  person asking, so the organisation, the project, the pilot list and the
  permission that govern the screen govern the file, and so does the day the
  chronology is read as of;
* it is made from ONE reading, named on its first page. Only a file made from
  the evidence-grade reading says so; the other two say on every sheet that
  they contain entries nobody has checked, or entries one person has checked;
* every row says whose statement it is, where it is (document, page), how far
  it has been checked, and its standing as computed on the day. A contention
  is exported as that party's contention;
* time and cost are in three separate columns, claimed, assessed and
  established, never added together. "Established" is filled only from a
  verified decision document;
* the Potential Claims Register is not in it. That register is the represented
  party's own and has its own screen;
* who exported what, from which reading and as of which day, is written to the
  audit trail with a digest of what the file contains.

Nothing is stored: the same register read the same way gives the same rows.
"""

from __future__ import annotations

import hashlib
import io
import json
from datetime import date, datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ...core.permissions import Permissions
from . import views
from .service import EventRegisterService, RegisterError

__all__ = ["FORMATS", "SHEETS", "ExportService", "build_sheets", "digest_of"]

FORMATS: Dict[str, Tuple[str, str]] = {
    "xlsx": ("xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    "docx": ("docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    "pdf": ("pdf", "application/pdf"),
}

READING_TITLES = {
    views.LIVE_WORKING: "Live working chronology",
    views.REVIEWED: "Reviewed chronology",
    views.EVIDENCE_GRADE: "Evidence-grade chronology",
}
READING_NOTES = {
    views.LIVE_WORKING: ("Working copy. It contains entries that nobody has checked against their source. "
                         "Not for reliance."),
    views.REVIEWED: ("Each entry was checked against its source by one person. It has not been verified by a "
                     "second person. Not evidence-grade."),
    views.EVIDENCE_GRADE: ("Each entry was checked against its source by one person and verified by a second, "
                           "is cited to a page of the current revision and has no open flag."),
}
GENERAL_NOTE = ("A statement of a party is that party's statement. Review and verification record that an entry "
                "matches its source document; they do not make the statement true. A link to a claim or variation "
                "does not establish entitlement, causation or responsibility.")

#: The nine sheets of the workbook, in order: (key, title, column headings).
SHEETS: Tuple[Tuple[str, str, Tuple[str, ...]], ...] = (
    ("events", "Event register", (
        "Event ID", "Title", "Category", "Location", "First date", "Latest date", "Originating party",
        "Developments", "Unchecked developments", "Review of the event", "Linked claims and variations")),
    ("chronology", "Detailed chronology", (
        "Date", "Type of date", "Event ID", "Event", "Development", "Kind", "Stated by", "Stance",
        "Source document", "Page", "Link", "Review", "Standing", "Open flags")),
    ("claims", "Claim-linked chronology", (
        "Linked record", "Relation", "Review of the link", "Event ID", "Event", "Date", "Development", "Stated by",
        "Source document", "Page", "Link", "Review", "Standing", "Note")),
    ("documents", "Supporting documents", (
        "Document", "Document date", "Pages cited", "Developments", "Events", "Link")),
    ("clauses", "Contractual clauses", (
        "Clause", "How it appears", "Event ID", "Event", "Required action", "State on the day", "Due date",
        "Source document", "Page")),
    ("impact", "Time and cost impact", (
        "Event ID", "Event", "Quantity", "Unit", "Claimed", "Claimed by", "Assessed", "Assessed by",
        "Established", "Established by", "Source")),
    ("parties", "Party-wise contentions", (
        "Party", "Role under the Contract", "Date", "Event ID", "Event", "Stance", "What the party states",
        "Source document", "Page", "Link", "Review", "Standing")),
    ("pending", "Pending actions and deadlines", (
        "Kind", "Due date", "Date", "Event ID", "What is open", "Stated by or clause", "State on the day",
        "Source document", "Page")),
    ("unverified", "Unverified and conflicting", (
        "Event ID", "Event", "Date", "Development", "Stated by", "Why it is listed", "Review", "Standing",
        "Source document", "Page", "Link")),
)

_ROW_LIMIT = 20000


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (datetime, date)):
        return value.isoformat()[:10]
    if isinstance(value, (list, tuple, set)):
        return ", ".join(_text(item) for item in value if item not in (None, ""))
    return str(value)


def _party(ref: Any) -> str:
    ref = ref if isinstance(ref, Mapping) else {}
    label, role = ref.get("party_label"), ref.get("party_role")
    if label and role:
        return f"{label} ({str(role).replace('_', ' ')})"
    return _text(label or (str(role).replace("_", " ") if role else "Not identified"))


def _review(row: Mapping[str, Any]) -> str:
    return {"unreviewed": "Not checked", "reviewed": "Checked against source by one person",
            "verified": "Verified by a second person", "rejected": "Rejected"}.get(
        str(row.get("review_state") or "unreviewed"), _text(row.get("review_state")))


def _standing(development: Mapping[str, Any]) -> str:
    label = development.get("label") or {}
    return _text(label.get("label") or label.get("standing"))


def _flags(development: Mapping[str, Any]) -> List[str]:
    label = development.get("label") or {}
    return sorted({str(f) for f in [*(development.get("review_flags") or []), *(label.get("open_flags") or [])] if f})


def _first_last(event: Mapping[str, Any]) -> Tuple[str, str]:
    days = sorted(_text(d.get("development_date")) for d in event.get("developments") or [] if d.get("development_date"))
    return (days[0], days[-1]) if days else ("", "")


class _Sources:
    """Names and links of the documents cited, limited to this project's own, readable documents."""

    def __init__(self, documents: Mapping[str, Mapping[str, Any]], link_base: Optional[str]) -> None:
        self.documents = documents
        self.base = (link_base or "").rstrip("/") or None

    def name(self, citation: Any) -> str:
        document_id = str((citation or {}).get("document_id") or "")
        row = self.documents.get(document_id)
        if not document_id:
            return ""
        if row is None:
            return "Source document not available"
        for field in ("letter_number", "reference_number", "letterNo", "subject", "original_filename", "filename"):
            if row.get(field):
                return _text(row[field])
        return document_id

    def date(self, document_id: str) -> str:
        return _text((self.documents.get(document_id) or {}).get("date"))

    def page(self, citation: Any) -> Any:
        page = (citation or {}).get("page_number")
        return page if page is not None else ""

    def link(self, citation: Any) -> str:
        document_id = str((citation or {}).get("document_id") or "")
        if not self.base or document_id not in self.documents:
            return ""
        page = (citation or {}).get("page_number")
        return f"{self.base}/documentviewer/{document_id}" + (f"?page={page}" if page is not None else "")


def build_sheets(read: Mapping[str, Mapping[str, Any]], sources: _Sources) -> Dict[str, List[List[Any]]]:
    """The rows of the nine sheets from views already read for the person asking. Pure."""
    events: List[Mapping[str, Any]] = list(((read["master"].get("groups") or [{}])[0]).get("events") or [])
    rows: Dict[str, List[List[Any]]] = {key: [] for key, _, _ in SHEETS}

    documents: Dict[str, Dict[str, Any]] = {}
    for event in events:
        first, last = _first_last(event)
        developments = list(event.get("developments") or [])
        links = list(event.get("record_links") or [])
        rows["events"].append([
            event.get("event_code"), event.get("title"), _text(event.get("category")), _text(event.get("location")),
            first, last, _party(event.get("originating_party")), len(developments),
            int(event.get("unreviewed_developments") or 0), _review(event),
            _text([f"{link.get('target_type')} {link.get('target_id')} ({str(link.get('relation')).replace('_', ' ')})"
                   for link in links]),
        ])
        for development in sorted(developments, key=lambda d: _text(d.get("development_date"))):
            citation = development.get("citation") or {}
            flags = _flags(development)
            common = [sources.name(citation), sources.page(citation), sources.link(citation),
                      _review(development), _standing(development)]
            rows["chronology"].append([
                _text(development.get("development_date")), _text(development.get("date_type")),
                event.get("event_code"), event.get("title"), development.get("summary"), _text(development.get("kind")),
                _party(development.get("asserted_by")), _text(development.get("stance")), *common, _text(flags),
            ])
            rows["parties"].append([
                _text((development.get("asserted_by") or {}).get("party_label")) or "Not identified",
                _text((development.get("asserted_by") or {}).get("party_role")).replace("_", " ") or "Not identified",
                _text(development.get("development_date")), event.get("event_code"), event.get("title"),
                _text(development.get("stance")), development.get("summary"), *common,
            ])
            reasons = []
            if str(development.get("review_state") or "unreviewed") != "verified":
                reasons.append("not verified by a second person")
            reasons.extend(f"flag: {flag.replace('_', ' ')}" for flag in flags)
            if reasons:
                rows["unverified"].append([
                    event.get("event_code"), event.get("title"), _text(development.get("development_date")),
                    development.get("summary"), _party(development.get("asserted_by")), "; ".join(reasons),
                    _review(development), _standing(development), sources.name(citation), sources.page(citation),
                    sources.link(citation),
                ])
            document_id = str(citation.get("document_id") or "")
            if document_id:
                entry = documents.setdefault(document_id, {"pages": set(), "developments": 0, "events": set(),
                                                           "citation": {"document_id": document_id}})
                if citation.get("page_number") is not None:
                    entry["pages"].add(citation["page_number"])
                entry["developments"] += 1
                entry["events"].add(str(event.get("event_code")))
            for mention in development.get("clause_mentions") or []:
                rows["clauses"].append([
                    _text(mention.get("clause_no") or mention.get("text")), "Cited in a statement",
                    event.get("event_code"), event.get("title"), "", "", "", sources.name(citation),
                    sources.page(citation)])
            for link in links:
                basis = [str(item) for item in link.get("basis_development_ids") or []]
                if basis and str(development.get("development_id")) not in basis:
                    continue
                rows["claims"].append([
                    f"{link.get('target_type')} {link.get('target_id')}", str(link.get("relation")).replace("_", " "),
                    _review(link), event.get("event_code"), event.get("title"),
                    _text(development.get("development_date")), development.get("summary"),
                    _party(development.get("asserted_by")), *common,
                    "A link proposed or checked by a person. It does not establish entitlement, causation or "
                    "responsibility.",
                ])
        for obligation in event.get("obligations") or []:
            provision, computed = obligation.get("provision") or {}, obligation.get("computed") or {}
            rows["clauses"].append([
                _text(provision.get("clause_no")), "Provision with an occurrence on this event",
                event.get("event_code"), event.get("title"), _text(provision.get("required_action")),
                _text(computed.get("state")).replace("_", " "), _text(computed.get("due_date")), "", ""])
        for quantity, field in (("Time", "time_impact"), ("Cost", "cost_impact")):
            for value in event.get(field) or []:
                claimed = value.get("basis") == "claimed"
                rows["impact"].append([
                    event.get("event_code"), event.get("title"), quantity, _text(value.get("unit")),
                    value.get("value") if claimed else "", _party(value.get("stated_by")) if claimed else "",
                    "" if claimed else value.get("value"), "" if claimed else _party(value.get("stated_by")),
                    "", "", _text(value.get("note")),
                ])
        for development in developments:
            if development.get("decision_reliable"):
                # What a verified decision document records. The quantity is read from the decision, not typed here.
                rows["impact"].append([
                    event.get("event_code"), event.get("title"), "As determined", "", "", "", "", "",
                    development.get("summary"), _party(development.get("asserted_by")),
                    f"{sources.name(development.get('citation'))} p. {sources.page(development.get('citation'))}".strip(),
                ])

    for document_id in sorted(documents):
        entry = documents[document_id]
        rows["documents"].append([
            sources.name(entry["citation"]), sources.date(document_id), _text(sorted(entry["pages"])),
            entry["developments"], _text(sorted(entry["events"])), sources.link(entry["citation"]),
        ])
    for item in ((read["pending"].get("groups") or [{}])[0]).get("items") or []:
        provision, computed = item.get("provision") or {}, item.get("computed") or {}
        citation = item.get("citation") or {}
        rows["pending"].append([
            _text(item.get("kind")).replace("_", " "), _text(item.get("due_date")), _text(item.get("date")),
            item.get("event_code"), item.get("summary"),
            _party(item.get("stated_by")) if item.get("stated_by") else _text(provision.get("clause_no")),
            _text(computed.get("state")).replace("_", " "), sources.name(citation), sources.page(citation),
        ])
    rows["chronology"].sort(key=lambda r: (r[0] == "", r[0], _text(r[2])))
    rows["parties"].sort(key=lambda r: (_text(r[0]), _text(r[2])))
    for key in rows:
        rows[key] = [[cell if isinstance(cell, (int, float)) and not isinstance(cell, bool) else _text(cell)
                      for cell in row] for row in rows[key][:_ROW_LIMIT]]
    return rows


def digest_of(sheets: Mapping[str, Sequence[Sequence[Any]]]) -> str:
    """A digest of what the file contains, whatever its format."""
    payload = json.dumps({key: [list(row) for row in sheets.get(key, [])] for key, _, _ in SHEETS},
                         sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Writers
# --------------------------------------------------------------------------- #
def _cover(meta: Mapping[str, Any]) -> List[Tuple[str, str]]:
    return [
        ("Project", _text(meta.get("project"))),
        ("Reading", READING_TITLES[meta["reading"]]),
        ("What this reading is", READING_NOTES[meta["reading"]]),
        ("Read as of", _text(meta.get("as_of_date")) or "The day of export"),
        ("Exported at (UTC)", _text(meta.get("exported_at"))[:10] + " " + str(meta.get("exported_at"))[11:16]),
        ("Exported by", _text(meta.get("exported_by"))),
        ("Events", _text(meta.get("events"))),
        ("Digest of contents", _text(meta.get("digest"))),
        ("How to read it", GENERAL_NOTE),
    ]


def _safe_cell(value: Any) -> Any:
    """A cell that begins like a formula is written as text, so a letter's wording cannot run in a spreadsheet."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def _xlsx(sheets: Mapping[str, List[List[Any]]], meta: Mapping[str, Any]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font

    book = Workbook()
    cover = book.active
    cover.title = "About this export"
    for label, value in _cover(meta):
        cover.append([label, _safe_cell(value)])
    cover.column_dimensions["A"].width, cover.column_dimensions["B"].width = 26, 110
    for row in cover.iter_rows():
        row[0].font = Font(bold=True)
        row[1].alignment = Alignment(wrap_text=True, vertical="top")
    for key, title, headings in SHEETS:
        sheet = book.create_sheet(title[:31])
        sheet.append([f"{READING_TITLES[meta['reading']]}. {READING_NOTES[meta['reading']]}"])
        sheet.append(list(headings))
        for cell in sheet[2]:
            cell.font = Font(bold=True)
        link_column = headings.index("Link") if "Link" in headings else None
        for row in sheets.get(key, []):
            sheet.append([_safe_cell(cell) for cell in row])
            if link_column is not None and row[link_column]:
                cell = sheet.cell(row=sheet.max_row, column=link_column + 1)
                cell.hyperlink, cell.value, cell.style = str(row[link_column]), "Open at the page", "Hyperlink"
        sheet.freeze_panes = "A3"
        for index, heading in enumerate(headings, start=1):
            sheet.column_dimensions[sheet.cell(row=2, column=index).column_letter].width = max(14, min(60, len(heading) + 12))
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


_DOCUMENT_SHEETS = ("events", "chronology", "claims", "pending", "unverified")
_DOCUMENT_COLUMNS = {
    "events": ("Event ID", "Title", "First date", "Latest date", "Developments", "Review of the event"),
    "chronology": ("Date", "Event ID", "Development", "Stated by", "Source document", "Page", "Review", "Standing"),
    "claims": ("Linked record", "Relation", "Review of the link", "Event ID", "Development", "Source document", "Page"),
    "pending": ("Kind", "Due date", "Event ID", "What is open", "State on the day"),
    "unverified": ("Event ID", "Date", "Development", "Stated by", "Why it is listed", "Source document", "Page"),
}


def _selected(key: str, sheets: Mapping[str, List[List[Any]]]) -> Tuple[str, Tuple[str, ...], List[List[str]]]:
    title, headings = next((t, h) for k, t, h in SHEETS if k == key)
    wanted = _DOCUMENT_COLUMNS[key]
    indexes = [headings.index(name) for name in wanted]
    return title, wanted, [[_text(row[i]) for i in indexes] for row in sheets.get(key, [])]


def _docx(sheets: Mapping[str, List[List[Any]]], meta: Mapping[str, Any]) -> bytes:
    import docx

    document = docx.Document()
    document.add_heading(f"{READING_TITLES[meta['reading']]}: {_text(meta.get('project'))}", level=1)
    for label, value in _cover(meta)[1:]:
        paragraph = document.add_paragraph()
        paragraph.add_run(f"{label}: ").bold = True
        paragraph.add_run(value)
    for key in _DOCUMENT_SHEETS:
        title, headings, rows = _selected(key, sheets)
        document.add_heading(title, level=2)
        if not rows:
            document.add_paragraph("Nothing in this reading.")
            continue
        table = document.add_table(rows=1, cols=len(headings))
        table.style = "Table Grid"
        for index, heading in enumerate(headings):
            table.rows[0].cells[index].text = heading
        for row in rows:
            cells = table.add_row().cells
            for index, value in enumerate(row):
                cells[index].text = value
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _pdf(sheets: Mapping[str, List[List[Any]]], meta: Mapping[str, Any]) -> bytes:
    from xml.sax.saxutils import escape

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    styles = getSampleStyleSheet()
    small = styles["BodyText"].clone("small")
    small.fontSize, small.leading = 7.5, 9
    buffer = io.BytesIO()
    title = f"{READING_TITLES[meta['reading']]}: {_text(meta.get('project'))}"
    template = SimpleDocTemplate(buffer, pagesize=landscape(A4), title=title, leftMargin=28, rightMargin=28,
                                 topMargin=28, bottomMargin=28)
    flow: List[Any] = [Paragraph(escape(title), styles["Title"])]
    for label, value in _cover(meta)[1:]:
        flow.append(Paragraph(f"<b>{escape(label)}:</b> {escape(value)}", styles["BodyText"]))
    width = landscape(A4)[0] - 56
    for key in _DOCUMENT_SHEETS:
        heading, headings, rows = _selected(key, sheets)
        flow += [Spacer(1, 10), Paragraph(escape(heading), styles["Heading2"])]
        if not rows:
            flow.append(Paragraph("Nothing in this reading.", styles["BodyText"]))
            continue
        data = [[Paragraph(f"<b>{escape(h)}</b>", small) for h in headings]]
        data += [[Paragraph(escape(value), small) for value in row] for row in rows]
        table = Table(data, colWidths=[width / len(headings)] * len(headings), repeatRows=1)
        table.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.25, colors.grey), ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("BACKGROUND", (0, 0), (-1, 0), colors.whitesmoke),
        ]))
        flow.append(table)
    template.build(flow)
    return buffer.getvalue()


_WRITERS = {"xlsx": _xlsx, "docx": _docx, "pdf": _pdf}


class ExportService:
    """Reads the register as the person asking and writes it to a file."""

    def __init__(self, db: Any, policy_service: Any = None, audit: Any = None) -> None:
        self.db = db
        self.register = EventRegisterService(db, policy_service)
        self._audit = audit

    async def _documents(self, key: Mapping[str, str], wanted: Iterable[Any]) -> Dict[str, Dict[str, Any]]:
        ids = sorted({str(item) for item in wanted if item})
        if not ids:
            return {}
        found: Dict[str, Dict[str, Any]] = {}
        async for row in self.db.documents.find({"_id": {"$in": ids}, "organization_id": key["organization_id"],
                                                 "project_id": key["project_id"]}):
            if row.get("lifecycle_state") != "deleted":
                found[str(row["_id"])] = row
        return found

    async def export(self, current_user: Any, *, org_id: str, project_id: str, file_format: str,
                     reading: str = views.LIVE_WORKING, as_of_date: Optional[date] = None,
                     link_base: Optional[str] = None) -> Dict[str, Any]:
        if file_format not in FORMATS:
            raise RegisterError("The format is one of: " + ", ".join(sorted(FORMATS)))
        if reading not in views.VIEWS:
            raise RegisterError("The reading is one of: live_working, reviewed, evidence_grade")
        if file_format == "docx":
            try:
                import docx  # noqa: F401
            except ImportError as exc:
                # Said before anything is read, and never recorded as an export that was made.
                raise RegisterError("Word export is not installed on this server; use Excel or PDF") from exc
        key = self.register.store.key(org_id, project_id)
        # Taking the register out of the application needs its own permission, on top of the one to read it.
        await self.register._authorize(current_user, key, Permissions.CHRONOLOGY_EXPORT)
        # Both reads authorise the person again for this organisation, project and pilot list.
        read = {name: await self.register.read_view(
            current_user, org_id=org_id, project_id=project_id, view_key=name, reading=reading, as_of_date=as_of_date)
            for name in ("master", "pending")}
        events = ((read["master"].get("groups") or [{}])[0]).get("events") or []
        cited = [(d.get("citation") or {}).get("document_id") for e in events for d in e.get("developments") or []]
        sources = _Sources(await self._documents(key, cited), link_base)
        sheets = build_sheets(read, sources)
        project = await self.db.projects.find_one({"_id": key["project_id"], "organization_id": key["organization_id"]})
        actor = str(getattr(current_user, "id", None) or getattr(current_user, "user_id", None) or "")
        now = datetime.now(timezone.utc)
        digest = digest_of(sheets)
        meta = {
            "project": " ".join(str(v) for v in ((project or {}).get("code"), (project or {}).get("name")) if v)
            or key["project_id"],
            "reading": reading, "as_of_date": as_of_date.isoformat() if as_of_date else None,
            "exported_at": now.isoformat(), "events": len(events), "digest": digest,
            "exported_by": str(getattr(current_user, "email", None) or getattr(current_user, "username", None) or actor),
        }
        content = _WRITERS[file_format](sheets, meta)
        await self._record(actor, key, file_format, meta, {name: len(rows) for name, rows in sheets.items()})
        extension, media_type = FORMATS[file_format]
        stamp = (as_of_date or now.date()).isoformat()
        return {"content": content, "media_type": media_type,
                "filename": f"event-register-{reading.replace('_', '-')}-{stamp}.{extension}",
                "digest": digest, "evidence_grade": reading == views.EVIDENCE_GRADE}

    async def _record(self, actor: str, key: Mapping[str, str], file_format: str, meta: Mapping[str, Any],
                      counts: Mapping[str, int]) -> None:
        if self._audit is None:
            from ..audit_event_service import AuditEventService

            self._audit = AuditEventService(self.db)
        await self._audit.emit(
            action="event_register.exported", actor_id=actor or None, resource_type="event_register",
            resource_id=key["project_id"], organization_id=key["organization_id"], project_id=key["project_id"],
            metadata={"format": file_format, "reading": meta["reading"], "as_of_date": meta["as_of_date"],
                      "events": meta["events"], "rows": dict(counts), "digest": meta["digest"]},
        )

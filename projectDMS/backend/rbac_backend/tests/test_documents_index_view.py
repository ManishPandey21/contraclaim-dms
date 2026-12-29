"""The Folders page lists a project's letters without their text.

``GET /documents?view=index`` is for screens that show only a file's name, type,
date and size. A full record carries the letter's OCR text twice (``ocrText``,
``full_text``) plus its summary and extraction metadata, so a project's full
list in one page runs to many megabytes and the Folders page timed out on it
("Failed to load project documents"). The index view leaves those fields in the
database.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import pytest

from rbac_backend.services import document_service as document_service_module
from rbac_backend.services.document_service import INDEX_VIEW_OMITTED_FIELDS

LETTER_TEXT = "The Contractor refers to the Engineer's letter. " * 1000


def _stored_letter() -> Dict[str, Any]:
    return {
        "_id": "0" * 24,
        "organization_id": "org",
        "project_id": "proj",
        "filename": "letter.pdf",
        "filetype": "application/pdf",
        "filesize": 1234,
        "uploadType": "incoming",
        "date": datetime(2026, 11, 3, tzinfo=timezone.utc),
        "createdAt": datetime(2026, 11, 4, tzinfo=timezone.utc),
        "subject": "Subject",
        "status": "processed",
        "createdBy": "user",
        "ocrText": LETTER_TEXT,
        "full_text": LETTER_TEXT,
        "summary": LETTER_TEXT[:2000],
        "metadata": {"pages": [LETTER_TEXT]},
        "processing_metadata": {"trace": LETTER_TEXT},
    }


def _list(monkeypatch: pytest.MonkeyPatch, **kwargs: Any):
    service = document_service_module.DocumentService.__new__(document_service_module.DocumentService)
    asked: Dict[str, Any] = {}

    async def fake_fetch(collection: Any, *, projection: Optional[Dict[str, Any]] = None, **_: Any):
        asked["projection"] = projection
        row = _stored_letter()
        # What Mongo does with an exclusion projection.
        for field, keep in (projection or {}).items():
            if not keep:
                row.pop(field, None)

        class _Page:
            total = 1

        return [row], _Page()

    class _Db:
        documents = object()

    async def _get_db() -> Any:
        return _Db()

    service._get_db = _get_db  # type: ignore[method-assign]
    monkeypatch.setattr(document_service_module, "fetch_paginated", fake_fetch)
    documents, total = asyncio.run(service.list_documents({"project_id": "proj"}, {"skip": 0, "limit": 1000}, **kwargs))
    return documents, total, asked["projection"]


def test_the_index_view_leaves_letter_text_in_the_database(monkeypatch: pytest.MonkeyPatch) -> None:
    documents, total, projection = _list(monkeypatch, index_only=True)

    assert projection == {field: 0 for field in INDEX_VIEW_OMITTED_FIELDS}
    assert {"ocrText", "full_text", "summary", "metadata", "processing_metadata"} <= set(INDEX_VIEW_OMITTED_FIELDS)
    assert total == 1
    (document,) = documents
    assert document.ocrText is None and document.full_text is None
    assert len(document.model_dump_json()) < 5_000


def test_the_index_view_keeps_what_the_folder_tree_shows(monkeypatch: pytest.MonkeyPatch) -> None:
    (document,), _, _ = _list(monkeypatch, index_only=True)

    assert document.id == "0" * 24
    assert document.filename == "letter.pdf"
    assert document.uploadType == "incoming"
    assert document.filesize == 1234
    assert document.date == datetime(2026, 11, 3, tzinfo=timezone.utc)
    assert document.createdAt == datetime(2026, 11, 4, tzinfo=timezone.utc)
    assert document.status == "processed"


def test_the_full_list_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    (document,), _, projection = _list(monkeypatch)

    assert projection is None
    assert document.ocrText == LETTER_TEXT
    assert document.full_text == LETTER_TEXT

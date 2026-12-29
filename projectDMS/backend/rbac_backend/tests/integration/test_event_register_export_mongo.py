"""Phase 7: exports of the register, through the real route and a real database.

What it pins:

* the route is closed without the switch, a login, the export permission or
  the project, and another organisation's administrator gets nothing;
* reading the register is not enough: a person who can read and edit it but
  does not hold ``dms.chronology.export`` is refused;
* the workbook has the nine sheets and a cover that names its reading. The
  live working file contains unchecked entries and says so; the evidence-grade
  file contains only entries a second person verified;
* a row says whose statement it is, its page, its review and its standing;
* a letter's wording that begins like a formula is written as text;
* the Potential Claims Register is in no export;
* a document of another project is never named or linked;
* links are written only for an address this server serves;
* each export is written to the audit trail with its reading and a digest,
  and the same register gives the same digest in every format.

Opt-in: set ``LETTER_BENCH_PILOT_MONGODB_URI`` to a disposable replica set.
"""

from __future__ import annotations

import io
from datetime import datetime
from typing import Any, Dict, Optional

import httpx
import pytest

from rbac_backend.tests.integration.test_event_register_mongo import (
    BASE, KEY, ORG, OTHER_ORG, OTHER_PROJECT, PROJECT, SIBLING, _env, _run, _token,
)
from rbac_backend.tests.integration.test_event_register_review_mongo import _second_person, _two_events, post

pytestmark = pytest.mark.integration
NO_EXPORT_ROLE = "role-chronology-no-export"
SECRET = "Internal view: strong case on notice, weak on quantum"


async def export(env: Any, name: Optional[str] = "orgadmin", *, org: str = ORG, project: str = PROJECT,
                 origin: Optional[str] = None, **params: Any) -> httpx.Response:
    headers = {"X-Org-Id": org, "X-Proj-Id": project}
    if name:
        headers["Authorization"] = f"Bearer {_token(name)}"
    if origin:
        headers["Origin"] = origin
    return await env._client.get(f"/api{BASE}/export", headers=headers, params=params)


def _book(response: httpx.Response) -> Any:
    from openpyxl import load_workbook

    assert response.status_code == 200, response.text
    return load_workbook(io.BytesIO(response.content))


def _rows(book: Any, title: str) -> list:
    return [[cell for cell in row] for row in book[title].iter_rows(min_row=3, values_only=True)]


def _all_text(book: Any) -> str:
    return "\n".join(str(cell) for sheet in book for row in sheet.iter_rows(values_only=True) for cell in row if cell)


async def _seed(env: Any) -> Dict[str, Any]:
    now = datetime.utcnow()
    await env.db.roles.insert_one({
        "_id": NO_EXPORT_ROLE, "name": "Chronology reviewer", "scope": "organization", "is_active": True,
        "is_system": False, "created_at": now, "updated_at": now,
        "permissions": ["dms.document.view", "dms.chronology.view", "dms.chronology.edit", "dms.chronology.verify"]})
    await env.db.users.insert_one({
        "_id": "user-reviewer", "email": "reviewer@example.com", "username": "reviewer", "disabled": False,
        "account_type": "client_user", "roles": [NO_EXPORT_ROLE], "organization_id": ORG, "organizations": [ORG],
        "projects": [PROJECT]})
    await _second_person(env)
    seeded = await _two_events(env)
    await env.db.documents.insert_one({"_id": "letter-0417", **KEY, "letter_number": "SB/KNP/0417", "date": "2026-03-01"})
    return seeded


def test_the_export_is_closed_without_the_switch_a_login_the_permission_or_the_project(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch, enabled=False) as env:
            assert (await export(env)).status_code == 404
        async with _env(monkeypatch) as env:
            await _seed(env)
            assert (await export(env, name=None)).status_code == 401
            assert (await export(env, name="member")).status_code == 403
            # Reads, edits and verifies the register, and still may not take it out of the application.
            assert (await export(env, name="reviewer")).status_code == 403
            assert (await export(env, name="otherorgadmin")).status_code in {403, 404}
            other = await export(env, name="otherorgadmin", org=OTHER_ORG, project=OTHER_PROJECT)
            assert other.status_code == 200 and "EVT-" not in _all_text(_book(other))
            assert (await export(env, format="csv")).status_code == 422
            assert (await export(env, reading="established")).status_code == 422
            assert await env.db.audit_events.count_documents({"action": "event_register.exported", **KEY}) == 0

    _run(scenario)


def test_the_workbook_names_its_reading_and_the_evidence_grade_file_holds_only_verified_entries(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            seeded = await _seed(env)
            kept, other = seeded["first"], seeded["second"]
            development = kept["development"]["development_id"]
            await env.db.event_developments.update_one(
                {**KEY, "development_id": seeded["second_development"]["development_id"]},
                {"$set": {"summary": '=HYPERLINK("http://example.invalid","Engineer denies late handover")'}})

            live = await export(env)
            assert "event-register-live-working-" in live.headers["content-disposition"]
            assert live.headers["x-register-reading"] == "live_working" and live.headers["cache-control"] == "no-store"
            book = _book(live)
            assert book.sheetnames == [
                "About this export", "Event register", "Detailed chronology", "Claim-linked chronology",
                "Supporting documents", "Contractual clauses", "Time and cost impact", "Party-wise contentions",
                "Pending actions and deadlines", "Unverified and conflicting"]
            cover = dict(row[:2] for row in book["About this export"].iter_rows(values_only=True))
            assert cover["Reading"] == "Live working chronology" and "Not for reliance" in cover["What this reading is"]
            assert "does not establish entitlement" in cover["How to read it"]
            assert "nobody has checked" in book["Detailed chronology"]["A1"].value
            chronology = _rows(book, "Detailed chronology")
            assert [row[2] for row in chronology] == [kept["event"]["event_code"], other["event_code"]]
            first = chronology[0]
            assert first[6] == "contractor" and first[8] == "SB/KNP/0417" and first[9] == 2
            assert first[11] == "Not checked" and first[12] == "Unreviewed suggestion (rule)"
            # Wording that begins like a formula is text, in every sheet it reaches.
            assert chronology[1][4].startswith("'=HYPERLINK") and book["Detailed chronology"]["E4"].data_type == "s"
            assert len(_rows(book, "Unverified and conflicting")) == 2
            assert [row[0] for row in _rows(book, "Supporting documents")] == ["SB/KNP/0417"]
            assert [row[0] for row in _rows(book, "Party-wise contentions")] == ["Not identified", "Not identified"]

            # Nothing is verified yet: the evidence-grade file is empty and says what it is.
            grade = _book(await export(env, reading="evidence_grade"))
            assert _rows(grade, "Event register") == [] and _rows(grade, "Detailed chronology") == []

            # One development and its statement are reviewed by one person and verified by another.
            assertion = kept["assertion_id"]
            for path in (f"/statements/{assertion}", f"/developments/{development}"):
                assert (await post(env, f"{path}/review")).status_code == 200, path
                assert (await post(env, f"{path}/verify", name="second")).status_code == 200, path
            reviewed = _rows(_book(await export(env, reading="reviewed")), "Detailed chronology")
            assert [row[2] for row in reviewed] == [kept["event"]["event_code"]]
            grade = _book(await export(env, reading="evidence_grade"))
            rows = _rows(grade, "Detailed chronology")
            assert [row[2] for row in rows] == [kept["event"]["event_code"]], rows
            assert rows[0][11] == "Verified by a second person" and rows[0][6] == "contractor"
            cover = dict(row[:2] for row in grade["About this export"].iter_rows(values_only=True))
            assert cover["Reading"] == "Evidence-grade chronology"
            assert other["event_code"] not in _all_text(grade)

    _run(scenario)


def test_potential_claims_other_projects_documents_and_unserved_addresses_stay_out(monkeypatch) -> None:
    async def scenario() -> None:
        from rbac_backend.core.config import settings

        async with _env(monkeypatch) as env:
            seeded = await _seed(env)
            monkeypatch.setattr(settings, "CORS_ORIGINS", ["https://app.example.test"])
            await env.db.project_engagements.update_one(
                dict(KEY), {"$set": {"represented_party": "contractor", "revision": 1}}, upsert=True)
            await env.db.potential_claims.insert_one({
                **KEY, "potential_claim_uuid": "p" * 32, "title": SECRET, "state": "active", "revision": 1,
                "perspective": "contractor_claim", "represented_party_revision": 1,
                "event_uuids": [seeded["first"]["event"]["event_uuid"]], "assessment": SECRET})
            await env.db.claims.insert_one({"_id": "claim-1", **KEY, "title": "EOT claim no. 1"})
            code = seeded["first"]["event"]["event_code"]
            assert (await post(env, f"/events/{code}/record-links",
                               {"target_type": "claim", "target_id": "claim-1", "relation": "relates_to"})).status_code == 200
            # The second development cites a document that belongs to a sibling project.
            await env.db.documents.insert_one({"_id": "letter-sibling", "organization_id": ORG, "project_id": SIBLING,
                                               "letter_number": "SIBLING/SECRET/1"})
            await env.db.event_developments.update_one(
                {**KEY, "development_id": seeded["second_development"]["development_id"]},
                {"$set": {"citation.document_id": "letter-sibling"}})

            served = _book(await export(env, origin="https://app.example.test"))
            text = _all_text(served)
            assert SECRET not in text and "potential" not in text.lower()
            assert "SIBLING/SECRET/1" not in text and "Source document not available" in text
            links = [cell.hyperlink.target for row in served["Detailed chronology"].iter_rows() for cell in row if cell.hyperlink]
            assert links == ["https://app.example.test/documentviewer/letter-0417?page=2"]
            claims = _rows(served, "Claim-linked chronology")
            assert len(claims) == 1 and claims[0][0] == "claim claim-1" and claims[0][1] == "relates to"
            assert claims[0][2] == "Not checked" and "does not establish entitlement" in claims[0][13]

            elsewhere = _book(await export(env, origin="https://evil.example.test"))
            assert not [cell for row in elsewhere["Detailed chronology"].iter_rows() for cell in row if cell.hyperlink]

            import importlib.util

            for file_format in ("pdf", "docx"):
                if file_format == "docx" and importlib.util.find_spec("docx") is None:
                    # No skip: a skipped real-database suite fails the build. Where the Word library is not
                    # installed the route refuses, which the audit test below pins; the file is checked where it is.
                    continue
                answer = await export(env, format=file_format)
                assert answer.status_code == 200 and len(answer.content) > 1000, file_format
                assert answer.headers["content-disposition"].endswith(f'.{file_format}"')
                assert SECRET.encode() not in answer.content

    _run(scenario)


def test_each_export_is_in_the_audit_trail_with_its_reading_and_one_digest_for_every_format(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _seed(env)
            digests = set()
            for file_format in ("xlsx", "pdf"):
                answer = await export(env, format=file_format, reading="reviewed")
                assert answer.status_code == 200
                digests.add(answer.headers["x-register-digest"])
            assert len(digests) == 1
            rows = [row async for row in env.db.audit_events.find({"action": "event_register.exported", **KEY})]
            assert len(rows) == 2 and {row["actor_id"] for row in rows} == {"user-orgadmin"}
            assert {row["metadata"]["format"] for row in rows} == {"xlsx", "pdf"}
            assert {row["metadata"]["reading"] for row in rows} == {"reviewed"}
            assert {row["metadata"]["digest"] for row in rows} == digests
            # Where the Word library is not installed the answer says so, and no file is recorded as made.
            import sys

            monkeypatch.setitem(sys.modules, "docx", None)
            missing = await export(env, format="docx")
            assert missing.status_code == 422 and "not installed" in missing.text
            # A refused export leaves no audit row that says a file was made.
            assert (await export(env, name="reviewer")).status_code == 403
            assert await env.db.audit_events.count_documents({"action": "event_register.exported", **KEY}) == 2

    _run(scenario)

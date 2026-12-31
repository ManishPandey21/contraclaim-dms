"""Statements and party roles on a real database, through the real routes and policy chain.

Real HTTP, real JWT, real Mongo, real canonical page evidence published
through ``DocumentPageStore``; no dependency is overridden. The letter is
invented for the test. What it pins:

* while the switch is off every Phase 2 route answers 404;
* taking the statements of a letter writes several, each of the writing
  party, with page and revision; doing it again writes nothing;
* a contract document is refused: correspondence processing takes nothing
  from, and writes nothing to, the contract layer;
* a letter of another project, and an account without the permission, are
  refused; an account that may view the chronology but not create cannot take
  statements;
* the party's role comes from the role map: before a person sets it the
  writer is unidentified; setting it updates statements nobody has checked and
  only flags the ones somebody has;
* review by one person, verification only by a different one;
* a correction keeps the earlier reading, writes a new one by a named person,
  and cannot make a position a record; no request can set a standing;
* a rejected statement is kept;
* when the letter is read again, statements on an unchanged page keep the
  checks people made and the ones on a changed page become stale;
* no stored statement carries a conclusion.

Opt-in: set ``LETTER_BENCH_PILOT_MONGODB_URI`` to a disposable replica set.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional

import httpx
import pytest
from bson import ObjectId

from rbac_backend.tests.integration import test_event_register_mongo as register_env
from rbac_backend.tests.integration.test_event_register_mongo import (
    BASE, KEY, ORG, OTHER_ORG, OTHER_PROJECT, PROJECT, _run, _token,
)
from rbac_backend.tests.integration.test_extraction_review_mongo import _page, _publish_evidence


def _env(monkeypatch, enabled: bool = True, scopes: str = "*"):
    """The Phase 1 environment with the pilot list set: statements are taken only for a listed project."""
    from rbac_backend.core.config import settings

    monkeypatch.setattr(settings, "EVENT_REGISTER_SCOPES", scopes)
    return register_env._env(monkeypatch, enabled=enabled)

pytestmark = pytest.mark.integration

LETTER_ID, CONTRACT_ID, FOREIGN_ID = ObjectId(), ObjectId(), ObjectId()
VIEWER_ROLE = ObjectId()
PAGE_1 = (
    "Ref: ABC/KN/2026/117\nDate: 12.03.2026\nSub: Delay in handing over of Station 4 area\n\n"
    "The Station 4 area has not been handed over to us till date. "
    "The delay is attributable to the Employer and we are entitled to an extension of time under Clause 8.4 of GCC. "
    "You have stated that the delay is due to slow progress by us. This contention is denied."
)
PAGE_2 = (
    "We reserve our right to claim additional cost of Rs. 2,50,000 for 14 days of idling. "
    "Kindly arrange handing over by 20.03.2026."
)
PAGE_2_CHANGED = PAGE_2.replace("14 days", "21 days")
PHASE_2_ROUTES = (
    ("POST", f"/documents/{LETTER_ID}/statements"), ("GET", "/statements"), ("GET", "/statements/x"),
    ("POST", "/statements/x/review"), ("POST", "/statements/x/verify"), ("POST", "/statements/x/reject"),
    ("POST", "/statements/x/correct"), ("GET", "/party-roles"), ("POST", "/party-roles/propose"),
    ("PUT", "/party-roles/abc-infra"),
)


async def call(env: Any, method: str, path: str, name: Optional[str] = "orgadmin", *, org: str = ORG,
               project: str = PROJECT, json: Any = None, params: Any = None) -> httpx.Response:
    headers = {"X-Org-Id": org, "X-Proj-Id": project}
    if name:
        headers["Authorization"] = f"Bearer {_token(name)}"
    return await env._client.request(method, f"/api{BASE}{path}", headers=headers, json=json, params=params)


async def _seed_letters(env: Any, *, publish: bool = True) -> None:
    db, now = env.db, datetime.utcnow()
    await db.roles.insert_one(
        {"_id": VIEWER_ROLE, "name": "Chronology Reader", "scope": "organization", "is_active": True,
         "is_system": False, "created_at": now, "updated_at": now,
         "permissions": ["dms.document.view", "dms.chronology.view"]})
    await db.users.insert_many([
        {"_id": f"user-{name}", "email": f"{name}@example.com", "username": name, "disabled": False,
         "account_type": "client_user", "roles": [role], "organization_id": ORG, "organizations": [ORG],
         "projects": [PROJECT]}
        for name, role in (("secondadmin", "orgadmin"), ("viewer", str(VIEWER_ROLE)))
    ])
    common = {"status": "completed", "lifecycle_state": "active", "created_at": now, "updated_at": now}
    await db.documents.insert_many([
        {"_id": LETTER_ID, "organization_id": ORG, "project_id": PROJECT, "uploadType": "letter",
         "filename": "ABC-117.pdf", "letterNo": "ABC/KN/2026/117", "from": "M/s. ABC Infra Ltd.",
         "to": "XYZ Consultants", "date": "2026-03-12", **common},
        {"_id": CONTRACT_ID, "organization_id": ORG, "project_id": PROJECT, "uploadType": "contract",
         "filename": "GCC.pdf", **common},
        {"_id": FOREIGN_ID, "organization_id": OTHER_ORG, "project_id": OTHER_PROJECT, "uploadType": "letter",
         "filename": "other.pdf", "letterNo": "OTH/1", "from": "Other Party", **common},
    ])
    if publish:
        await _publish_evidence(db, LETTER_ID, ORG, PROJECT, "run-1", [_page(1, PAGE_1), _page(2, PAGE_2)])
    await _publish_evidence(db, CONTRACT_ID, ORG, PROJECT, "run-c", [_page(1, "8.4 The Contractor shall be entitled to an extension of time.")])
    await _publish_evidence(db, FOREIGN_ID, OTHER_ORG, OTHER_PROJECT, "run-f", [_page(1, "We deny the allegation made in your letter.")])


async def _take(env: Any, name: str = "orgadmin") -> Dict[str, Any]:
    response = await call(env, "POST", f"/documents/{LETTER_ID}/statements", name)
    assert response.status_code == 200, response.text
    return response.json()


async def _listed(env: Any, **params: Any) -> list:
    response = await call(env, "GET", "/statements", params={"document_id": str(LETTER_ID), **params})
    assert response.status_code == 200, response.text
    return response.json()["items"]


def test_every_phase_2_route_answers_404_while_the_switch_is_off(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch, enabled=False) as env:
            await _seed_letters(env)
            for method, path in PHASE_2_ROUTES:
                response = await call(env, method, path, json={})
                assert response.status_code == 404, (method, path, response.status_code)
            assert await env.db.chronology_assertions.count_documents({}) == 0

    _run(scenario)


def test_statements_are_taken_once_with_party_page_and_revision(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _seed_letters(env)
            first = await _take(env)
            assert first["recorded"] == 6 and first["already_recorded"] == 0 and first["unavailable"] is None
            assert first["sender"]["party_role"] == "unidentified"
            again = await _take(env)
            assert again["recorded"] == 0 and again["already_recorded"] == 6
            assert await env.db.chronology_assertions.count_documents(KEY) == 6

            items = await _listed(env)
            assert [item["kind"] for item in items].count("record") == 1
            positions = [item for item in items if item["kind"] == "position"]
            assert [item["stance"] for item in positions] == ["alleges", "alleges", "denies", "reserves", "requests"]
            assert {item["citation"]["page_number"] for item in positions} == {1, 2}
            for item in items:
                assert item["organization_id"] == ORG and item["project_id"] == PROJECT
                assert item["citation"]["canonical_revision"] == first["canonical_revision"]
                assert item["review_state"] == "unreviewed" and item["origin"] == "rule"
                assert item["reading"]["checked_against_page"] is False
                assert "unidentified_party" in item["review_flags"]
            # The other side's words are not the writer's allegation.
            detail = [(await call(env, "GET", f"/statements/{item['assertion_id']}")).json() for item in positions]
            quotes = [item["source"]["quote"] for item in detail]
            assert "This contention is denied." in quotes
            assert not any("You have stated" in quote for quote in quotes)
            assert all(item["source"]["current"] for item in detail)

            from rbac_backend.models.event_register import assert_storable
            async for row in env.db.chronology_assertions.find({}):
                assert_storable(row)

    _run(scenario)


def test_contract_documents_other_projects_and_weaker_accounts_are_refused(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _seed_letters(env)
            contract = await call(env, "POST", f"/documents/{CONTRACT_ID}/statements")
            assert contract.status_code == 409 and "contract document" in contract.json()["detail"]
            foreign = await call(env, "POST", f"/documents/{FOREIGN_ID}/statements")
            assert foreign.status_code in {403, 404}
            assert (await call(env, "POST", f"/documents/{LETTER_ID}/statements", "otherorgadmin",
                               org=OTHER_ORG, project=OTHER_PROJECT)).status_code in {403, 404}
            assert (await call(env, "POST", f"/documents/{LETTER_ID}/statements", None)).status_code == 401
            # May view the chronology, may not create: reading works, taking statements does not.
            assert (await call(env, "POST", f"/documents/{LETTER_ID}/statements", "viewer")).status_code == 403
            assert (await call(env, "GET", "/statements", "viewer")).status_code == 200
            # No chronology permission at all.
            assert (await call(env, "GET", "/statements", "member")).status_code == 403
            assert (await call(env, "GET", "/party-roles", "member")).status_code == 403
            assert await env.db.chronology_assertions.count_documents({}) == 0

            await _take(env)
            (one,) = [item for item in await _listed(env) if item["stance"] == "denies"]
            for method, path, body in (
                ("POST", f"/statements/{one['assertion_id']}/review", {}),
                ("POST", f"/statements/{one['assertion_id']}/reject", {"reason": "Not what the page says"}),
                ("POST", f"/statements/{one['assertion_id']}/correct", {"reason": "Read wrongly here", "stance": "disputes"}),
                ("PUT", "/party-roles/abc-infra", {"party_label": "ABC Infra Limited", "party_role": "contractor",
                                                    "reason": "Named as Contractor in the Agreement"}),
                ("POST", "/party-roles/propose", None),
            ):
                assert (await call(env, method, path, "viewer", json=body)).status_code == 403, path
            # A statement of this project is not found from another project.
            assert (await call(env, "GET", f"/statements/{one['assertion_id']}", "otherorgadmin", org=OTHER_ORG,
                               project=OTHER_PROJECT)).status_code == 404
            assert (await call(env, "GET", "/statements", "otherorgadmin", org=OTHER_ORG,
                               project=OTHER_PROJECT)).json()["total"] == 0

    _run(scenario)


def test_the_role_map_names_the_party_and_checked_statements_are_not_overwritten(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _seed_letters(env)
            await _take(env)
            proposed = await call(env, "POST", "/party-roles/propose")
            assert proposed.status_code == 200 and proposed.json()["proposed"] == 2
            roles = (await call(env, "GET", "/party-roles")).json()["items"]
            # Names are proposed; the role is never guessed.
            assert {row["party_role"] for row in roles} == {"unidentified"}
            assert {row["party_key"] for row in roles} == {"abc-infra", "xyz-consultants"}
            assert not any(row["party_label"] == "GCC.pdf" for row in roles)
            assert (await call(env, "POST", "/party-roles/propose")).json()["proposed"] == 0

            items = await _listed(env)
            checked = next(item for item in items if item["stance"] == "denies")
            assert (await call(env, "POST", f"/statements/{checked['assertion_id']}/review", json={})).status_code == 200

            body = {"party_label": "ABC Infra Limited", "party_role": "contractor",
                    "aliases": ["M/s. ABC Infra Ltd."], "reason": "Named as Contractor in the Contract Agreement"}
            assert (await call(env, "PUT", "/party-roles/abc-infra", json={**body, "reason": "short"})).status_code == 422
            assert (await call(env, "PUT", "/party-roles/abc-infra", json={**body, "party_role": "claimant"})).status_code == 422
            done = await call(env, "PUT", "/party-roles/abc-infra", json=body)
            assert done.status_code == 200, done.text
            assert done.json()["unreviewed_statements_updated"] == 5
            assert done.json()["checked_statements_flagged"] == 1
            assert done.json()["review_state"] == "reviewed" and done.json()["reviewed_by"] == "user-orgadmin"

            after = {item["assertion_id"]: item for item in await _listed(env)}
            kept = after[checked["assertion_id"]]
            assert kept["asserted_by"]["party_role"] == "unidentified"
            assert "party_role_changed" in kept["review_flags"]
            for assertion_id, item in after.items():
                if assertion_id != checked["assertion_id"]:
                    assert item["asserted_by"] == {"party_role": "contractor", "party_label": "ABC Infra Limited",
                                                   "party_key": "abc-infra"}
                    assert "unidentified_party" not in item["review_flags"]
            # A name cannot answer to two parties.
            clash = await call(env, "PUT", "/party-roles/abc-civil", json={**body, "party_label": "ABC Civil"})
            assert clash.status_code == 409
            history = await call(env, "GET", "/revisions/party_role/abc-infra")
            assert [row["action"] for row in history.json()["items"]] == ["proposed", "role_set"]
            assert history.json()["items"][1]["reason"] == body["reason"]

    _run(scenario)


def test_review_verification_correction_and_rejection(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _seed_letters(env)
            await _take(env)
            items = await _listed(env)
            claim = next(item for item in items if item["event_type"] == "extension_of_time")
            path = f"/statements/{claim['assertion_id']}"

            assert (await call(env, "POST", f"{path}/verify", json={})).status_code == 409
            reviewed = await call(env, "POST", f"{path}/review", json={"note": "Matches page 1"})
            assert reviewed.status_code == 200 and reviewed.json()["review_state"] == "reviewed"
            assert reviewed.json()["reading"]["is_party_position"] is True
            assert (await call(env, "POST", f"{path}/review", json={})).status_code == 409
            # The reviewer cannot be the verifier.
            assert (await call(env, "POST", f"{path}/verify", json={})).status_code == 409
            verified = await call(env, "POST", f"{path}/verify", "secondadmin", json={})
            assert verified.status_code == 200 and verified.json()["verified_by"] == "user-secondadmin"
            # Verified says the record matches the page. It is still the writer's allegation.
            assert verified.json()["kind"] == "position" and verified.json()["stance"] == "alleges"

            # No request can make it a record or give it a standing.
            for body in ({"reason": "Make it a recorded fact", "kind": "record"},
                         {"reason": "Make it a recorded fact", "kind": "joint_record"},
                         {"reason": "Mark it as established", "standing": "established"},
                         {"reason": "Mark it as established", "stance": "proves"},
                         {"reason": "Change the place on the page", "citation": {"page_number": 9}},
                         {"reason": "Nothing to change at all"}):
                refused = await call(env, "POST", f"{path}/correct", json=body)
                assert refused.status_code == 422, (body, refused.status_code)
            assert (await call(env, "POST", f"{path}/review", json={"standing": "established"})).status_code == 422

            request = next(item for item in items if item["stance"] == "requests")
            corrected = await call(env, "POST", f"/statements/{request['assertion_id']}/correct", json={
                "reason": "This sentence gives notice of the date, it is not only a request",
                "stance": "notifies", "proposition": "Writer notifies that handing over is needed by 20 March 2026",
                "dates": [{"date_type": "due", "value": "2026-03-20", "text_as_written": "20.03.2026"}]})
            assert corrected.status_code == 200, corrected.text
            new = corrected.json()
            assert new["assertion_id"] != request["assertion_id"] and new["origin"] == "person"
            assert new["stance"] == "notifies" and new["citation"] == request["citation"]
            assert new["review_state"] == "reviewed" and new["reviewed_by"] == "user-orgadmin"
            assert new["extraction"]["corrects_assertion_id"] == request["assertion_id"]
            old = await env.db.chronology_assertions.find_one({"assertion_id": request["assertion_id"]})
            assert old["state"] == "superseded" and old["superseded_by_assertion_id"] == new["assertion_id"]
            assert old["stance"] == "requests"
            assert (await call(env, "POST", f"/statements/{request['assertion_id']}/review", json={})).status_code == 409
            current = await _listed(env)
            assert request["assertion_id"] not in {item["assertion_id"] for item in current}
            assert request["assertion_id"] in {item["assertion_id"] for item in await _listed(env, include_replaced=True)}
            # The corrector reviewed it; a different person verifies.
            assert (await call(env, "POST", f"/statements/{new['assertion_id']}/verify", json={})).status_code == 409
            assert (await call(env, "POST", f"/statements/{new['assertion_id']}/verify", "secondadmin",
                               json={})).status_code == 200

            wrong = next(item for item in items if item["stance"] == "reserves")
            assert (await call(env, "POST", f"/statements/{wrong['assertion_id']}/reject",
                               json={"reason": "short"})).status_code == 422
            rejected = await call(env, "POST", f"/statements/{wrong['assertion_id']}/reject",
                                  json={"reason": "The page reserves a right, it claims no cost"})
            assert rejected.status_code == 200 and rejected.json()["review_state"] == "rejected"
            assert await env.db.chronology_assertions.count_documents({"assertion_id": wrong["assertion_id"]}) == 1
            assert (await call(env, "POST", f"/statements/{wrong['assertion_id']}/reject",
                               json={"reason": "The page reserves a right, it claims no cost"})).status_code == 409
            assert [item["assertion_id"] for item in await _listed(env, review_state="rejected")] == [wrong["assertion_id"]]

            history = (await call(env, "GET", f"/revisions/assertion/{request['assertion_id']}")).json()["items"]
            assert [row["action"] for row in history] == ["corrected"]
            assert history[0]["actor_id"] == "user-orgadmin"

            from rbac_backend.models.event_register import assert_storable
            async for row in env.db.chronology_assertions.find({}):
                assert_storable(row)
                assert row["kind"] in {"position", "record"}

    _run(scenario)


def test_reading_the_letter_again_keeps_checks_on_unchanged_words_only(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _seed_letters(env)
            first = await _take(env)
            items = await _listed(env)
            on_page_1 = next(item for item in items if item["stance"] == "denies")
            on_page_2 = next(item for item in items if item["stance"] == "reserves")
            for item in (on_page_1, on_page_2):
                assert (await call(env, "POST", f"/statements/{item['assertion_id']}/review", json={})).status_code == 200

            # The letter is extracted again: page 1 is the same, page 2 now reads differently.
            await _publish_evidence(env.db, LETTER_ID, ORG, PROJECT, "run-2", [_page(1, PAGE_1), _page(2, PAGE_2_CHANGED)])
            stale_view = (await call(env, "GET", f"/statements/{on_page_2['assertion_id']}")).json()
            assert stale_view["source"]["current"] is False and stale_view["source"]["quote"] is None

            second = await _take(env)
            assert second["canonical_revision"] != first["canonical_revision"]
            assert second["recorded"] == 6 and second["made_stale"] == 1 and second["carried_forward"] == 1

            rows = {row["assertion_id"]: row async for row in env.db.chronology_assertions.find(KEY)}
            old_1, old_2 = rows[on_page_1["assertion_id"]], rows[on_page_2["assertion_id"]]
            assert old_1["state"] == "superseded"
            kept = rows[old_1["superseded_by_assertion_id"]]
            assert kept["review_state"] == "reviewed" and kept["reviewed_by"] == "user-orgadmin"
            assert kept["extraction"]["carried_from_assertion_id"] == old_1["assertion_id"]
            assert kept["citation"]["canonical_revision"] == second["canonical_revision"]
            # The changed sentence lost its check: the old record is stale, the new one unreviewed.
            assert old_2["state"] == "stale" and old_2["review_state"] == "reviewed"
            fresh = [row for row in rows.values() if row["state"] == "active" and row.get("stance") == "reserves"]
            assert len(fresh) == 1 and fresh[0]["review_state"] == "unreviewed"
            active = [row for row in rows.values() if row["state"] == "active"]
            assert len(active) == 6 and {row["citation"]["canonical_revision"] for row in active} == {
                second["canonical_revision"]}

    _run(scenario)


def test_a_letter_without_page_text_gives_no_statement(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _seed_letters(env, publish=False)
            response = await call(env, "POST", f"/documents/{LETTER_ID}/statements")
            assert response.status_code == 200
            assert response.json()["recorded"] == 0 and "not available" in response.json()["unavailable"]
            assert await env.db.chronology_assertions.count_documents({}) == 0
            assert register_env.LETTER  # the Phase 1 environment is the one in use

    _run(scenario)


def test_a_queued_run_takes_the_same_statements_without_a_user(monkeypatch) -> None:
    async def scenario() -> None:
        from rbac_backend.services.event_register.service import RegisterNotFound
        from rbac_backend.services.event_register.statement_service import StatementService
        from rbac_backend.services.event_register.store import RegisterConflict
        from rbac_backend.services.falkor_graph_service import normalize_letter_code

        async with _env(monkeypatch) as env:
            await _seed_letters(env)
            reply_id, cited_id = ObjectId(), ObjectId()
            now = datetime.utcnow()
            common = {"organization_id": ORG, "project_id": PROJECT, "uploadType": "letter", "status": "completed",
                      "lifecycle_state": "active", "created_at": now, "updated_at": now}
            await env.db.documents.insert_many([
                {"_id": reply_id, "filename": "XYZ-61.pdf", "letterNo": "XYZ/ENG/61", "from": "XYZ Consultants",
                 "letterNoNormalized": normalize_letter_code("XYZ/ENG/61"), **common},
                {"_id": cited_id, "filename": "ABC-090.pdf", "letterNo": "ABC/KN/2026/090", "from": "ABC Infra",
                 "letterNoNormalized": normalize_letter_code("ABC/KN/2026/090"), **common},
            ])
            await _publish_evidence(env.db, reply_id, ORG, PROJECT, "run-r", [_page(1, (
                "XYZ/ENG/61\n\nThe contention in your letter No. ABC/KN/2026/090 dated 01.03.2026 is not correct. "
                "The Contractor has failed to submit the programme under Clause 8.3(a)."))])
            service = StatementService(env.db)  # no policy service: a run has no user
            document = await env.db.documents.find_one({"_id": reply_id})
            head = await env.db.document_extraction_heads.find_one({"document_id": str(reply_id)})
            run = {"document_id": str(reply_id), "canonical_revision": head["canonical_revision"]}

            taken = await service.extract_for_run(KEY, document, run)
            assert taken["recorded"] == 3 and taken["unavailable"] is None
            assert (await service.extract_for_run(KEY, document, run))["recorded"] == 0
            rows = [row async for row in env.db.chronology_assertions.find({"citation.document_id": str(reply_id)})]
            disputed = next(row for row in rows if row.get("stance") == "disputes")
            # The cited letter is named when exactly one letter of the project has that number.
            assert disputed["references"] == [{"letter_no_raw": "ABC/KN/2026/090", "date_raw": "01.03.2026",
                                               "document_id": str(cited_id)}]
            alleged = next(row for row in rows if row.get("stance") == "alleges")
            assert [(m["text_as_written"], m["clause_no"]) for m in alleged["clause_mentions"]] == [
                ("Clause 8.3(a)", "8.3(a)")]

            # The scope is the document's own, checked against what the run was queued for.
            other = {"organization_id": OTHER_ORG, "project_id": OTHER_PROJECT}
            with pytest.raises(RegisterNotFound):
                await service.extract_for_run(other, document, run)
            with pytest.raises(RegisterNotFound):
                await service.extract_for_run(KEY, {**document, "lifecycle_state": "deleted"}, run)
            with pytest.raises(RegisterConflict):
                await service.extract_for_run(KEY, document, {**run, "canonical_revision": head["canonical_revision"] + 1})
            contract = await env.db.documents.find_one({"_id": CONTRACT_ID})
            with pytest.raises(RegisterConflict):
                await service.extract_for_run(KEY, contract, {"document_id": str(CONTRACT_ID)})
            assert await env.db.chronology_assertions.count_documents({"citation.document_id": str(CONTRACT_ID)}) == 0

    _run(scenario)


def test_statements_are_taken_and_read_only_for_a_project_on_the_pilot_list(monkeypatch) -> None:
    from rbac_backend.core.config import settings
    from rbac_backend.services.event_register.service import RegisterNotFound
    from rbac_backend.services.event_register.statement_service import StatementService

    async def scenario() -> None:
        async with _env(monkeypatch, scopes="") as env:
            await _seed_letters(env)
            # Switched on, nothing listed: nothing is processed, for a person or for a run.
            taken = await call(env, "POST", f"/documents/{LETTER_ID}/statements")
            assert taken.status_code == 404, taken.text
            document = await env.db.documents.find_one({"_id": LETTER_ID})
            with pytest.raises(RegisterNotFound):
                await StatementService(env.db).extract_for_run(KEY, document, {"canonical_revision": 1})
            assert await env.db.chronology_assertions.count_documents({}) == 0
            # Another project listed: this one is closed to reading as well.
            monkeypatch.setattr(settings, "EVENT_REGISTER_SCOPES", f"{ORG}:{OTHER_PROJECT}")
            assert (await call(env, "GET", "/statements")).status_code == 404
            # Listed: taken and readable.
            monkeypatch.setattr(settings, "EVENT_REGISTER_SCOPES", f"{ORG}:{PROJECT}")
            assert (await call(env, "POST", f"/documents/{LETTER_ID}/statements")).status_code == 200
            assert (await call(env, "GET", "/statements")).status_code == 200


def test_model_proposals_are_gated_and_a_failed_model_leaves_the_rules_result(monkeypatch) -> None:
    async def scenario() -> None:
        from rbac_backend.services.event_register.statement_proposer import PROMPT_VERSION, ModelProposer
        from rbac_backend.services.event_register.statement_service import StatementService

        async with _env(monkeypatch) as env:
            await _seed_letters(env)
            document = await env.db.documents.find_one({"_id": LETTER_ID})
            run = {"document_id": str(LETTER_ID)}

            async def broken(prompt: str) -> str:
                return "Answer unavailable: the language model could not generate a grounded response."

            failed = await StatementService(env.db, proposer=ModelProposer(broken)).extract_for_run(KEY, document, run)
            assert failed["recorded"] == 6
            assert failed["model_proposals"]["kept"] == 0 and "list" in failed["model_proposals"]["failed"]
            assert await env.db.chronology_assertions.count_documents({"origin": "ai_model"}) == 0

            async def answering(prompt: str) -> str:
                if "Page: 1\n" not in prompt:
                    return "[]"
                return ('[{"quote": "You have stated that the delay is due to slow progress by us.", "stance": "disputes"},'
                        ' {"quote": "The Engineer has admitted liability for the delay.", "stance": "admits"},'
                        ' {"quote": "This contention is denied.", "stance": "denies"}]')

            service = StatementService(env.db, proposer=ModelProposer(answering, model="model-x"), model_name="model-x",
                                       prompt_version=PROMPT_VERSION)
            taken = await service.extract_for_run(KEY, document, run)
            assert taken["model_proposals"] == {"kept": 1, "failed": None, "dropped": {
                "quote_not_on_cited_page": 1, "already_taken_by_rule": 1}}
            assert taken["recorded"] == 1 and taken["already_recorded"] == 6
            (row,) = [item async for item in env.db.chronology_assertions.find({"origin": "ai_model"})]
            assert row["kind"] == "position" and row["stance"] == "disputes" and row["review_state"] == "unreviewed"
            assert row["extraction"]["method"] == "llm" and row["extraction"]["model"] == "model-x"
            assert row["extraction"]["prompt_version"] == PROMPT_VERSION
            # Through the route it is listed like any other statement, as an unreviewed AI proposal.
            listed = await _listed(env)
            assert [item["origin"] for item in listed].count("ai_model") == 1

    _run(scenario)


def test_a_letter_read_by_older_rules_is_read_again_and_what_a_person_did_stands(monkeypatch) -> None:
    """The version of the rules changes, the letter does not."""
    async def scenario() -> None:
        from types import SimpleNamespace

        from rbac_backend.services.event_register import extraction, statements
        from rbac_backend.services.event_register.processor import RunProcessor

        closing = PAGE_2 + " This letter is issued without prejudice to our rights under the Contract."
        config = SimpleNamespace(EVENT_REGISTER_ENABLED=True, EVENT_REGISTER_SCOPES="*",
                                 EVENT_REGISTER_RUN_LEASE_SECONDS=60, EVENT_REGISTER_RUN_MAX_ATTEMPTS=2)

        async with _env(monkeypatch) as env:
            await _seed_letters(env, publish=False)
            await _publish_evidence(env.db, LETTER_ID, ORG, PROJECT, "run-1", [_page(1, PAGE_1), _page(2, closing)])
            head = await env.db.document_extraction_heads.find_one({"document_id": str(LETTER_ID)})

            async def run(version: str) -> Dict[str, int]:
                monkeypatch.setattr(statements, "EXTRACTOR_VERSION", version)
                name = f"{statements.EXTRACTOR_ID}@{version}"
                monkeypatch.setitem(extraction._EXTRACTORS, name, extraction._EXTRACTORS[extraction.DEFAULT_EXTRACTOR])
                return await RunProcessor(env.db, settings=config).process({
                    **KEY, "run_id": f"run-{version}", "document_id": str(LETTER_ID), "extractor": name,
                    "canonical_revision": head["canonical_revision"], "dry_run": False})

            first = await run("older")
            assert first["closing_reservations_kept_as_statements"] == 1
            assert first["events_opened"] == first["developments_appended"] == 6
            rows = [row async for row in env.db.chronology_assertions.find(KEY)]
            assert len(rows) == 7 and all(row["state"] == "active" for row in rows)
            denied = next(row for row in rows if row.get("stance") == "denies")
            requested = next(row for row in rows if row.get("stance") == "requests")
            # One statement is reviewed; of another, only the place in the register is.
            assert (await call(env, "POST", f"/statements/{denied['assertion_id']}/review", json={})).status_code == 200
            await env.db.event_developments.update_one(
                {"assertion_id": requested["assertion_id"]}, {"$set": {"review_state": "reviewed", "reviewed_by": "user-orgadmin"}})

            second = await run("newer")
            rows = {row["assertion_id"]: row async for row in env.db.chronology_assertions.find(KEY)}
            assert len(rows) == 13  # six read again, the reviewed one not repeated, nothing deleted
            assert rows[denied["assertion_id"]]["state"] == "active"
            assert [row["assertion_id"] for row in rows.values() if row.get("stance") == "denies"] == [denied["assertion_id"]]
            old = rows[requested["assertion_id"]]
            assert old["state"] == "superseded" and rows[old["superseded_by_assertion_id"]]["stance"] == "requests"

            assert second["developments_replaced_by_newer_rules"] == 4 and second["developments_marked_stale"] == 1
            developments = [row async for row in env.db.event_developments.find(KEY)]
            states = sorted(row["state"] for row in developments)
            assert states == ["active"] * (len(developments) - 5) + ["stale"] + ["superseded"] * 4
            stale = next(row for row in developments if row["state"] == "stale")
            assert stale["assertion_id"] == requested["assertion_id"] and "read_again" in stale["review_flags"]
            # An event left empty leaves the reading and stays on record.
            withdrawn = {row["event_uuid"] async for row in env.db.contractual_events.find({**KEY, "state": "withdrawn"})}
            assert withdrawn == {row["event_uuid"] for row in developments if row["state"] == "superseded"}

            third = await run("newer")
            assert third.get("developments_appended", 0) == 0 and third.get("events_opened", 0) == 0
            assert await env.db.chronology_assertions.count_documents(KEY) == 13

    _run(scenario)

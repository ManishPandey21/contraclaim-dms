"""Phase 6: what a reviewer may do to the register, through the real routes and a real database.

Opt-in: set ``LETTER_BENCH_PILOT_MONGODB_URI`` to a disposable replica set.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import httpx
import pytest

from rbac_backend.tests.integration.test_event_register_mongo import (
    BASE, KEY, ORG, OTHER_ORG, OTHER_PROJECT, PROJECT, _env, _run, _token,
)

pytestmark = pytest.mark.integration
REASON = "Checked against the letters of March 2026"
WRITES = (
    "/events/x/review", "/events/x/verify", "/events/x/correct", "/events/x/merge", "/events/x/unmerge",
    "/events/x/split", "/events/x/move-developments", "/developments/x/review", "/developments/x/verify",
    "/developments/x/reject", "/developments/x/restore",
)


async def post(env: Any, path: str, json: Optional[Dict[str, Any]] = None, name: Optional[str] = "orgadmin", *,
               org: str = ORG, project: str = PROJECT) -> httpx.Response:
    headers = {"X-Org-Id": org, "X-Proj-Id": project}
    if name:
        headers["Authorization"] = f"Bearer {_token(name)}"
    return await env._client.post(f"/api{BASE}{path}", headers=headers, json=json or {})


async def _second_person(env: Any) -> None:
    await env.db.users.insert_one({
        "_id": "user-second", "email": "second@example.com", "username": "second", "disabled": False,
        "account_type": "client_user", "roles": ["orgadmin"], "organization_id": ORG, "organizations": [ORG],
        "projects": [PROJECT]})


async def _two_events(env: Any) -> Dict[str, Any]:
    first = await env.event_with_statement("Late handover of Station 4 area")
    second = await env.store.create_event(KEY, title="Late possession of Station 4", origin="rule")
    assertion_id = await env.statement(3, 10, "The Engineer denies that the handover was late")
    development = await env.store.append_development(
        KEY, event_uuid=second["event_uuid"], assertion_id=assertion_id, kind="response",
        summary="Engineer denies late handover", origin="rule", development_date="2026-03-10",
        asserted_by={"party_role": "engineer"})
    return {"first": first, "second": second, "second_development": development, "second_assertion": assertion_id}


async def _developments(env: Any, code: str) -> list:
    response = await env.get(f"/events/{code}")
    assert response.status_code == 200, response.text
    return response.json()["developments"]


def test_every_review_route_is_closed_without_the_switch_a_login_the_permission_or_the_project(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch, enabled=False) as env:
            for path in WRITES:
                assert (await post(env, path, {"reason": REASON})).status_code == 404, path
        async with _env(monkeypatch) as env:
            seeded = await env.event_with_statement()
            code, development_id = seeded["event"]["event_code"], seeded["development"]["development_id"]
            real = [path.replace("/events/x", f"/events/{code}").replace("/developments/x", f"/developments/{development_id}")
                    for path in WRITES]
            body = {"reason": REASON, "note": None}
            for path in real:
                payload = {"reason": REASON} if not path.endswith(("review", "verify")) else {}
                if path.endswith("/merge"):
                    payload["into"] = code
                if path.endswith("split"):
                    payload.update(development_ids=[development_id], title="Other matter")
                if path.endswith("move-developments"):
                    payload.update(development_ids=[development_id], into=code)
                assert (await post(env, path, payload, name=None)).status_code == 401, path
                assert (await post(env, path, payload, name="member")).status_code == 403, path
                # Another organisation's administrator, in its own project: the event is not there.
                other = await post(env, path, payload, name="otherorgadmin", org=OTHER_ORG, project=OTHER_PROJECT)
                assert other.status_code == 404, (path, other.text)
                # The same administrator naming this project: refused before anything is read.
                crossed = await post(env, path, payload, name="otherorgadmin")
                assert crossed.status_code in {403, 404}, (path, crossed.text)
            assert body and await env.db.register_revisions.count_documents({"origin": "person"}) == 0

    _run(scenario)


def test_review_then_verification_by_a_different_person(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _second_person(env)
            seeded = await env.event_with_statement()
            code, development_id = seeded["event"]["event_code"], seeded["development"]["development_id"]
            # Verification needs a review first, and a different person.
            assert (await post(env, f"/developments/{development_id}/verify")).status_code == 409
            reviewed = await post(env, f"/developments/{development_id}/review", {"note": "matches page 2"})
            assert reviewed.status_code == 200, reviewed.text
            assert reviewed.json()["review_state"] == "reviewed" and reviewed.json()["reviewed_by"] == "user-orgadmin"
            assert (await post(env, f"/developments/{development_id}/review")).status_code == 409
            assert (await post(env, f"/developments/{development_id}/verify")).status_code == 409
            verified = await post(env, f"/developments/{development_id}/verify", name="second")
            assert verified.status_code == 200 and verified.json()["verified_by"] == "user-second"
            assert (await post(env, f"/events/{code}/review")).json()["review_state"] == "reviewed"
            assert (await post(env, f"/events/{code}/verify", name="second")).json()["review_state"] == "verified"
            # Checking the development says nothing about the statement behind it, which has its own check.
            statement = await env.db.chronology_assertions.find_one({"assertion_id": seeded["assertion_id"]})
            assert statement.get("review_state") in (None, "unreviewed")
            history = (await env.get(f"/revisions/development/{development_id}")).json()["items"]
            assert [row["action"] for row in history][-2:] == ["reviewed", "verified"]

    _run(scenario)


def test_a_correction_describes_the_event_and_cannot_state_an_outcome(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            seeded = await env.event_with_statement()
            code = seeded["event"]["event_code"]
            done = await post(env, f"/events/{code}/correct",
                              {"reason": REASON, "title": "Late handover of the Station 4 work area", "location": "Station 4"})
            assert done.status_code == 200, done.text
            event = done.json()
            assert event["title"] == "Late handover of the Station 4 work area" and event["revision"] == 2
            assert sorted(event["human_edited_fields"]) == ["location", "title"]
            # No field exists for responsibility, entitlement or an outcome.
            for field in ("responsible_party", "entitlement", "established", "outcome", "review_state", "state"):
                refused = await post(env, f"/events/{code}/correct", {"reason": REASON, field: "employer"})
                assert refused.status_code == 422, field
            # A reason is required, and a stale copy is refused.
            assert (await post(env, f"/events/{code}/correct", {"title": "x"})).status_code == 422
            stale = await post(env, f"/events/{code}/correct", {"reason": REASON, "title": "Other", "expected_revision": 1})
            assert stale.status_code == 409
            history = (await env.get(f"/revisions/event/{event['event_uuid']}")).json()["items"]
            assert history[-1]["action"] == "corrected" and history[-1]["actor_id"] == "user-orgadmin"
            assert history[-1]["before"]["title"] == "Late handover of Station 4 area"

    _run(scenario)


def test_a_rejected_development_leaves_every_reading_and_can_be_restored(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            seeded = await env.event_with_statement()
            code, development_id = seeded["event"]["event_code"], seeded["development"]["development_id"]
            await post(env, f"/developments/{development_id}/review")
            assert (await post(env, f"/developments/{development_id}/reject", {"reason": "short"})).status_code == 422
            rejected = await post(env, f"/developments/{development_id}/reject", {"reason": REASON})
            assert rejected.status_code == 200 and rejected.json()["state"] == "withdrawn"
            assert rejected.json()["withdrawn_by"] == "user-orgadmin"
            assert await _developments(env, code) == []
            assert (await post(env, f"/developments/{development_id}/reject", {"reason": REASON})).status_code == 409
            assert (await post(env, f"/developments/{development_id}/review")).status_code in {200, 409}
            # The statement is untouched and still on record.
            assert await env.db.chronology_assertions.count_documents({"assertion_id": seeded["assertion_id"]}) == 1
            restored = await post(env, f"/developments/{development_id}/restore", {"reason": REASON})
            assert restored.status_code == 200, restored.text
            assert restored.json()["state"] == "active"
            assert len(await _developments(env, code)) == 1

    _run(scenario)


def test_merge_keeps_both_event_ids_and_unmerge_gives_each_event_its_own_back(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            seeded = await _two_events(env)
            kept, absorbed = seeded["first"]["event"], seeded["second"]
            merged = await post(env, f"/events/{absorbed['event_code']}/merge", {"into": kept["event_code"], "reason": REASON})
            assert merged.status_code == 200, merged.text
            assert merged.json()["event_code"] == kept["event_code"]
            # The absorbed Event ID leads to the event it joined, which now holds both developments.
            through_old = (await env.get(f"/events/{absorbed['event_code']}")).json()
            assert through_old["event_code"] == kept["event_code"] and through_old["reached_through_merge"] and len(through_old["developments"]) == 2
            assert (await env.get("/events")).json()["total"] == 1
            # A statement that arrives after the merge stays with the joined event at an unmerge.
            later = await env.statement(4, 10, "The Contractor records the continuing delay")
            await env.store.append_development(KEY, event_uuid=kept["event_uuid"], assertion_id=later, kind="other",
                                               summary="Continuing delay recorded", origin="rule")
            undone = await post(env, f"/events/{absorbed['event_code']}/unmerge", {"reason": REASON})
            assert undone.status_code == 200, undone.text
            assert undone.json()["event_code"] == absorbed["event_code"] and undone.json()["state"] == "active"
            assert (await env.get("/events")).json()["total"] == 2
            back = await _developments(env, absorbed["event_code"])
            assert [row["development_id"] for row in back] == [seeded["second_development"]["development_id"]]
            assert len(await _developments(env, kept["event_code"])) == 2
            assert (await post(env, f"/events/{absorbed['event_code']}/unmerge", {"reason": REASON})).status_code == 409
            actions = [row["action"] for row in
                       (await env.get(f"/revisions/event/{absorbed['event_uuid']}")).json()["items"]]
            assert actions == ["created", "merged", "unmerged"]

    _run(scenario)


def test_split_and_move_take_only_the_named_developments_and_later_runs_respect_them(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            seeded = await env.event_with_statement()
            event, first_id = seeded["event"], seeded["development"]["development_id"]
            other_statement = await env.statement(5, 10, "The Contractor requests release of the retention money")
            await env.store.claim_placement(KEY, other_statement, "worker-1")
            await env.store.settle_placement(KEY, other_statement, "worker-1", event["event_uuid"])
            wrong = await env.store.append_development(
                KEY, event_uuid=event["event_uuid"], assertion_id=other_statement, kind="other",
                summary="Request for release of retention", origin="rule")
            both = [first_id, wrong["development_id"]]
            # A split leaves something behind, and takes only developments of this event.
            assert (await post(env, f"/events/{event['event_code']}/split",
                               {"development_ids": both, "title": "Retention", "reason": REASON})).status_code == 422
            assert (await post(env, f"/events/{event['event_code']}/split",
                               {"development_ids": ["nope"], "title": "Retention", "reason": REASON})).status_code == 422
            split = await post(env, f"/events/{event['event_code']}/split",
                               {"development_ids": [wrong["development_id"]], "title": "Release of retention money",
                                "reason": REASON})
            assert split.status_code == 200, split.text
            created = split.json()
            assert created["event_code"] != event["event_code"] and created["origin"] == "person"
            assert created["split_from_event_uuid"] == event["event_uuid"]
            assert [row["development_id"] for row in await _developments(env, created["event_code"])] == [wrong["development_id"]]
            assert [row["development_id"] for row in await _developments(env, event["event_code"])] == [first_id]
            # A later run finds the statement where the person put it.
            placement = await env.store.claim_placement(KEY, other_statement, "worker-2")
            assert placement["event_uuid"] == created["event_uuid"]
            # Move it back, then the same move again is refused.
            moved = await post(env, f"/events/{created['event_code']}/move-developments",
                               {"into": event["event_code"], "development_ids": [wrong["development_id"]], "reason": REASON})
            assert moved.status_code == 200, moved.text
            assert len(await _developments(env, event["event_code"])) == 2
            again = await post(env, f"/events/{created['event_code']}/move-developments",
                               {"into": event["event_code"], "development_ids": [wrong["development_id"]], "reason": REASON})
            assert again.status_code == 422
            history = (await env.get(f"/revisions/development/{wrong['development_id']}")).json()["items"]
            assert [row["action"] for row in history] == ["appended", "split", "moved"]
            assert all(row["actor_id"] == "user-orgadmin" for row in history[1:])

    _run(scenario)


def test_a_change_made_after_a_review_keeps_its_own_history_row(monkeypatch) -> None:
    """A review is written to the history without changing the event's own number. A correction, a merge, an
    unmerge and a split that follow one must each still get a history row of their own."""
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _second_person(env)
            seeded = await _two_events(env)
            kept, other = seeded["first"]["event"], seeded["second"]
            for event in (kept, other):
                assert (await post(env, f"/events/{event['event_code']}/review")).status_code == 200
                assert (await post(env, f"/events/{event['event_code']}/verify", name="second")).status_code == 200
            steps = (
                (f"/events/{kept['event_code']}/correct", {"title": "Late handover of the Station 4 area", "reason": REASON}),
                (f"/events/{other['event_code']}/merge", {"into": kept["event_code"], "reason": REASON}),
                (f"/events/{other['event_code']}/unmerge", {"reason": REASON}),
                (f"/events/{kept['event_code']}/correct", {"location": "Station 4", "reason": REASON}),
            )
            for path, body in steps:
                answer = await post(env, path, body)
                assert answer.status_code == 200, (path, answer.text)
            history = {}
            async for row in env.db.register_revisions.find({**KEY, "record_kind": "event"}).sort([("revision", 1)]):
                history.setdefault(row["record_id"], []).append((row["revision"], row["action"]))
            kept_actions = [action for _, action in history[kept["event_uuid"]]]
            other_actions = [action for _, action in history[other["event_uuid"]]]
            assert kept_actions[-4:] == ["reviewed", "verified", "corrected", "corrected"], kept_actions
            assert other_actions[-4:] == ["reviewed", "verified", "merged", "unmerged"], other_actions
            for rows in history.values():
                numbers = [number for number, _ in rows]
                assert numbers == sorted(set(numbers))

    _run(scenario)

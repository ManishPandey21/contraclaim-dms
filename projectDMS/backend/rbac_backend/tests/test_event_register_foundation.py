"""The event register's rules that need no database.

What it pins:

* no record of the register has a field that states a conclusion (established,
  proven, breach, time-barred, entitled, a stored standing or lifecycle), and
  a document carrying one at any depth is refused before it is written;
* an identifier made from a source is the same every time, and an Event ID has
  one form;
* the Live Working view shows an unreviewed suggestion at once and says that
  it is one; the Reviewed view needs a person's review, a page citation and a
  source that has not changed; the Evidence-grade view needs a second,
  different person, a reviewed statement and no open flag;
* review never turns a party's position into anything else;
* a due date is the trigger date plus the provision's time limit, and is not
  invented when either is missing or the limit is in working days;
* a date that passed without a response is reported as that, never as a breach;
* a determination a party merely refers to is not a determination issued;
* the read service contains no write;
* the migration creates and drops indexes only.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest
from pydantic import BaseModel

from rbac_backend.migrations import catalog
from rbac_backend.migrations import v20261226_0001_event_register_indexes as migration
from rbac_backend.models import event_register as models
from rbac_backend.services.event_register import identifiers, lifecycle, store, views

NOW = datetime(2026, 12, 26, tzinfo=timezone.utc)
CITATION = {"document_id": "doc-1", "canonical_revision": 2, "page_number": 3, "start": 10, "end": 90}


def _development(**extra: Any) -> Dict[str, Any]:
    return {"development_id": "d1", "event_uuid": "e" * 32, "assertion_id": "a1", "citation": CITATION,
            "kind": "notice", "summary": "Notice of delay given", "origin": "rule", "review_state": "unreviewed",
            "state": "active", "review_flags": [], "asserted_by": {"party_role": "contractor"}, **extra}


def _assertion(**extra: Any) -> Dict[str, Any]:
    return {"assertion_id": "a1", "citation": CITATION, "kind": "position", "review_state": "unreviewed",
            "state": "active", "review_flags": [], **extra}


# --------------------------------------------------------------------------- #
def _model_classes() -> List[type]:
    return [item for _, item in inspect.getmembers(models, inspect.isclass)
            if issubclass(item, BaseModel) and item.__module__ == models.__name__]


def test_no_record_has_a_field_that_states_a_conclusion() -> None:
    classes = _model_classes()
    assert len(classes) >= 14
    for model in classes:
        clash = set(model.model_fields) & models.FORBIDDEN_STORED_FIELDS
        assert not clash, (model.__name__, clash)
        for name in model.model_fields:
            for word in ("established", "proven", "breach", "time_bar", "entitled", "standing", "liab"):
                assert word not in name, (model.__name__, name)


def test_review_vocabulary_has_no_word_for_truth() -> None:
    assert {item.value for item in models.ReviewState} == {"unreviewed", "reviewed", "verified", "rejected"}
    assert {item.value for item in models.Origin} == {"rule", "ai_model", "person"}
    # Quantities are claimed or assessed, each with who said so; nothing else can be stored.
    with pytest.raises(Exception):
        models.AttributedValue(value=30, unit="days", basis="established", stated_by={})
    with pytest.raises(Exception):
        models.AttributedValue(value=30, unit="days", basis="claimed")  # nobody named


@pytest.mark.parametrize("document", [
    {"title": "x", "standing": "tribunal_or_court_finding"},
    {"title": "x", "detail": {"is_breach": True}},
    {"title": "x", "rows": [{"ok": 1}, {"time_barred": True}]},
    {"lifecycle_stage": "resolved"},
    {"obligation_state": "missed"},
])
def test_a_document_storing_a_conclusion_is_refused(document: Dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="computed at read"):
        models.assert_storable(document)
    models.assert_storable({"title": "x", "review_state": "reviewed", "origin": "rule"})


def test_identifiers_are_stable_and_distinct() -> None:
    first = identifiers.assertion_id("doc", 2, "rules@1", 3, 10, 90, "position", "notice")
    assert first == identifiers.assertion_id("doc", 2, "rules@1", 3, 10, 90, "position", "notice")
    assert first != identifiers.assertion_id("doc", 3, "rules@1", 3, 10, 90, "position", "notice")  # new revision
    assert first != identifiers.assertion_id("doc", 2, "rules@2", 3, 10, 90, "position", "notice")  # new extractor
    assert identifiers.run_id("doc", 2, "rules@1") == identifiers.run_id("doc", 2, "rules@1")
    assert identifiers.development_id("e1", "a1") != identifiers.development_id("e2", "a1")
    assert identifiers.event_code("KNPCC05", 7) == "EVT-KNPCC05-000007"
    assert identifiers.project_code("KNPCC-05 ", "x") == "KNPCC05"
    assert identifiers.project_code(None, "6d7c545c-e212") == "6D7C545C"
    assert identifiers.graph_key("o", "p", "event", "u") == "o:p:event:u"
    with pytest.raises(ValueError):
        identifiers.event_code("X", 0)
    models.ContractualEvent(event_uuid="a" * 32, event_code="EVT-KNPCC05-000007", organization_id="o", project_id="p",
                            title="t", origin="rule", created_at=NOW, updated_at=NOW)


# --------------------------------------------------------------------------- #
def test_live_view_shows_an_unreviewed_suggestion_and_labels_it() -> None:
    development, assertion = _development(origin="ai_model"), _assertion()
    assert views.in_view(views.LIVE_WORKING, development, assertion)
    assert not views.in_view(views.REVIEWED, development, assertion)
    assert not views.in_view(views.EVIDENCE_GRADE, development, assertion)
    label = views.development_label(development, assertion)
    assert label["unreviewed"] and label["label"] == "Unreviewed suggestion (AI model)"
    assert label["standing"] == "ai_generated_assessment"


def test_reviewed_view_needs_a_person_a_page_and_a_current_source() -> None:
    reviewed = _development(review_state="reviewed", reviewed_by="u1")
    assert views.in_view(views.REVIEWED, reviewed, _assertion())
    assert not views.in_view(views.EVIDENCE_GRADE, reviewed, _assertion())
    # No page citation: a development a person typed without a statement.
    assert not views.in_view(views.REVIEWED, _development(review_state="reviewed", assertion_id=None, citation=None), None)
    # The source changed after the review.
    assert not views.in_view(views.REVIEWED, _development(review_state="reviewed", state="stale"), _assertion())
    assert not views.in_view(views.REVIEWED, reviewed, _assertion(state="stale"))
    # ...but it stays visible, labelled, in the working view.
    assert views.in_view(views.LIVE_WORKING, _development(review_state="reviewed", state="stale"), _assertion())
    assert not views.in_view(views.LIVE_WORKING, _development(review_state="rejected"), _assertion())


def test_evidence_grade_needs_a_second_different_person() -> None:
    verified = _development(review_state="verified", reviewed_by="u1", verified_by="u2")
    checked = _assertion(review_state="reviewed")
    assert views.in_view(views.EVIDENCE_GRADE, verified, checked)
    assert views.development_label(verified, checked)["standing"] == "reviewer_approved_assessment"
    # The same person twice is one person.
    same = _development(review_state="verified", reviewed_by="u1", verified_by="u1")
    assert not views.in_view(views.EVIDENCE_GRADE, same, checked)
    # The statement itself was never reviewed.
    assert not views.in_view(views.EVIDENCE_GRADE, verified, _assertion())
    # An open flag on the page or the date.
    assert not views.in_view(views.EVIDENCE_GRADE, verified, _assertion(review_state="reviewed", review_flags=["ambiguous_date"]))
    # A person's entry with no statement behind it never gets there.
    assert not views.in_view(views.EVIDENCE_GRADE, _development(review_state="verified", reviewed_by="u1",
                                                              verified_by="u2", assertion_id=None), None)


def test_review_does_not_change_whose_statement_it_is() -> None:
    verified = _development(review_state="verified", reviewed_by="u1", verified_by="u2")
    label = views.development_label(verified, _assertion(review_state="reviewed"))
    assert label["is_party_position"] is True
    assert label["statement_of"] == {"party_role": "contractor"}
    assert label["standing"] not in {"tribunal_or_court_finding", "engineers_determination", "party_admission"}
    for text in (label["label"],):
        for word in ("true", "fact", "established", "proven"):
            assert word not in text.lower()


def test_select_orders_by_date_and_keeps_undated_last() -> None:
    rows = [_development(development_id="b", development_date="2026-03-02"),
            _development(development_id="c", development_date=None),
            _development(development_id="a", development_date="2026-01-15")]
    assert [row["development_id"] for row in views.select(views.LIVE_WORKING, rows, {"a1": _assertion()})] == ["a", "b", "c"]
    with pytest.raises(ValueError):
        views.in_view("final", rows[0], None)


# --------------------------------------------------------------------------- #
def test_due_date_is_trigger_plus_limit_and_is_never_invented() -> None:
    assert lifecycle.due_date("2026-01-31", {"number": 28, "unit": "days"}) == date(2026, 2, 28)
    assert lifecycle.due_date(date(2026, 1, 31), {"number": 1, "unit": "months"}) == date(2026, 2, 28)
    assert lifecycle.due_date("2026-01-10", {"number": 2, "unit": "weeks"}) == date(2026, 1, 24)
    assert lifecycle.due_date("2024-02-29", {"number": 1, "unit": "years"}) == date(2025, 2, 28)
    assert lifecycle.due_date(None, {"number": 28, "unit": "days"}) is None
    assert lifecycle.due_date("2026-01-31", None) is None
    assert lifecycle.due_date("2026-01-31", {"number": 14, "unit": "working_days"}) is None
    assert lifecycle.due_date("not a date", {"number": 14, "unit": "days"}) is None


def test_obligation_state_is_computed_from_dates() -> None:
    entry = {"entry_id": "p1", "clause_no": "20.1", "time_limit": {"number": 28, "unit": "days", "counted_from": "awareness"}}
    base = {"instance_id": "i1", "entry_id": "p1", "trigger_date": "2026-03-01", "trigger_date_type": "occurrence"}

    def state(instance: Dict[str, Any], on: str, entry_row: Any = entry) -> Dict[str, Any]:
        return lifecycle.obligation_state(instance, entry_row, as_of=date.fromisoformat(on), entry_reliable=True)

    pending = state(base, "2026-03-20")
    assert (pending["state"], pending["due_date"], pending["days_remaining"]) == ("pending", "2026-03-29", 9)
    assert pending["basis"] == {"trigger_date": "2026-03-01", "trigger_date_type": "occurrence",
                                "time_limit": entry["time_limit"], "clause_no": "20.1"}
    assert state(base, "2026-03-29")["state"] == "pending"  # the last day is still in time
    missed = state(base, "2026-03-30")
    assert missed["state"] == "missed" and missed["reason"] == "The date passed with no response on record"
    assert state({**base, "response_date": "2026-03-29"}, "2026-06-01")["state"] == "met"
    late = state({**base, "response_date": "2026-04-02"}, "2026-06-01")
    assert (late["state"], late["days_late"]) == ("met_late", 4)
    assert state({**base, "trigger_date": None}, "2026-03-20")["state"] == "not_determinable"
    assert state(base, "2026-03-20", None)["state"] == "not_determinable"
    working = {**entry, "time_limit": {"number": 14, "unit": "working_days", "counted_from": "receipt"}}
    assert state(base, "2026-03-20", working)["reason"].startswith("The time limit is in working days")
    # Nothing the engine says is a conclusion about fault.
    for result in (pending, missed, late):
        text = " ".join(str(value) for value in result.values()).lower()
        for word in ("breach", "time-bar", "time_bar", "default", "liable"):
            assert word not in text
    # An entry that is withheld makes the state unreliable, not absent.
    assert lifecycle.obligation_state(base, entry, as_of=date(2026, 3, 20), entry_reliable=False)["reliable"] is False


def test_a_provision_is_relied_on_only_when_verified_by_another_person_and_its_clause_stands() -> None:
    entry = {"state": "active", "review_state": "verified", "proposed_by": "u1", "verified_by": "u2"}
    assert lifecycle.provision_readable_for_reliance(entry, True)
    assert not lifecycle.provision_readable_for_reliance(entry, False)  # clause corrected, superseded, deauthorised
    assert not lifecycle.provision_readable_for_reliance({**entry, "verified_by": "u1"}, True)
    assert not lifecycle.provision_readable_for_reliance({**entry, "review_state": "reviewed"}, True)
    assert not lifecycle.provision_readable_for_reliance({**entry, "reassessment_required": True}, True)
    assert not lifecycle.provision_readable_for_reliance({**entry, "state": "withdrawn"}, True)
    assert not lifecycle.provision_readable_for_reliance(None, True)


def test_lifecycle_reports_steps_with_their_basis() -> None:
    developments = [
        {"development_id": "d1", "kind": "occurrence"}, {"development_id": "d2", "kind": "notice"},
        {"development_id": "d3", "kind": "response"}, {"development_id": "d4", "kind": "determination"},
        {"development_id": "d5", "kind": "determination", "decision_id": "dec-unverified"},
    ]
    result = lifecycle.event_lifecycle(developments, obligation_instances=[{"instance_id": "i1"}],
                                       linked_claim_ids=["c1"])
    steps = {row["step"]: row for row in result["steps"]}
    assert [row["step"] for row in result["steps"]] == list(lifecycle.STEPS)
    assert steps["notice_given"]["basis"] == ["d2"] and steps["obligation_identified"]["basis"] == ["i1"]
    assert steps["claim_submitted"]["basis"] == ["claim:c1"]
    # A party referring to a determination is not a determination issued...
    assert steps["determination_reported"]["basis"] == ["d4", "d5"] and not steps["determination_issued"]["on_record"]
    assert not steps["resolved"]["on_record"] and not steps["potential_claim"]["on_record"]
    # ...until it is held as a decision document that may be relied on.
    held = lifecycle.event_lifecycle(developments, reliable_decision_ids=["dec-unverified"])
    assert {row["step"]: row for row in held["steps"]}["determination_issued"]["basis"] == ["d5"]
    assert held["latest_step"] == "determination_issued" and held["computed"] is True


def test_snapshot_digest_ignores_order_and_changes_with_a_revision() -> None:
    members = [{"kind": "event", "id": "e1", "revision": 2}, {"kind": "development", "id": "d1", "revision": 1}]
    assert store.snapshot_digest(members) == store.snapshot_digest(list(reversed(members)))
    assert store.snapshot_digest(members) != store.snapshot_digest([{**members[0], "revision": 3}, members[1]])


# --------------------------------------------------------------------------- #
def test_the_read_service_and_the_computed_modules_write_nothing() -> None:
    root = Path(inspect.getfile(views)).parent
    writes = {"insert_one", "insert_many", "update_one", "update_many", "replace_one", "delete_one", "delete_many",
              "find_one_and_update", "find_one_and_replace", "find_one_and_delete", "bulk_write", "drop"}
    for name in ("service.py", "views.py", "lifecycle.py", "identifiers.py"):
        tree = ast.parse((root / name).read_text(encoding="utf-8"))
        called = {node.func.attr for node in ast.walk(tree)
                  if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)}
        assert not (called & writes), (name, called & writes)


def test_every_route_is_behind_the_switch_and_the_writes_are_the_listed_ones() -> None:
    from rbac_backend.core.config import settings
    from rbac_backend.routers import event_register

    assert settings.EVENT_REGISTER_ENABLED is False
    # Phase 2 added the statement and party role routes. Every write is listed here by name, so a new
    # one cannot arrive unnoticed.
    writes = {
        ("POST", "/event-register/documents/{document_id}/statements"),
        ("POST", "/event-register/statements/{assertion_id}/review"),
        ("POST", "/event-register/statements/{assertion_id}/verify"),
        ("POST", "/event-register/statements/{assertion_id}/reject"),
        ("POST", "/event-register/statements/{assertion_id}/correct"),
        ("POST", "/event-register/party-roles/propose"),
        ("PUT", "/event-register/party-roles/{party_key}"),
        ("POST", "/event-register/events/{reference}/review"),
        ("POST", "/event-register/events/{reference}/verify"),
        ("POST", "/event-register/events/{reference}/correct"),
        ("POST", "/event-register/events/{reference}/merge"),
        ("POST", "/event-register/events/{reference}/unmerge"),
        ("POST", "/event-register/events/{reference}/split"),
        ("POST", "/event-register/events/{reference}/move-developments"),
        ("POST", "/event-register/developments/{development_id}/review"),
        ("POST", "/event-register/developments/{development_id}/verify"),
        ("POST", "/event-register/developments/{development_id}/reject"),
        ("POST", "/event-register/developments/{development_id}/restore"),
        ("POST", "/event-register/events/{reference}/record-links"),
        ("POST", "/event-register/record-links/{link_id}/review"),
        ("POST", "/event-register/record-links/{link_id}/verify"),
        ("POST", "/event-register/record-links/{link_id}/withdraw"),
        ("POST", "/event-register/potential-claims"),
        ("POST", "/event-register/potential-claims/{potential_claim_uuid}/change"),
        ("POST", "/event-register/potential-claims/{potential_claim_uuid}/review"),
        ("POST", "/event-register/potential-claims/{potential_claim_uuid}/withdraw"),
        ("POST", "/event-register/potential-claims/{potential_claim_uuid}/link-claim"),
    }
    assert len(event_register.router.routes) == 41  # the export of Phase 7 is a GET and writes no register record
    found = set()
    for route in event_register.router.routes:
        if route.methods != {"GET"}:
            found.update((method, route.path) for method in route.methods)
        assert route.path.startswith("/event-register/")
        assert event_register.register_enabled in [item.call for item in route.dependant.dependencies], route.path
    assert found == writes


class _FakeCollection:
    def __init__(self) -> None:
        self.created: List[str] = []
        self.dropped: List[str] = []

    async def create_index(self, keys: Any, **kwargs: Any) -> str:
        self.created.append(kwargs["name"])
        return kwargs["name"]

    async def drop_index(self, name: str) -> None:
        self.dropped.append(name)


class _FakeDb(dict):
    def __getitem__(self, name: str) -> _FakeCollection:
        return self.setdefault(name, _FakeCollection())


def test_migration_is_registered_in_order_and_touches_only_new_collections() -> None:
    versions = [item.version for item in catalog.MIGRATIONS]
    # In order, and present: later migrations may follow it.
    assert versions == sorted(versions) and migration.VERSION in versions
    assert {index["collection"] for index in store.INDEXES} <= set(store.COLLECTIONS)
    names = [index["name"] for index in store.INDEXES]
    assert len(names) == len(set(names)) and all(name.startswith("reg_") for name in names)

    db = _FakeDb()
    planned = asyncio.run(migration.upgrade(db, True))
    assert planned.status == "dry_run" and not db and not planned.warnings and len(planned.notices) == 2
    applied = asyncio.run(migration.upgrade(db, False))
    assert applied.status == "applied" and set(db) <= set(store.COLLECTIONS)
    assert sorted(name for item in db.values() for name in item.created) == sorted(names)
    assert {row["operation"] for row in applied.operations} == {"create_index"}
    reversed_ = asyncio.run(migration.downgrade(db, False))
    assert {row["operation"] for row in reversed_.operations} == {"drop_index"}
    assert sorted(name for item in db.values() for name in item.dropped) == sorted(names)

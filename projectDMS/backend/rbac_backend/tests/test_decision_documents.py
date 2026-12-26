"""Decision documents: classification, source verification, later orders.

Owner's decisions of 26 December 2026: only a Super Admin or an Organisation
Admin of the organisation classifies an award, judgment or order; classifying
establishes nothing; a different person verifies the source before anything
can be relied on; duplicates are refused; later stays and challenges are
recorded; nothing is deleted.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from rbac_backend.services import decision_documents as module
from rbac_backend.services.decision_documents import (
    CLASSIFIER_ROLES,
    DecisionConflict,
    DecisionDocumentService,
    DecisionError,
    DecisionForbidden,
    DecisionNotFound,
    reliance_eligible,
)


def _matches(doc: Dict[str, Any], query: Dict[str, Any]) -> bool:
    for key, expected in (query or {}).items():
        actual = doc.get(key)
        if isinstance(expected, dict) and "$in" in expected:
            if actual not in expected["$in"]:
                return False
        elif actual != expected:
            return False
    return True


class _Cursor:
    def __init__(self, rows: List[Dict[str, Any]]) -> None:
        self.rows = rows

    def __aiter__(self):
        self._it = iter(self.rows)
        return self

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration

    async def to_list(self, length=None):
        return list(self.rows)


class _Collection:
    def __init__(self) -> None:
        self.rows: List[Dict[str, Any]] = []

    async def insert_one(self, doc, **_kwargs):
        self.rows.append(dict(doc))
        return SimpleNamespace(inserted_id=doc.get("_id"))

    async def find_one(self, query, *_args, **_kwargs):
        for row in self.rows:
            if _matches(row, query):
                return dict(row)
        return None

    def find(self, query=None, *_args, **_kwargs):
        return _Cursor([dict(row) for row in self.rows if _matches(row, query or {})])

    async def update_one(self, query, update, **_kwargs):
        for row in self.rows:
            if _matches(row, query):
                row.update(update.get("$set") or {})
                return SimpleNamespace(modified_count=1)
        return SimpleNamespace(modified_count=0)


class _Db(dict):
    def __getitem__(self, name: str) -> _Collection:
        return self.setdefault(name, _Collection())

    def __getattr__(self, name: str) -> _Collection:
        return self[name]


class _Audit:
    def __init__(self, _db: Any) -> None:
        pass

    async def emit(self, **_kwargs: Any) -> None:
        return None


@pytest.fixture(autouse=True)
def _quiet_audit(monkeypatch):
    from rbac_backend.services import audit_event_service

    monkeypatch.setattr(audit_event_service, "AuditEventService", _Audit)


def _user(uid: str, *roles: str, org: str = "org-A", staff: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        id=uid,
        roles=list(roles),
        organization_id=org,
        organizations=[org],
        account_type="contraclaim_staff" if staff else "client_user",
    )


SUPER = _user("root", "superadmin")
ADMIN_1 = _user("admin-1", "orgadmin")
ADMIN_2 = _user("admin-2", "orgadmin")
OTHER_ORG_ADMIN = _user("admin-x", "orgadmin", org="org-B")
PROJECT_ADMIN = _user("pa-1", "projectadmin")
MEMBER = _user("member-1", "member")
STAFF = _user("staff-1", "orgadmin", staff=True)


def _db() -> _Db:
    db = _Db()
    db["documents"].rows = [
        {"_id": "doc-award", "organization_id": "org-A", "project_id": "proj-A", "sha256": "aaa"},
        {"_id": "doc-copy", "organization_id": "org-A", "project_id": "proj-A", "sha256": "aaa"},
        {"_id": "doc-order", "organization_id": "org-A", "project_id": "proj-A", "sha256": "bbb"},
        {"_id": "doc-letter", "organization_id": "org-A", "project_id": "proj-A", "sha256": "ccc"},
        {"_id": "doc-elsewhere", "organization_id": "org-B", "project_id": "proj-B", "sha256": "ddd"},
    ]
    return db


def _award(**overrides: Any) -> Dict[str, Any]:
    fields = dict(
        org_id="org-A",
        project_id="proj-A",
        document_id="doc-award",
        kind="arbitral_award",
        issuing_authority="Arbitral Tribunal (Sole Arbitrator)",
        case_reference="ARB/12/2025",
        parties=["Contractor", "Employer"],
        decision_date="2026-11-30",
        reason="Signed award received from counsel",
    )
    fields.update(overrides)
    return fields


async def _verified(svc: DecisionDocumentService, **overrides: Any) -> Dict[str, Any]:
    record = await svc.classify(ADMIN_1, **_award(**overrides))
    return await svc.verify_source(
        ADMIN_2,
        org_id="org-A",
        project_id="proj-A",
        decision_id=record["decision_id"],
        method="certified_copy",
        note="Compared with the certified copy held by counsel",
    )


def test_award_judgment_and_order_are_for_super_admin_and_organisation_admin_only():
    for kind in ("arbitral_award", "court_judgment", "court_order"):
        assert CLASSIFIER_ROLES[kind] == {"super_admin", "organisation_admin"}


async def test_classifying_establishes_nothing():
    svc = DecisionDocumentService(_db())
    record = await svc.classify(ADMIN_1, **_award())
    assert record["status"] == "classified_unverified"
    assert record["reliance_eligible"] is False
    assert reliance_eligible(record) is False
    assert record["classified_by"] == "admin-1"


@pytest.mark.parametrize("who", [PROJECT_ADMIN, MEMBER, OTHER_ORG_ADMIN, STAFF])
async def test_only_the_named_roles_classify_an_award(who):
    svc = DecisionDocumentService(_db())
    with pytest.raises(DecisionForbidden):
        await svc.classify(who, **_award())
    assert svc.db[module.DECISIONS].rows == []


async def test_a_super_admin_classifies_anywhere():
    svc = DecisionDocumentService(_db())
    assert (await svc.classify(SUPER, **_award()))["classified_by_role"] == "super_admin"


async def test_a_project_admin_may_classify_a_determination_but_not_an_award():
    svc = DecisionDocumentService(_db())
    record = await svc.classify(
        PROJECT_ADMIN, **_award(kind="engineers_determination", document_id="doc-letter", case_reference="ED/07")
    )
    assert record["kind_label"] == "Engineer's Determination"


@pytest.mark.parametrize(
    "field,value",
    [
        ("issuing_authority", " "),
        ("case_reference", ""),
        ("parties", ["Contractor"]),
        ("decision_date", "not a date"),
        ("decision_date", "2999-01-01"),
        ("reason", "short"),
        ("kind", "letter"),
    ],
)
async def test_every_detail_is_mandatory(field, value):
    svc = DecisionDocumentService(_db())
    with pytest.raises(DecisionError):
        await svc.classify(ADMIN_1, **_award(**{field: value}))
    assert svc.db[module.DECISIONS].rows == []


async def test_a_document_of_another_project_is_not_found():
    svc = DecisionDocumentService(_db())
    with pytest.raises(DecisionNotFound):
        await svc.classify(ADMIN_1, **_award(document_id="doc-elsewhere"))


async def test_duplicates_are_refused_by_document_content_and_case_details():
    svc = DecisionDocumentService(_db())
    await svc.classify(ADMIN_1, **_award())
    with pytest.raises(DecisionConflict):
        await svc.classify(ADMIN_2, **_award())
    with pytest.raises(DecisionConflict):
        await svc.classify(ADMIN_2, **_award(document_id="doc-copy", case_reference="OTHER/1"))
    with pytest.raises(DecisionConflict):
        await svc.classify(ADMIN_2, **_award(document_id="doc-order", case_reference="arb 12 2025"))
    assert len(svc.db[module.DECISIONS].rows) == 1


async def test_the_classifier_cannot_verify_the_source_themselves():
    svc = DecisionDocumentService(_db())
    record = await svc.classify(ADMIN_1, **_award())
    with pytest.raises(DecisionForbidden):
        await svc.verify_source(
            ADMIN_1, org_id="org-A", project_id="proj-A", decision_id=record["decision_id"],
            method="certified_copy", note="Compared with the certified copy",
        )
    assert svc.db[module.DECISIONS].rows[0]["status"] == "classified_unverified"


async def test_a_different_person_verifies_and_only_then_is_it_eligible():
    svc = DecisionDocumentService(_db())
    verified = await _verified(svc)
    assert verified["status"] == "source_verified"
    assert verified["source_verification"]["verified_by"] == "admin-2"
    assert verified["reliance_eligible"] is True


async def test_verification_is_refused_when_the_stored_file_changed():
    svc = DecisionDocumentService(_db())
    record = await svc.classify(ADMIN_1, **_award())
    svc.db["documents"].rows[0]["sha256"] = "changed"
    with pytest.raises(DecisionConflict):
        await svc.verify_source(
            ADMIN_2, org_id="org-A", project_id="proj-A", decision_id=record["decision_id"],
            method="certified_copy", note="Compared with the certified copy",
        )


async def test_a_stay_withholds_reliance_and_lifting_it_restores_it():
    svc = DecisionDocumentService(_db())
    award = await _verified(svc)
    order = await _verified(
        svc, document_id="doc-order", kind="court_order", issuing_authority="High Court",
        case_reference="OMP 44/2026", decision_date="2026-12-10",
    )
    stayed = await svc.record_subsequent(
        ADMIN_1, org_id="org-A", project_id="proj-A", decision_id=award["decision_id"],
        by_decision_id=order["decision_id"], effect="stayed", note="Operation stayed, paragraph 12 of the order",
    )
    assert stayed["legal_status"] == "stayed"
    assert stayed["reliance_eligible"] is False
    lifted = await svc.record_subsequent(
        ADMIN_1, org_id="org-A", project_id="proj-A", decision_id=award["decision_id"],
        by_decision_id=order["decision_id"], effect="stay_lifted", note="Stay vacated, paragraph 3 of the order",
    )
    assert lifted["legal_status"] == "in_force"
    assert lifted["reliance_eligible"] is True
    assert [item["effect"] for item in lifted["subsequent"]] == ["stayed", "stay_lifted"]


async def test_an_unverified_or_earlier_decision_cannot_affect_another():
    svc = DecisionDocumentService(_db())
    award = await _verified(svc)
    order = await svc.classify(
        ADMIN_1, **_award(document_id="doc-order", kind="court_order", issuing_authority="High Court",
                          case_reference="OMP 44/2026", decision_date="2026-12-10")
    )
    with pytest.raises(DecisionConflict):
        await svc.record_subsequent(
            ADMIN_1, org_id="org-A", project_id="proj-A", decision_id=award["decision_id"],
            by_decision_id=order["decision_id"], effect="set_aside", note="Award set aside, paragraph 40",
        )
    assert svc.db[module.DECISIONS].rows[0]["legal_status"] == "in_force"


async def test_withdrawal_keeps_the_record_and_history_and_frees_the_document():
    svc = DecisionDocumentService(_db())
    award = await _verified(svc)
    withdrawn = await svc.withdraw(
        ADMIN_1, org_id="org-A", project_id="proj-A", decision_id=award["decision_id"],
        reason="Classified in error: this is a draft award",
    )
    assert withdrawn["status"] == "withdrawn"
    assert withdrawn["reliance_eligible"] is False
    full = await svc.get(ADMIN_1, org_id="org-A", project_id="proj-A", decision_id=award["decision_id"])
    assert [item["action"] for item in full["history"]] == ["classified", "source_verified", "withdrawn"]
    assert await svc.list(ADMIN_1, org_id="org-A", project_id="proj-A") == []
    again = await svc.classify(ADMIN_1, **_award())
    assert again["decision_id"] != award["decision_id"]
    assert len(svc.db[module.DECISIONS].rows) == 2


async def test_no_step_marks_any_assertion_or_writes_outside_its_own_collections():
    svc = DecisionDocumentService(_db())
    await _verified(svc)
    assert set(svc.db.keys()) <= {"documents", module.DECISIONS, module.HISTORY, "organization_memberships"}


def test_the_routes_are_mounted_and_the_real_factory_builds_the_service():
    import asyncio

    from rbac_backend.routers import decision_documents as router_module
    from rbac_backend.tests.test_route_inventory import _api_routes

    paths = {(tuple(sorted(route.methods)), route.path) for route in _api_routes()}
    for method, path in [
        ("GET", "/api/decision-documents"),
        ("POST", "/api/decision-documents"),
        ("GET", "/api/decision-documents/{decision_id}"),
        ("POST", "/api/decision-documents/{decision_id}/verify-source"),
        ("POST", "/api/decision-documents/{decision_id}/withdraw"),
        ("POST", "/api/decision-documents/{decision_id}/subsequent"),
    ]:
        assert ((method,), path) in paths, (method, path)
    # The factory itself, not an override: a broken import here would pass
    # every test that replaces it.
    service = asyncio.run(router_module.get_decision_document_service(db=_db()))
    assert isinstance(service, DecisionDocumentService)
    assert service.policy_service is not None


def test_each_refusal_keeps_its_own_status():
    from rbac_backend.routers.decision_documents import _http_error

    assert _http_error(DecisionNotFound("x")).status_code == 404
    assert _http_error(DecisionForbidden("x")).status_code == 403
    assert _http_error(DecisionConflict("x")).status_code == 409
    assert _http_error(DecisionError("x")).status_code == 422

"""Key Date / Milestone Tracker: calculation, current-date, EOT + immutable
extension history, achievement, status, dashboard, and tenant scope."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from rbac_backend.models.key_date import (
    AchievementRecord,
    EOTApplicationCreate,
    EOTReview,
    KeyDateMilestoneCreate,
)
from rbac_backend.core.tenant_context import ActiveScope
from rbac_backend.routers.key_dates import create_milestone
from rbac_backend.services.key_date_service import (
    KeyDateError,
    KeyDateService,
    build_dashboard,
    calculate_key_date,
    compute_achievement,
    current_key_date,
    derive_status,
)
from rbac_backend.services.policy_service import PolicyService
from rbac_backend.services.scope_service import ScopeService


NOW = datetime(2026, 1, 1)
START = datetime(2026, 1, 5)


# --- pure functions -------------------------------------------------------


def test_calculate_key_date_from_week():
    # Default basis matches the contract sheets: Contractual Date = LOA + weeks*7.
    assert calculate_key_date(START, 1) == START + timedelta(days=7)
    assert calculate_key_date(START, 4) == START + timedelta(days=28)
    # FIDIC-style fallback basis: (week - 1) * 7.
    assert calculate_key_date(START, 1, "loa_plus_weeks_minus_1") == START
    assert calculate_key_date(START, 5, "loa_plus_weeks_minus_1") == START + timedelta(days=28)


def test_current_key_date_prefers_approved_revision():
    base = {"original_planned_key_date": START}
    assert current_key_date(base) == START
    revised = {"original_planned_key_date": START, "current_approved_key_date": START + timedelta(days=14)}
    assert current_key_date(revised) == START + timedelta(days=14)


def test_compute_achievement_late_early_ontime():
    cur = datetime(2026, 3, 1)
    assert compute_achievement(datetime(2026, 3, 6), cur) == (False, 5, 0)   # late
    assert compute_achievement(datetime(2026, 2, 24), cur) == (False, 0, 5)  # early
    assert compute_achievement(cur, cur) == (True, 0, 0)                     # on time


def test_derive_status_cases():
    def m(days, **extra):
        return {"current_approved_key_date": NOW + timedelta(days=days), **extra}
    assert derive_status(m(-2), NOW) == "overdue"
    assert derive_status(m(0), NOW) == "due_today"
    assert derive_status(m(5), NOW) == "due_soon"
    assert derive_status(m(20), NOW) == "upcoming"
    assert derive_status(m(60), NOW) == "not_started"
    assert derive_status(m(60, eot_status="submitted"), NOW) == "eot_submitted"
    assert derive_status({"actual_achievement_date": NOW}, NOW) == "achieved"


def test_build_dashboard_counts():
    ms = [
        {"current_approved_key_date": NOW + timedelta(days=-1)},  # overdue
        {"current_approved_key_date": NOW + timedelta(days=8)},   # due_30/15/10
        {"current_approved_key_date": NOW + timedelta(days=40), "eot_status": "submitted"},
        {"actual_achievement_date": NOW, "delay_days": 3},        # achieved late
        {"actual_achievement_date": NOW, "early_completion_days": 2},  # achieved early
    ]
    d = build_dashboard(ms, NOW)
    assert d["total"] == 5
    assert d["overdue"] == 1
    assert d["due_10"] == 1 and d["due_15"] == 1 and d["due_30"] == 1
    assert d["eot_submitted"] == 1
    assert d["achieved"] == 2 and d["achieved_late"] == 1 and d["achieved_early"] == 1


# --- fakes ----------------------------------------------------------------


class _Cursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def sort(self, *_a, **_k):
        return self

    def skip(self, n):
        self._docs = self._docs[n:]
        return self

    def limit(self, n):
        self._docs = self._docs[:n]
        return self

    def __aiter__(self):
        self._it = iter(self._docs)
        return self

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration


class _Coll:
    def __init__(self, seed=None):
        self.docs = {d["_id"]: dict(d) for d in (seed or [])}

    async def insert_one(self, doc):
        self.docs[doc["_id"]] = dict(doc)
        return SimpleNamespace(inserted_id=doc["_id"])

    async def find_one(self, query):
        if "_id" in query and not isinstance(query["_id"], dict):
            d = self.docs.get(query["_id"])
            return dict(d) if d else None
        for d in self.docs.values():
            if all(d.get(k) == v for k, v in query.items() if not isinstance(v, dict)):
                return dict(d)
        return None

    async def find_one_and_update(self, query, update, return_document=True):
        d = self.docs.get(query.get("_id"))
        if not d:
            return None
        d.update(update.get("$set", {}))
        return dict(d)

    async def update_one(self, query, update, upsert=False, **_kwargs):
        d = self.docs.get(query.get("_id"))
        inserted = False
        if not d and upsert:
            d = {"_id": query.get("_id"), **update.get("$setOnInsert", {})}
            self.docs[d["_id"]] = d
            inserted = True
        if d:
            d.update(update.get("$set", {}))
            for field in update.get("$unset", {}):
                d.pop(field, None)
            for field, amount in update.get("$inc", {}).items():
                d[field] = int(d.get(field) or 0) + int(amount)
        return SimpleNamespace(
            matched_count=0 if inserted else (1 if d else 0),
            modified_count=1 if d else 0,
            upserted_id=d.get("_id") if inserted else None,
        )

    async def replace_one(self, query, doc, upsert=False):
        self.docs[query.get("_id")] = dict(doc)
        return SimpleNamespace(modified_count=1)

    async def delete_one(self, query):
        existed = query.get("_id") in self.docs
        self.docs.pop(query.get("_id"), None)
        return SimpleNamespace(deleted_count=1 if existed else 0)

    def find(self, query):
        def match(d):
            for k, v in query.items():
                if isinstance(v, dict):
                    if "$in" in v and d.get(k) not in v["$in"]:
                        return False
                elif d.get(k) != v:
                    return False
            return True
        return _Cursor([d for d in self.docs.values() if match(d)])


class _DB:
    def __init__(self):
        self.key_date_milestones = _Coll()
        self.key_date_eot_applications = _Coll()
        self.key_date_extension_history = _Coll()
        self.key_date_achievements = _Coll()
        self.key_date_notifications = _Coll()
        self.projects = _Coll()
        self.contract_master = _Coll()


def _user(org="org-A"):
    return SimpleNamespace(
        id="u1", roles=["orgadmin"], organization_id=org, organizations=[org],
        projects=["proj-A"], account_type="client_user",
    )


# --- service: create + EOT + history + achievement ------------------------


@pytest.mark.asyncio
async def test_create_milestone_calculates_dates():
    svc = KeyDateService(_DB())
    payload = KeyDateMilestoneCreate(
        title="Foundation complete", project_id="proj-A", contractual_week_number=5,
        project_start_date=START,
    )
    m = await svc.create_milestone(payload, _user())
    # Default basis: week 5 → LOA + 35 days.
    assert m["calculated_key_date"] == START + timedelta(days=35)
    assert m["original_planned_key_date"] == START + timedelta(days=35)
    assert m["current_approved_key_date"] == m["original_planned_key_date"]


@pytest.mark.asyncio
async def test_create_milestone_uses_contract_master_loa_and_basis():
    db = _DB()
    # Contract Master supplies the LOA (contract_start_date) and a non-default basis.
    await db.contract_master.insert_one({
        "_id": "cm1", "project_id": "proj-A", "contract_id": "primary",
        "organization_id": "org-A", "contract_start_date": START,
        "week_basis": "loa_plus_weeks_minus_1",
    })
    svc = KeyDateService(db)
    # No project_start_date override → start + basis come from the Contract Master.
    m = await svc.create_milestone(
        KeyDateMilestoneCreate(title="M", project_id="proj-A", contractual_week_number=5),
        _user(),
    )
    # (week-1)*7 = 28 days under the FIDIC-style basis.
    assert m["calculated_key_date"] == START + timedelta(days=28)


@pytest.mark.asyncio
async def test_recalculate_project_refreshes_baseline_but_not_revised():
    db = _DB()
    svc = KeyDateService(db)
    # Two milestones created under the default basis (week*7).
    a = await svc.create_milestone(
        KeyDateMilestoneCreate(title="A", project_id="proj-A", contractual_week_number=4, project_start_date=START),
        _user(),
    )
    b = await svc.create_milestone(
        KeyDateMilestoneCreate(title="B", project_id="proj-A", contractual_week_number=4, project_start_date=START),
        _user(),
    )
    # Approve an EOT on B so it carries a revision in force.
    eot = await svc.submit_eot(
        b, EOTApplicationCreate(requested_extension_days=14, eot_letter_reference="EOT/1",
                                requested_revised_key_date=START + timedelta(days=60), submit=True),
        _user(),
    )
    fresh_b = await svc.get(b["_id"])
    await svc.review_eot(
        fresh_b, eot,
        EOTReview(decision="approved", approved_extension_days=14,
                  approved_revised_key_date=START + timedelta(days=60), approval_letter_reference="APP/1"),
        _user(),
    )
    # Recalculate the project under the FIDIC-style basis via the Contract Master.
    await db.contract_master.insert_one({
        "_id": "cm1", "project_id": "proj-A", "contract_id": "primary",
        "organization_id": "org-A", "contract_start_date": START,
        "week_basis": "loa_plus_weeks_minus_1",
    })
    result = await svc.recalculate_project({}, "proj-A", _user())
    assert result["updated"] == 2 and result["week_basis"] == "loa_plus_weeks_minus_1"
    after_a = await svc.get(a["_id"])
    after_b = await svc.get(b["_id"])
    # A (no revision): baseline re-derived to (4-1)*7 = 21 days.
    assert after_a["original_planned_key_date"] == START + timedelta(days=21)
    assert after_a["current_approved_key_date"] == START + timedelta(days=21)
    # B (approved revision): in-force revised date untouched; only calc refreshed.
    assert after_b["current_approved_key_date"] == START + timedelta(days=60)
    assert after_b["calculated_key_date"] == START + timedelta(days=21)


@pytest.mark.asyncio
async def test_submit_eot_requires_letter_reference():
    db = _DB()
    svc = KeyDateService(db)
    m = await svc.create_milestone(
        KeyDateMilestoneCreate(title="M", project_id="proj-A", contractual_week_number=2, project_start_date=START),
        _user(),
    )
    with pytest.raises(KeyDateError):
        await svc.submit_eot(m, EOTApplicationCreate(requested_extension_days=14, submit=True), _user())
    # draft is allowed without a letter ref
    draft = await svc.submit_eot(m, EOTApplicationCreate(requested_extension_days=14, submit=False), _user())
    assert draft["status"] == "draft"


@pytest.mark.asyncio
async def test_eot_approval_extends_and_preserves_original():
    db = _DB()
    svc = KeyDateService(db)
    m = await svc.create_milestone(
        KeyDateMilestoneCreate(title="M", project_id="proj-A", contractual_week_number=1, project_start_date=START),
        _user(),
    )
    original = m["original_planned_key_date"]
    eot = await svc.submit_eot(
        m, EOTApplicationCreate(requested_extension_days=14, eot_letter_reference="EOT/001",
                                requested_revised_key_date=START + timedelta(days=14), submit=True),
        _user(),
    )
    # approval requires the approval letter ref + revised date
    with pytest.raises(KeyDateError):
        await svc.review_eot(m, eot, EOTReview(decision="approved", approved_revised_key_date=START + timedelta(days=14)), _user())

    fresh = await svc.get(m["_id"])
    await svc.review_eot(
        fresh, eot,
        EOTReview(decision="approved", approved_extension_days=14,
                  approved_revised_key_date=START + timedelta(days=14),
                  approval_letter_reference="APP/001"),
        _user(),
    )
    after = await svc.get(m["_id"])
    assert after["current_approved_key_date"] == START + timedelta(days=14)
    assert after["original_planned_key_date"] == original  # never overwritten
    assert after["eot_status"] == "approved"
    history = await svc.list_extension_history(m["_id"])
    assert len(history) == 1 and history[0]["revision_number"] == 1
    assert history[0]["original_key_date"] == original
    assert history[0]["approved_revised_key_date"] == START + timedelta(days=14)
    # CM-4b: the milestone response carries one revision per approved EOT (a column).
    assert len(after["revisions"]) == 1
    assert after["revisions"][0]["revision_number"] == 1
    assert after["revisions"][0]["approved_revised_key_date"] == START + timedelta(days=14)
    assert after["revisions"][0]["approval_letter_reference"] == "APP/001"


@pytest.mark.asyncio
async def test_milestone_revisions_one_column_per_approved_eot():
    db = _DB()
    svc = KeyDateService(db)
    m = await svc.create_milestone(
        KeyDateMilestoneCreate(title="M", project_id="proj-A", contractual_week_number=1, project_start_date=START),
        _user(),
    )
    # Two successive approved EOTs → two revision columns; one rejected EOT is excluded.
    for n, days, ref in ((1, 14, "EOT/1"), (2, 30, "EOT/2")):
        eot = await svc.submit_eot(
            m, EOTApplicationCreate(requested_extension_days=days, eot_letter_reference=ref,
                                    requested_revised_key_date=START + timedelta(days=days), submit=True),
            _user(),
        )
        fresh = await svc.get(m["_id"])
        await svc.review_eot(
            fresh, eot,
            EOTReview(decision="approved", approved_extension_days=days,
                      approved_revised_key_date=START + timedelta(days=days),
                      approval_letter_reference=f"APP/{n}"),
            _user(),
        )
    rej = await svc.submit_eot(m, EOTApplicationCreate(requested_extension_days=5, eot_letter_reference="EOT/3", submit=True), _user())
    fresh = await svc.get(m["_id"])
    await svc.review_eot(fresh, rej, EOTReview(decision="rejected"), _user())

    after = await svc.get(m["_id"])
    revs = after["revisions"]
    assert [r["revision_number"] for r in revs] == [1, 2]  # only approved, ordered
    assert revs[0]["approved_revised_key_date"] == START + timedelta(days=14)
    assert revs[1]["approved_revised_key_date"] == START + timedelta(days=30)
    # The list endpoint attaches revisions too (batched).
    listed = await svc.list({}, project_id="proj-A")
    assert any(len(x["revisions"]) == 2 for x in listed)


@pytest.mark.asyncio
async def test_eot_rejection_records_history_without_changing_date():
    db = _DB()
    svc = KeyDateService(db)
    m = await svc.create_milestone(
        KeyDateMilestoneCreate(title="M", project_id="proj-A", contractual_week_number=1, project_start_date=START),
        _user(),
    )
    eot = await svc.submit_eot(m, EOTApplicationCreate(requested_extension_days=7, eot_letter_reference="EOT/2", submit=True), _user())
    fresh = await svc.get(m["_id"])
    await svc.review_eot(fresh, eot, EOTReview(decision="rejected", approval_remarks="not justified"), _user())
    after = await svc.get(m["_id"])
    assert after["current_approved_key_date"] == after["original_planned_key_date"]
    assert after["eot_status"] == "extension_rejected" or after["eot_status"] == "rejected"
    history = await svc.list_extension_history(m["_id"])
    assert len(history) == 1 and history[0]["status"] == "rejected"


@pytest.mark.asyncio
async def test_record_achievement_delay_and_client_notice_rule():
    db = _DB()
    svc = KeyDateService(db)
    m = await svc.create_milestone(
        KeyDateMilestoneCreate(title="M", project_id="proj-A", contractual_week_number=1, project_start_date=START),
        _user(),
    )
    # week 1 → current key date = LOA + 7 days; achieving on LOA + 10 is a 3-day delay.
    # client notification required but no ref → rejected
    with pytest.raises(KeyDateError):
        await svc.record_achievement(m, AchievementRecord(actual_achievement_date=START + timedelta(days=10), client_notification_required=True), _user())
    updated = await svc.record_achievement(m, AchievementRecord(actual_achievement_date=START + timedelta(days=10)), _user())
    assert updated["delay_days"] == 3 and updated["early_completion_days"] == 0
    assert updated["status"] == "achieved"


# --- router scope ---------------------------------------------------------


class _Allow:
    async def user_has_permission(self, *_a, **_k):
        return True


class _EntAllow:
    async def check_permission_entitlement(self, **_k):
        return True, "ok"


class _ScopeCursor:
    async def to_list(self, length=None):
        return []


class _ScopeColl:
    def find(self, *_a, **_k):
        return _ScopeCursor()


class _ScopeProjects:
    """Minimal projects collection so tenant-isolation checks resolve.

    ScopeService.project_belongs_to_organization fails closed when the
    projects collection is absent, which otherwise masks the control under
    test with an unrelated 403 scope_denied.
    """

    _DOCS = {"proj-A": "org-A", "proj-B": "org-B"}

    async def find_one(self, query):
        raw = (query or {}).get("_id")
        candidates = raw.get("$in", []) if isinstance(raw, dict) else [raw]
        for candidate in candidates:
            org = self._DOCS.get(str(candidate))
            if org:
                return {"_id": str(candidate), "organization_id": org}
        return None


class _ScopeDB:
    organization_memberships = _ScopeColl()
    project_memberships = _ScopeColl()
    projects = _ScopeProjects()


class _Audit:
    async def emit(self, **_k):
        return None


def _policy():
    return PolicyService(
        permission_service=_Allow(), scope_service=ScopeService(db=_ScopeDB()),
        entitlement_service=_EntAllow(), audit_service=_Audit(),
    )


@pytest.mark.asyncio
async def test_create_milestone_denies_cross_tenant():
    payload = KeyDateMilestoneCreate(
        title="X", project_id="proj-B", organization_id="org-B",
        contractual_week_number=1, project_start_date=START,
    )
    # The selection agrees with the body, so the tenant gate is what refuses
    # (the selection boundary itself: test_cl4a_bg_key_dates_scope.py).
    db = _DB()
    user = _user(org="org-A")
    with pytest.raises(HTTPException) as exc:
        await create_milestone(
            payload, db=db, current_user=user, policy=_policy(),
            selection=ActiveScope(db, user, "org-B", "proj-B"),
        )
    assert exc.value.status_code == 403


# --- notifications + export (KDT-3) ---------------------------------------


def _km(days, **extra):
    """A milestone whose key date in force is ``days`` from NOW (negative: past)."""
    return {"current_approved_key_date": NOW + timedelta(days=days), **extra}


def test_reminder_schedule_fires_only_on_the_seven_days():
    from rbac_backend.services.key_date_service import due_notification_types

    expected = {
        60: "T-60", 30: "T-30", 15: "T-15", 0: "T-0",
        -15: "T+15", -30: "T+30", -60: "T+60",
    }
    for days in range(-400, 400):
        want = [expected[days]] if days in expected else []
        assert due_notification_types(_km(days), NOW) == want, days


def test_no_reminder_once_achieved():
    from rbac_backend.services.key_date_service import due_notification_types

    for days in (60, 30, 15, 0, -15, -30, -60):
        assert due_notification_types(_km(days, actual_achievement_date=NOW), NOW) == []


@pytest.mark.parametrize("eot_status", ["submitted", "under_review"])
def test_eot_check_is_silent_when_an_eot_is_pending(eot_status):
    from rbac_backend.services.key_date_service import due_notification_types

    assert due_notification_types(_km(-60, eot_status=eot_status), NOW) == []
    # The earlier follow-ups do not depend on the EOT.
    assert due_notification_types(_km(-30, eot_status=eot_status), NOW) == ["T+30"]


@pytest.mark.parametrize("eot_status", [None, "draft", "rejected", "withdrawn", "approved"])
def test_eot_check_reminds_when_no_eot_is_pending(eot_status):
    # "approved" is an earlier extension, already inside the date in force.
    from rbac_backend.services.key_date_service import due_notification_types

    assert due_notification_types(_km(-60, eot_status=eot_status), NOW) == ["T+60"]


class _Notif:
    def __init__(self):
        self.sent = []

    async def emit(self, event_type, rid, rtype, **kw):
        self.sent.append({"type": getattr(event_type, "value", event_type), "id": rid, **kw})


def _scan_db(days, **extra):
    db = _DB()
    db.key_date_milestones.docs["m1"] = {
        "_id": "m1", "title": "Foundation", "organization_id": "org-A", "project_id": "proj-A",
        "responsible_party_id": "u9", "current_approved_key_date": NOW + timedelta(days=days),
        "actual_achievement_date": None, **extra,
    }
    return db


@pytest.mark.asyncio
async def test_scan_emits_and_dedupes():
    from rbac_backend.services.key_date_service import scan_key_date_notifications

    db = _scan_db(15)
    notif = _Notif()
    first = await scan_key_date_notifications(db, notif, now=NOW)
    assert first["emitted"] == 1 and len(notif.sent) == 1
    assert notif.sent[0]["type"] == "keydate_due"
    assert notif.sent[0]["dedupe_key"] == "keydate:m1:T-15:2026-01-16"
    second = await scan_key_date_notifications(db, notif, now=NOW)
    assert second["emitted"] == 0 and len(notif.sent) == 1


@pytest.mark.asyncio
async def test_scan_sends_each_stage_once_and_nothing_after_the_last():
    """Walk one key date from 70 days before to 200 days after, two scans a day."""
    from rbac_backend.services.key_date_service import scan_key_date_notifications

    db = _scan_db(0)
    key_date = NOW
    notif = _Notif()
    for offset in range(-70, 201):
        day = key_date + timedelta(days=offset)
        await scan_key_date_notifications(db, notif, now=day)
        await scan_key_date_notifications(db, notif, now=day + timedelta(hours=6))
    tags = [row["dedupe_key"].split(":")[2] for row in notif.sent]
    assert tags == ["T-60", "T-30", "T-15", "T-0", "T+15", "T+30", "T+60"]
    assert [row["type"] for row in notif.sent] == ["keydate_due"] * 4 + ["keydate_overdue"] * 3


@pytest.mark.asyncio
async def test_thirty_days_after_asks_for_an_eot_and_sixty_is_final():
    from rbac_backend.services.key_date_service import scan_key_date_notifications

    notif = _Notif()
    await scan_key_date_notifications(_scan_db(-15), notif, now=NOW)
    await scan_key_date_notifications(_scan_db(-30), notif, now=NOW)
    await scan_key_date_notifications(_scan_db(-60), notif, now=NOW)
    fifteen, thirty, sixty = (row["data"]["message"] for row in notif.sent)
    assert "Extension of Time" not in fifteen
    assert "Extension of Time (EOT)" in thirty and "initiate" in thirty and "confirm" in thirty
    assert "no Extension of Time (EOT)" in sixty and "final reminder" in sixty


@pytest.mark.asyncio
async def test_eot_check_sends_nothing_when_an_eot_is_pending():
    from rbac_backend.services.key_date_service import scan_key_date_notifications

    db = _scan_db(-60, eot_status="submitted")
    notif = _Notif()
    result = await scan_key_date_notifications(db, notif, now=NOW)
    assert result["emitted"] == 0 and notif.sent == []


@pytest.mark.asyncio
async def test_eot_check_counts_a_pending_project_level_submission():
    from rbac_backend.services.key_date_service import scan_key_date_notifications

    db = _scan_db(-60)
    db.key_date_eot_submission_items = _Coll([
        {"_id": "i1", "key_date_id": "m1", "eot_submission_id": "s1"},
    ])
    db.key_date_eot_submissions = _Coll([
        {"_id": "s1", "status": "submitted", "revision_number": 1},
    ])
    db.key_date_eot_determinations = _Coll()
    notif = _Notif()
    result = await scan_key_date_notifications(db, notif, now=NOW)
    assert result["emitted"] == 0 and notif.sent == []
    # Recorded, so a withdrawal later the same day cannot trigger a late send.
    log = db.key_date_notifications.docs["keydate:m1:T+60:2025-11-02"]
    assert log["delivery_status"] == "not_required_eot_pending"

    db.key_date_eot_submissions.docs["s1"]["status"] = "withdrawn"
    again = await scan_key_date_notifications(db, notif, now=NOW)
    assert again["emitted"] == 0 and notif.sent == []


@pytest.mark.asyncio
async def test_a_revised_key_date_starts_a_new_cycle():
    from rbac_backend.services.key_date_service import scan_key_date_notifications

    db = _scan_db(-60)
    notif = _Notif()
    await scan_key_date_notifications(db, notif, now=NOW)
    assert [row["dedupe_key"] for row in notif.sent] == ["keydate:m1:T+60:2025-11-02"]
    # An EOT is granted: the date in force moves to 30 days from now.
    db.key_date_milestones.docs["m1"]["current_approved_key_date"] = NOW + timedelta(days=30)
    await scan_key_date_notifications(db, notif, now=NOW)
    assert notif.sent[-1]["dedupe_key"] == "keydate:m1:T-30:2026-01-31"


def test_reminder_still_warranted():
    from rbac_backend.services.key_date_service import reminder_still_warranted

    m = _km(-30)
    assert reminder_still_warranted(m, "T+30", "2025-12-02")
    assert not reminder_still_warranted(m, "T+30", "2025-12-25")  # date moved
    assert not reminder_still_warranted({**m, "actual_achievement_date": NOW}, "T+30", "2025-12-02")
    assert not reminder_still_warranted(m, "overdue", "2025-12-02")  # retired tag
    late = _km(-60)
    assert reminder_still_warranted(late, "T+60", "2025-11-02")
    assert not reminder_still_warranted({**late, "eot_status": "submitted"}, "T+60", "2025-11-02")


def test_register_export_renders_dates_day_first():
    from rbac_backend.services.key_date_export import milestones_to_csv

    rows = [{
        "milestone_ref": "MS-1", "title": "Foundation", "status": "overdue",
        "original_planned_key_date": datetime(2026, 1, 1),
        "current_approved_key_date": datetime(2026, 4, 15),
    }]
    csv_text = milestones_to_csv(rows)
    assert "01-01-2026" in csv_text
    assert "15-04-2026" in csv_text
    assert "2026-01-01" not in csv_text


def test_key_date_csv_preview_renders_dates_day_first():
    from rbac_backend.services.register_csv_import import _key_date_preview_dates

    assert _key_date_preview_dates(datetime(2026, 4, 15)) == "15-04-2026"
    assert _key_date_preview_dates(None) is None


def test_csv_export_has_header_and_rows():
    from rbac_backend.services.key_date_export import milestones_to_csv

    rows = [{"milestone_ref": "MS-1", "title": "Foundation", "status": "overdue", "days_remaining": -3}]
    csv_text = milestones_to_csv(rows)
    lines = csv_text.strip().splitlines()
    assert lines[0].startswith("Ref,Title,Week")
    assert "MS-1" in lines[1] and "Foundation" in lines[1] and "overdue" in lines[1]

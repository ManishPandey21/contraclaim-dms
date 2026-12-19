"""One-user legacy role remediation: dry run, no escalation, receipt, rollback."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "remediate_role_reference.py"
spec = importlib.util.spec_from_file_location("remediate_role_reference", SCRIPT)
rr = importlib.util.module_from_spec(spec)
assert spec.loader is not None
sys.modules[spec.name] = rr
spec.loader.exec_module(rr)

ORGADMIN = ["users:read", "users:create", "dms.document.view", "dms.admin"]
ORGUSER = ["dms.document.view"]


def _matches(doc: Dict[str, Any], query: Dict[str, Any]) -> bool:
    for key, want in query.items():
        if key == "$or":
            if not any(_matches(doc, part) for part in want):
                return False
            continue
        have = doc.get(key)
        if isinstance(want, dict) and "$in" in want:
            if have not in want["$in"]:
                return False
        elif isinstance(have, list) and not isinstance(want, list):
            if want not in have:
                return False
        elif have != want:
            return False
    return True


class _Col:
    def __init__(self) -> None:
        self.docs: List[Dict[str, Any]] = []

    def find(self, query=None, projection=None):
        return [dict(d) for d in self.docs if _matches(d, query or {})]

    def find_one(self, query):
        found = self.find(query)
        return found[0] if found else None

    def insert_one(self, doc):
        self.docs.append(dict(doc))

    def update_one(self, query, update):
        for doc in self.docs:
            if _matches(doc, query):
                doc.update(update.get("$set", {}))
                return SimpleNamespace(modified_count=1)
        return SimpleNamespace(modified_count=0)


class _DB:
    def __init__(self) -> None:
        self._cols: Dict[str, _Col] = {}

    def __getitem__(self, name):
        return self._cols.setdefault(name, _Col())

    __getattr__ = __getitem__


@pytest.fixture()
def db():
    d = _DB()
    d.roles.docs.extend([
        {"_id": "orgadmin", "name": "Org Admin", "is_active": True, "is_system": False, "permissions": ORGADMIN},
        {"_id": "orguser", "name": "Org User", "is_active": True, "is_system": False, "permissions": ORGUSER},
        {"_id": "superadmin", "name": "Super Admin", "is_active": True, "is_system": True, "permissions": ["*"]},
        {"_id": "billing_admin", "name": "Billing", "is_active": True, "permissions": ["billing.plan.manage"]},
        {"_id": "retired", "name": "Retired", "is_active": False, "permissions": []},
    ])
    d.users.docs.extend([
        {"_id": "u-legacy", "roles": ["organization-admin"]},
        {"_id": "u-other", "roles": ["orguser"]},
    ])
    return d


HASH = rr.user_hash("u-legacy")


def test_the_legacy_reference_already_grants_the_orgadmin_permissions(db) -> None:
    assert rr.effective_permissions(db, ["organization-admin"]) == set(ORGADMIN)


def test_dry_run_to_the_same_privilege_shows_no_permission_change_and_writes_nothing(db) -> None:
    change = rr.plan(db, legacy="organization-admin", target="orgadmin", hashed_user=HASH)
    assert change["before"] == ["organization-admin"] and change["after"] == ["orgadmin"]
    assert change["permissions_added"] == [] and change["permissions_removed"] == []
    assert db.users.find_one({"_id": "u-legacy"})["roles"] == ["organization-admin"]
    assert "user_id" not in rr._printable(change)


def test_a_lesser_target_lists_exactly_what_is_removed(db) -> None:
    change = rr.plan(db, legacy="organization-admin", target="orguser", hashed_user=HASH)
    assert change["permissions_removed"] == sorted(set(ORGADMIN) - set(ORGUSER))


@pytest.mark.parametrize(
    "target,reason",
    [("superadmin", "system role"), ("billing_admin", "does not hold now"), ("retired", "inactive"),
     ("nonexistent", "does not exist")],
)
def test_escalation_system_roles_and_bad_targets_are_refused(db, target, reason) -> None:
    with pytest.raises(rr.Refused, match=reason):
        rr.plan(db, legacy="organization-admin", target=target, hashed_user=HASH)


def test_the_user_must_match_exactly_once(db) -> None:
    with pytest.raises(rr.Refused, match="exactly one"):
        rr.plan(db, legacy="organization-admin", target="orgadmin", hashed_user="0000000000")


def test_apply_writes_a_receipt_and_audit_and_rollback_restores(db) -> None:
    change = rr.plan(db, legacy="organization-admin", target="orgadmin", hashed_user=HASH)
    receipt = rr.apply(db, change, legacy="organization-admin", target="orgadmin")
    assert db.users.find_one({"_id": "u-legacy"})["roles"] == ["orgadmin"]
    assert db[rr.RECEIPTS].find_one({"_id": receipt})["before"] == ["organization-admin"]
    assert db.audit_events.find_one({"_id": f"audit-{receipt}"})["event_type"] == "role_reference_remediated"
    rr.rollback(db, receipt)
    assert db.users.find_one({"_id": "u-legacy"})["roles"] == ["organization-admin"]
    assert db[rr.RECEIPTS].find_one({"_id": receipt})["status"] == "rolled_back"
    with pytest.raises(rr.Refused):
        rr.rollback(db, receipt)  # a receipt is rolled back once


def test_apply_refuses_when_roles_changed_after_the_dry_run(db) -> None:
    change = rr.plan(db, legacy="organization-admin", target="orgadmin", hashed_user=HASH)
    db.users.update_one({"_id": "u-legacy"}, {"$set": {"roles": ["organization-admin", "orguser"]}})
    with pytest.raises(rr.Refused, match="changed since the dry run"):
        rr.apply(db, change, legacy="organization-admin", target="orgadmin")
    assert db[rr.RECEIPTS].docs == []

#!/usr/bin/env python3
"""Rewrite one user's legacy role reference to an owner-approved canonical role.

A stored role string such as ``organization-admin`` has no role document; it
reaches authority only through module-local alias tables, which disagree (one
of the four resolves nothing). This script replaces that one reference on one
user, with a dry run first, a receipt for rollback, and an audit event.

It refuses, whatever the arguments:

* a target that is a system role (Super Admin, Super User), missing or inactive;
* a target that grants any permission the user does not already hold through the
  legacy reference: remediation must never escalate (owner rule, 2026-11-29);
* more or fewer than exactly one matching user;
* applying when the stored roles changed since the dry run (optimistic match).

The user is named by the first 10 hex characters of sha256(user id), which the
read-only audit prints, so no user id or email appears on the command line or in
the output.

Dry run (default), inside the backend container, fed on stdin:

    docker compose ... exec -T backend python - --legacy organization-admin \\
        --target orgadmin --user-hash 41f0e4ba6e < scripts/remediate_role_reference.py

Add ``--apply`` to write; ``--rollback <receipt id>`` restores the stored roles
from a receipt if they still equal what the remediation wrote.

Exit codes: 0 done or dry run passed, 1 refused, 2 could not evaluate.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Set

sys.dont_write_bytecode = True

EXIT_OK, EXIT_REFUSED, EXIT_UNEVALUATED = 0, 1, 2
RECEIPTS = "role_remediation_receipts"


class Refused(Exception):
    pass


def user_hash(user_id: Any) -> str:
    return hashlib.sha256(str(user_id).encode()).hexdigest()[:10]


def _role_documents(db: Any, references: Sequence[str]) -> List[Dict[str, Any]]:
    from rbac_backend.core.role_reference import normalize_role_key

    keys = {str(r) for r in references} | {normalize_role_key(r) for r in references}
    return list(db.roles.find({"$or": [{"_id": {"$in": sorted(keys)}}, {"name": {"$in": sorted(keys)}}]}))


def effective_permissions(db: Any, references: Sequence[str]) -> Set[str]:
    """Permissions the stored references grant today, as authorization resolves them."""
    from rbac_backend.core.role_reference import resolve_role_reference

    documents = _role_documents(db, references)
    granted: Set[str] = set()
    for reference in references:
        resolution = resolve_role_reference(reference, documents)
        if resolution.grants_document and resolution.document:
            granted.update(str(p) for p in resolution.document.get("permissions") or [])
    return granted


def plan(db: Any, *, legacy: str, target: str, hashed_user: str) -> Dict[str, Any]:
    from rbac_backend.core.role_reference import SYSTEM_ROLE_KEYS, normalize_role_key, role_is_active

    matches = [u for u in db.users.find({"roles": legacy}, {"roles": 1}) if user_hash(u["_id"]) == hashed_user]
    if len(matches) != 1:
        raise Refused(f"expected exactly one user holding {legacy!r} with that hash, found {len(matches)}")
    user = matches[0]
    target_doc = db.roles.find_one({"_id": target})
    if target_doc is None or not role_is_active(target_doc):
        raise Refused(f"target role {target!r} does not exist or is inactive")
    if normalize_role_key(target) in SYSTEM_ROLE_KEYS:
        raise Refused("a system role can never be a remediation target")
    before = [str(r) for r in user.get("roles") or []]
    after: List[str] = []
    for role in before:
        replacement = target if role == legacy else role
        if replacement not in after:
            after.append(replacement)
    current = effective_permissions(db, before)
    proposed = effective_permissions(db, after)
    added = sorted(proposed - current)
    if added:
        raise Refused(f"the target would grant {len(added)} permission(s) the user does not hold now: {added}")
    return {
        "user_id": user["_id"],
        "user_hash": hashed_user,
        "before": before,
        "after": after,
        "permissions_removed": sorted(current - proposed),
        "permissions_added": added,
        "permission_count_before": len(current),
        "permission_count_after": len(proposed),
    }


def apply(db: Any, change: Dict[str, Any], *, legacy: str, target: str, now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    result = db.users.update_one({"_id": change["user_id"], "roles": change["before"]},
                                 {"$set": {"roles": change["after"], "updated_at": now}})
    if getattr(result, "modified_count", 0) != 1:
        raise Refused("the user's roles changed since the dry run; run it again")
    receipt_id = f"rr-{uuid.uuid4().hex[:12]}"
    db[RECEIPTS].insert_one({
        "_id": receipt_id, "user_id": change["user_id"], "user_hash": change["user_hash"], "legacy": legacy,
        "target": target, "before": change["before"], "after": change["after"],
        "permissions_removed": change["permissions_removed"], "applied_at": now, "status": "applied",
    })
    db.audit_events.insert_one({
        "_id": f"audit-{receipt_id}", "event_type": "role_reference_remediated", "entity_type": "user",
        "entity_id": change["user_id"], "actor": "operator:remediate_role_reference", "timestamp": now,
        "details": {"receipt_id": receipt_id, "legacy": legacy, "target": target,
                    "permissions_removed": change["permissions_removed"]},
    })
    return receipt_id


def rollback(db: Any, receipt_id: str, *, now: Optional[datetime] = None) -> None:
    now = now or datetime.now(timezone.utc)
    receipt = db[RECEIPTS].find_one({"_id": receipt_id})
    if not receipt or receipt.get("status") != "applied":
        raise Refused("no applied receipt with that id")
    result = db.users.update_one({"_id": receipt["user_id"], "roles": receipt["after"]},
                                 {"$set": {"roles": receipt["before"], "updated_at": now}})
    if getattr(result, "modified_count", 0) != 1:
        raise Refused("the user's roles changed after the remediation; restore by hand from the receipt")
    db[RECEIPTS].update_one({"_id": receipt_id}, {"$set": {"status": "rolled_back", "rolled_back_at": now}})
    db.audit_events.insert_one({
        "_id": f"audit-{receipt_id}-rollback", "event_type": "role_reference_remediation_rolled_back",
        "entity_type": "user", "entity_id": receipt["user_id"], "actor": "operator:remediate_role_reference",
        "timestamp": now, "details": {"receipt_id": receipt_id},
    })


def _printable(change: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in change.items() if k != "user_id"}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--legacy", default="organization-admin")
    parser.add_argument("--target")
    parser.add_argument("--user-hash")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--rollback", metavar="RECEIPT_ID")
    args = parser.parse_args(argv)
    try:
        from pymongo import MongoClient

        from rbac_backend.core.config import settings

        db = MongoClient(settings.DATABASE_URL)[settings.MONGODB_DATABASE]
    except Exception as exc:
        print(f"cannot reach the database: {type(exc).__name__}")
        return EXIT_UNEVALUATED
    try:
        if args.rollback:
            rollback(db, args.rollback)
            print(f"rolled back {args.rollback}")
            return EXIT_OK
        if not args.target or not args.user_hash:
            parser.error("--target and --user-hash are required")
        change = plan(db, legacy=args.legacy, target=args.target, hashed_user=args.user_hash)
        print(_printable(change))
        if args.apply:
            print(f"applied, receipt {apply(db, change, legacy=args.legacy, target=args.target)}")
        else:
            print("dry run: nothing written; add --apply after owner approval")
        return EXIT_OK
    except Refused as refusal:
        print(f"REFUSED: {refusal}")
        return EXIT_REFUSED


if __name__ == "__main__":
    raise SystemExit(main())

"""Phase 4 tests for the Clause Index service: list, regenerate embedding,
and scope authorization.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from rbac_backend.core.permissions import Permissions
from rbac_backend.services.contract_clause import (
    ClauseIndexService,
    ClauseStorageService,
)


# --------------------------------------------------------------------------- #
# Async Mongo double
# --------------------------------------------------------------------------- #
class _Cursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def __aiter__(self):
        self._it = iter(self._docs)
        return self

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration


class FakeCollection:
    def __init__(self):
        self.docs = {}

    def find(self, filt, projection=None):
        did = filt.get("document_id")
        rows = [d for d in self.docs.values() if d.get("document_id") == did]
        if "retired_by_reader" in filt:
            rows = [d for d in rows if d.get("retired_by_reader") in (None, "")]
        return _Cursor(rows)

    async def find_one(self, filt):
        d = self.docs.get(filt.get("clause_uid"))
        return dict(d) if d else None

    async def update_one(self, filt, update, upsert=False):
        uid = filt["clause_uid"]
        if uid in self.docs:
            self.docs[uid].update(update.get("$set", {}))
        elif upsert:
            self.docs[uid] = {"clause_uid": uid, **update.get("$set", {})}

    async def delete_one(self, filt):
        self.docs.pop(filt.get("clause_uid"), None)


class FakeDB:
    def __init__(self):
        self.collections = {}

    def __getitem__(self, name):
        return self.collections.setdefault(name, FakeCollection())


class AllowPolicy:
    def __init__(self):
        self.calls = []

    async def authorize(self, current_user, permission, **kwargs):
        self.calls.append({"permission": permission, **kwargs})


class DenyPolicy:
    async def authorize(self, current_user, permission, **kwargs):
        raise HTTPException(status_code=403, detail="denied")


class _User:
    id = "user-1"


SCOPE = dict(org_id="org-A", project_id="proj-A", contract_id="ct-1", document_id="doc-1")


def _seed(db, **overrides):
    storage = ClauseStorageService(db=None)
    rec = storage.build_record(
        **{**SCOPE, "clause_no": "8.4", "clause_title": "EOT", "text": "clause body",
           "document_type": "GCC", **overrides}
    )
    db[ClauseIndexService.COLLECTION].docs[rec.clause_uid] = rec.to_mongo()
    return rec


# --------------------------------------------------------------------------- #
# List
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_list_clauses_returns_display_rows():
    db = FakeDB()
    _seed(db, clause_no="8", clause_title="General", page_start=1)
    _seed(db, clause_no="8.4", clause_title="EOT", page_start=2)
    svc = ClauseIndexService(db, policy_service=AllowPolicy())

    rows = await svc.list_clauses(_User(), document_id="doc-1", org_id="org-A", project_id="proj-A")
    assert len(rows) == 2
    assert {r["clause_no"] for r in rows} == {"8", "8.4"}
    assert "embedding_status" in rows[0] and "quality_status" in rows[0]


@pytest.mark.asyncio
async def test_list_leaves_out_records_a_rebuild_retired_unless_asked():
    db = FakeDB()
    _seed(db, clause_no="8.4", clause_title="EOT", page_start=2)
    retired = _seed(db, clause_no="8.5", clause_title="Old flat reading", page_start=2)
    db["contract_clauses"].docs[retired.clause_uid].update(
        is_current=False, is_superseded=True, retired_by_reader="margin_layout"
    )
    svc = ClauseIndexService(db, policy_service=AllowPolicy())

    rows = await svc.list_clauses(_User(), document_id="doc-1", org_id="org-A", project_id="proj-A")
    assert {r["clause_no"] for r in rows} == {"8.4"}
    assert all("text" not in r and "cleaned_text" not in r for r in rows)
    everything = await svc.list_clauses(
        _User(), document_id="doc-1", org_id="org-A", project_id="proj-A", include_retired=True
    )
    assert {r["clause_no"] for r in everything} == {"8.4", "8.5"}


@pytest.mark.asyncio
async def test_list_requires_clause_read_permission():
    db = FakeDB()
    _seed(db)
    svc = ClauseIndexService(db, policy_service=DenyPolicy())
    with pytest.raises(HTTPException):
        await svc.list_clauses(_User(), document_id="doc-1", org_id="org-A", project_id="proj-A")


# Editing a title, marking verified, superseding, merging and splitting are
# corrections and review decisions with a revision history. They are pinned
# over real Mongo in tests/integration/test_contract_clause_correction_mongo.py.


# --------------------------------------------------------------------------- #
# Regenerate embedding
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_regenerate_embedding_resets_status():
    db = FakeDB()
    rec = _seed(db)
    db[ClauseIndexService.COLLECTION].docs[rec.clause_uid]["embedding_status"] = "done"
    policy = AllowPolicy()
    svc = ClauseIndexService(db, policy_service=policy)

    await svc.regenerate_embedding(_User(), rec.clause_uid)
    stored = db[ClauseIndexService.COLLECTION].docs[rec.clause_uid]
    assert stored["embedding_status"] == "pending"
    assert stored["qdrant_point_id"] is None
    assert policy.calls[0]["permission"] == Permissions.AI_CONTRACT_PROCESSING_RUN

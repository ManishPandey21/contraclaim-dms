"""Letter Bench Phase 2 M2: project evidence retrieval is authorised BEFORE retrieval.

Real Mongo, real ``build_scope_query``, real ``DocumentService`` and the real
``RetrievalService`` Mongo path. What it pins:

* the drafting document scope keeps only documents that exist, belong to the
  record's organisation AND project, and are consumable; an id that resolves to
  nothing is treated as blocked;
* the actor's entitlement is in the eligibility query: another organisation's
  user, or a project user of another project, gets no documents, and Super
  Admin is narrowed to the record's organisation and project;
* contract documents never enter the generic document scope (their text has
  its own governed path), and the incoming letter is excluded when asked;
* ``RetrievalService.search`` pushes the eligible set into the store filter:
  a blocked document's chunks can no longer fill the top K and leave an
  eligible passage out (the post-filter gap), and nothing outside the scope is
  returned;
* the drafting context builder reads selected documents through the scoped
  lookup: another organisation's or project's document never reaches a source.

Opt-in: set ``LETTER_BENCH_EVIDENCE_MONGODB_URI`` to a disposable Mongo. Every
test creates and drops its own database.
"""

from __future__ import annotations

import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, List

import pytest
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorClient

MONGODB_URI_ENV = "LETTER_BENCH_EVIDENCE_MONGODB_URI"
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get(MONGODB_URI_ENV),
        reason=f"{MONGODB_URI_ENV} is not set; this suite needs a disposable Mongo",
    ),
]

ORG_A, ORG_B = "org-ev-a", "org-ev-b"
PROJ_A1, PROJ_A2, PROJ_B1 = "proj-ev-a1", "proj-ev-a2", "proj-ev-b1"

QUERY = "extension of time for late handover of the site at chainage 12"


def _doc(org: str, project: str, subject: str, **extra: Any) -> Dict[str, Any]:
    row = {
        "_id": ObjectId(),
        "organization_id": org,
        "project_id": project,
        "filename": f"{subject}.pdf",
        "filetype": "application/pdf",
        "filesize": 100,
        "uploadType": "incoming",
        "date": datetime(2026, 11, 1, tzinfo=timezone.utc),
        "subject": subject,
        "status": "active",
        "createdBy": "seed",
        "processing_status": "metadata_extracted",
        "full_text": f"{subject}: {QUERY}.",
    }
    row.update(extra)
    return row


def _chunk(doc: Dict[str, Any], index: int, text: str) -> Dict[str, Any]:
    return {
        "org_id": doc["organization_id"],
        "project_id": doc["project_id"],
        "document_id": str(doc["_id"]),
        "chunk_id": f"{doc['_id']}:{index}",
        "page_start": 1,
        "text": text,
        "tags": [],
    }


def _user(role: str, org: str, projects: List[str]) -> Any:
    return SimpleNamespace(
        id=f"user-{role}-{org}",
        roles=[role],
        organization_id=org,
        organizations=[org],
        projects=projects,
    )


@asynccontextmanager
async def _world() -> AsyncIterator[Dict[str, Any]]:
    client = AsyncIOMotorClient(os.environ[MONGODB_URI_ENV], serverSelectionTimeoutMS=5000)
    name = f"lb_evidence_{uuid.uuid4().hex[:10]}"
    db = client[name]
    docs = {
        "a1_letter": _doc(ORG_A, PROJ_A1, "Engineer instruction EI-14"),
        "a1_record": _doc(ORG_A, PROJ_A1, "Site handover record"),
        "a1_incoming": _doc(ORG_A, PROJ_A1, "Contractor notice CTR-118"),
        "a1_contract": _doc(ORG_A, PROJ_A1, "Conditions of Contract", uploadType="contract"),
        "a1_quarantined": _doc(ORG_A, PROJ_A1, "Duplicate upload", duplicate_status="duplicate"),
        "a1_review": _doc(ORG_A, PROJ_A1, "Unverified scan", processing_status="human_review_required"),
        "a1_deleted": _doc(ORG_A, PROJ_A1, "Withdrawn letter", lifecycle_state="deleted"),
        "a2_letter": _doc(ORG_A, PROJ_A2, "Other project letter"),
        "b1_letter": _doc(ORG_B, PROJ_B1, "Other organisation letter"),
    }
    try:
        await db.documents.insert_many(list(docs.values()))
        yield {"db": db, "docs": docs, "ids": {k: str(v["_id"]) for k, v in docs.items()}}
    finally:
        await client.drop_database(name)
        client.close()


def _retrieval(db: Any) -> Any:
    from rbac_backend.config.document_processing_config import DocumentProcessingConfig
    from rbac_backend.observability.service import ObservabilityService
    from rbac_backend.retrieval.embeddings import EmbeddingClient
    from rbac_backend.retrieval.generator import LLMGenerator
    from rbac_backend.retrieval.service import RetrievalService

    class _UnhealthyVectors:
        """Forces the Mongo store, so the real Mongo filter is what is tested."""

        def is_healthy(self) -> bool:
            return False

        async def search(self, *args: Any, **kwargs: Any) -> List[Dict[str, Any]]:  # pragma: no cover
            raise AssertionError("the vector store must not be queried when unhealthy")

    offline = DocumentProcessingConfig(openai_api_key=None, ai_enabled=False)
    return RetrievalService(
        db=db,
        embedding_client=EmbeddingClient(offline),
        vector_client=_UnhealthyVectors(),
        llm_generator=LLMGenerator(offline),
        observability=ObservabilityService(db),
    )


# --------------------------------------------------------------------------- #
# The workspace-bounded consumable set (publication_policy)


async def test_the_drafting_scope_keeps_only_existing_consumable_documents_of_the_workspace() -> None:
    from rbac_backend.services.publication_policy import consumable_document_ids_in_workspace

    async with _world() as world:
        ids = world["ids"]
        asked = [*ids.values(), str(ObjectId()), "not-an-object-id"]
        eligible = await consumable_document_ids_in_workspace(
            world["db"], asked, organization_id=ORG_A, project_id=PROJ_A1
        )
        assert eligible == {ids["a1_letter"], ids["a1_record"], ids["a1_incoming"], ids["a1_contract"]}
        # Fails closed without an organisation.
        assert await consumable_document_ids_in_workspace(
            world["db"], asked, organization_id=None, project_id=PROJ_A1
        ) == set()
        # The other organisation sees only its own.
        assert await consumable_document_ids_in_workspace(
            world["db"], asked, organization_id=ORG_B, project_id=PROJ_B1
        ) == {ids["b1_letter"]}


# --------------------------------------------------------------------------- #
# Actor entitlement in the eligibility query (AssertionEvidence)


async def test_eligibility_reads_the_actors_entitlement_and_the_records_workspace() -> None:
    from rbac_backend.services.assertion_evidence import AssertionEvidence

    async with _world() as world:
        ids = world["ids"]
        evidence = AssertionEvidence(world["db"])
        member, _ = await evidence.eligible_document_ids(
            ORG_A, PROJ_A1, _user("projectuser", ORG_A, [PROJ_A1]), exclude=[ids["a1_incoming"]]
        )
        # Contract text has its own path; blocked, quarantined and deleted never enter.
        assert set(member) == {ids["a1_letter"], ids["a1_record"]}

        other_project, _ = await evidence.eligible_document_ids(
            ORG_A, PROJ_A1, _user("projectuser", ORG_A, [PROJ_A2])
        )
        assert other_project == []
        other_org, _ = await evidence.eligible_document_ids(
            ORG_A, PROJ_A1, _user("orgadmin", ORG_B, [])
        )
        assert other_org == []
        admin, _ = await evidence.eligible_document_ids(ORG_A, PROJ_A1, _user("superadmin", ORG_B, []))
        assert set(admin) == {ids["a1_letter"], ids["a1_record"], ids["a1_incoming"]}
        assert ids["a2_letter"] not in admin and ids["b1_letter"] not in admin
        none, warnings = await evidence.eligible_document_ids(ORG_A, PROJ_A1, None)
        assert none == [] and warnings


# --------------------------------------------------------------------------- #
# Retrieval with the scope pushed into the store filter


async def _seed_chunks(world: Dict[str, Any]) -> None:
    docs = world["docs"]
    # The quarantined duplicate is the best lexical match and is inserted first,
    # many times: it fills the scan window if the scope is not in the filter.
    blocked = [_chunk(docs["a1_quarantined"], i, f"{QUERY} {QUERY}") for i in range(40)]
    others = [
        _chunk(docs["b1_letter"], 0, f"{QUERY} {QUERY}"),
        _chunk(docs["a2_letter"], 0, f"{QUERY} {QUERY}"),
        _chunk(docs["a1_contract"], 0, f"{QUERY} {QUERY}"),
        _chunk(docs["a1_record"], 0, f"Site handover record: {QUERY}."),
        _chunk(docs["a1_letter"], 0, "Engineer instruction EI-14 on drainage."),
    ]
    await world["db"].chunks.insert_many([*blocked, *others])


async def test_a_blocked_document_no_longer_crowds_eligible_passages_out_of_the_top_k() -> None:
    from rbac_backend.retrieval.models import SearchBackend, SearchFilters, SearchRequest

    async with _world() as world:
        await _seed_chunks(world)
        ids = world["ids"]
        service = _retrieval(world["db"])
        request = SearchRequest(
            query=QUERY, filters=SearchFilters(org_id=ORG_A, project_id=PROJ_A1), limit=2,
            backend=SearchBackend.MONGO,
        )
        user = _user("projectuser", ORG_A, [PROJ_A1])

        # Without a drafting scope the store reads the first window, all of it
        # blocked, and the post-filter leaves nothing: the gap M2 closes.
        unscoped = await service.search(request, user, log_run=False)
        assert unscoped.results == []

        eligible = [ids["a1_letter"], ids["a1_record"]]
        scoped = await service.search(request, user, log_run=False, eligible_document_ids=eligible)
        returned = {r.document_id for r in scoped.results}
        assert ids["a1_record"] in returned
        assert returned <= set(eligible)


async def test_the_scope_is_re_resolved_so_a_caller_cannot_widen_it() -> None:
    from rbac_backend.retrieval.models import SearchBackend, SearchFilters, SearchRequest

    async with _world() as world:
        await _seed_chunks(world)
        ids = world["ids"]
        service = _retrieval(world["db"])
        request = SearchRequest(
            query=QUERY, filters=SearchFilters(org_id=ORG_A, project_id=PROJ_A1), limit=10,
            backend=SearchBackend.MONGO,
        )
        user = _user("projectuser", ORG_A, [PROJ_A1])
        # Another organisation's, another project's, a quarantined and an
        # unresolvable id offered as "eligible": none of them is searched.
        offered = [ids["b1_letter"], ids["a2_letter"], ids["a1_quarantined"], str(ObjectId())]
        response = await service.search(request, user, log_run=False, eligible_document_ids=offered)
        assert response.results == []
        # An empty scope retrieves nothing; it never falls back to the unscoped search.
        assert (await service.search(request, user, log_run=False, eligible_document_ids=[])).results == []
        # A scope plus an explicit document outside it: nothing.
        narrowed = request.model_copy(
            update={"filters": SearchFilters(org_id=ORG_A, project_id=PROJ_A1, document_id=ids["b1_letter"])}
        )
        assert (
            await service.search(narrowed, user, log_run=False, eligible_document_ids=[ids["a1_record"]])
        ).results == []


async def test_document_passages_end_to_end_never_cross_the_workspace() -> None:
    from rbac_backend.services.assertion_evidence import AssertionEvidence

    async with _world() as world:
        await _seed_chunks(world)
        ids = world["ids"]
        db = world["db"]

        async def factory() -> Any:
            return _retrieval(db)

        evidence = AssertionEvidence(db, retrieval_factory=factory)
        user = _user("projectuser", ORG_A, [PROJ_A1])
        eligible, _ = await evidence.eligible_document_ids(ORG_A, PROJ_A1, user, exclude=[ids["a1_incoming"]])
        passages, warnings = await evidence.document_passages(ORG_A, PROJ_A1, user, QUERY, eligible, limit=3)
        assert not warnings and passages
        assert {p.document_id for p in passages} <= {ids["a1_letter"], ids["a1_record"]}
        assert all(p.organization_id == ORG_A and p.project_id == PROJ_A1 for p in passages)
        assert all(p.source_type == "context_document" and p.metadata.get("retrieved") for p in passages)

        # A user of another organisation drafting on this record gets nothing to search.
        outsider = _user("orgadmin", ORG_B, [])
        outsider_eligible, _ = await evidence.eligible_document_ids(ORG_A, PROJ_A1, outsider)
        assert outsider_eligible == []
        assert (await evidence.document_passages(ORG_A, PROJ_A1, outsider, QUERY, outsider_eligible))[0] == []


# --------------------------------------------------------------------------- #
# Selected context documents (DraftContextBuilder._document_sources)


async def test_selected_context_documents_are_read_through_the_scoped_lookup() -> None:
    from rbac_backend.services.document_service import DocumentService
    from rbac_backend.services.letter_drafting.context import DraftContextBuilder

    async with _world() as world:
        ids = world["ids"]
        builder = DraftContextBuilder.__new__(DraftContextBuilder)
        builder.document_service = DocumentService(world["db"])
        letter = SimpleNamespace(organization_id=ORG_A, project_id=PROJ_A1, context_document_ids=[])
        request = SimpleNamespace(
            document_ids=[ids["a1_record"], ids["a2_letter"], ids["b1_letter"], ids["a1_quarantined"]]
        )
        warnings: List[str] = []
        selected, sources, _ = await builder._document_sources(
            letter, request, ORG_A, PROJ_A1, warnings, _user("projectuser", ORG_A, [PROJ_A1])
        )
        assert selected == [ids["a1_record"]]
        assert {s.document_id for s in sources} == {ids["a1_record"]}
        assert any("3 selected context document(s) were not used" in w for w in warnings)
        assert not any(ids["b1_letter"] in w or ids["a2_letter"] in w for w in warnings)

        # The same request by a user of another project reads nothing.
        warnings = []
        selected, sources, _ = await builder._document_sources(
            letter, request, ORG_A, PROJ_A1, warnings, _user("projectuser", ORG_A, [PROJ_A2])
        )
        assert selected == [] and sources == []

        # A letter with no organisation reads nothing at all.
        warnings = []
        orphan = SimpleNamespace(organization_id="", project_id="", context_document_ids=[])
        selected, sources, _ = await builder._document_sources(
            orphan, request, "", "", warnings, _user("superadmin", ORG_A, [])
        )
        assert selected == [] and sources == [] and warnings

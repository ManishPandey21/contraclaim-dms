"""M2: the drafting document scope is part of every vector-store filter.

The real-Mongo suite (``integration/test_letter_bench_evidence_mongo.py``)
covers the Mongo stores and the eligibility query. This covers the Qdrant
paths, which the Mongo suite cannot reach: the generic namespace and the
``contract_clauses`` namespace must both receive the eligible ids as their
``document_id`` condition, BEFORE the store applies its limit.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from rbac_backend.config.document_processing_config import DocumentProcessingConfig
from rbac_backend.retrieval.embeddings import EmbeddingClient
from rbac_backend.retrieval.generator import LLMGenerator
from rbac_backend.retrieval.models import SearchBackend, SearchFilters, SearchRequest
from rbac_backend.retrieval.service import RetrievalService
from rbac_backend.services import publication_policy

ELIGIBLE = ["d-1", "d-2"]


class _Vectors:
    def __init__(self, hits: List[Dict[str, Any]]) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.hits = hits

    def is_healthy(self) -> bool:
        return True

    async def search(self, vector, filters, limit=5, namespace=None, allow_global=False):
        self.calls.append({"filters": dict(filters), "limit": limit, "namespace": namespace})
        return list(self.hits)


class _Observability:
    async def log_run(self, **kwargs: Any) -> None:  # pragma: no cover - log_run=False
        return None


def _service(vectors: _Vectors) -> RetrievalService:
    offline = DocumentProcessingConfig(openai_api_key=None, ai_enabled=False)
    service = RetrievalService(
        db=SimpleNamespace(),
        embedding_client=EmbeddingClient(offline),
        vector_client=vectors,
        llm_generator=LLMGenerator(offline),
        observability=_Observability(),
    )

    async def _no_blocked(ids):
        return set()

    service._blocked_document_ids = _no_blocked  # type: ignore[method-assign]
    return service


@pytest.fixture
def scope(monkeypatch):
    seen: Dict[str, Any] = {}

    async def _eligible(db, ids, *, organization_id, project_id):
        seen.update(ids=list(ids), org=organization_id, project=project_id)
        return {i for i in ids if i in ELIGIBLE}

    monkeypatch.setattr(publication_policy, "consumable_document_ids_in_workspace", _eligible)
    return seen


def _hit(doc: str) -> Dict[str, Any]:
    return {"score": 0.9, "payload": {"document_id": doc, "chunk_id": f"{doc}:0", "text": "passage"}}


async def test_the_generic_namespace_filters_on_the_eligible_ids(scope) -> None:
    vectors = _Vectors([_hit("d-1"), _hit("d-9")])
    request = SearchRequest(query="handover", filters=SearchFilters(org_id="o", project_id="p"), limit=4)
    response = await _service(vectors).search(
        request, SimpleNamespace(id="u"), log_run=False, eligible_document_ids=["d-2", "d-1", "x-other"]
    )
    assert scope == {"ids": ["d-2", "d-1", "x-other"], "org": "o", "project": "p"}
    assert vectors.calls and all(c["filters"]["document_id"] == ["d-1", "d-2"] for c in vectors.calls)
    assert all(c["filters"]["org_id"] == "o" and c["filters"]["project_id"] == "p" for c in vectors.calls)
    # A store that ignored its filter is still contained.
    assert [r.document_id for r in response.results] == ["d-1"]


async def test_the_contract_clause_namespace_filters_on_the_eligible_ids(scope) -> None:
    vectors = _Vectors([_hit("d-2")])
    request = SearchRequest(
        query="clause 8.4",
        filters=SearchFilters(org_id="o", project_id="p", doc_type="contract"),
        limit=4,
        backend=SearchBackend.QDRANT,
    )
    await _service(vectors).search(request, SimpleNamespace(id="u"), log_run=False, eligible_document_ids=ELIGIBLE)
    clause_calls = [c for c in vectors.calls if c["namespace"] == "contract_clauses"]
    assert clause_calls and all(c["filters"]["document_id"] == ELIGIBLE for c in clause_calls)


async def test_an_empty_or_ineligible_scope_never_reaches_a_store(scope) -> None:
    vectors = _Vectors([_hit("d-1")])
    request = SearchRequest(query="handover", filters=SearchFilters(org_id="o", project_id="p"), limit=4)
    service = _service(vectors)
    for offered in ([], ["x-other"]):
        response = await service.search(request, SimpleNamespace(id="u"), log_run=False, eligible_document_ids=offered)
        assert response.results == []
    assert vectors.calls == []


async def test_without_a_scope_the_search_is_unchanged(scope) -> None:
    vectors = _Vectors([_hit("d-9")])
    request = SearchRequest(query="handover", filters=SearchFilters(org_id="o", project_id="p"), limit=4)
    response = await _service(vectors).search(request, SimpleNamespace(id="u"), log_run=False)
    assert scope == {} and vectors.calls[0]["filters"]["document_id"] is None
    assert [r.document_id for r in response.results] == ["d-9"]

"""M2 in the Bench: project-document passages reach the paragraph prompt and the run ledger.

The eligibility query and the store filter are proven against real Mongo in
``integration/test_letter_bench_evidence_mongo.py``. This pins how compose uses
them: the incoming letter is excluded from the eligible set (the sender's own
words never support the sender), only eligible documents' passages are used
even when a retrieval answers with something else, the passages the prompt saw
are in the run's source ledger, and a retrieval failure is a visible note,
never a wider search.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

from rbac_backend.models.letter_drafting import DraftRun
from rbac_backend.retrieval.models import SearchResponse, SearchResult, SearchStrategy
from rbac_backend.services.assertion_evidence import AssertionEvidence
from rbac_backend.tests import test_letter_bench_service as harness

SITE_DOC = "doc-site-record-1"
FOREIGN_DOC = "doc-of-another-org"
PASSAGE = "Site handover record: the Employer handed over chainage 10 to 14 on 4 March 2026."


class _Retrieval:
    def __init__(self, fail: bool = False) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.fail = fail

    async def search(self, request, current_user, log_run=True, *, eligible_document_ids=None):
        self.calls.append({"query": request.query, "eligible": list(eligible_document_ids or []), "log": log_run})
        if self.fail:
            raise TimeoutError("vector store timed out")
        return SearchResponse(
            results=[
                SearchResult(document_id=FOREIGN_DOC, chunk_id="f:0", score=0.99, snippet="foreign",
                             payload={"text": "FOREIGN ORGANISATION TEXT"}),
                SearchResult(document_id=SITE_DOC, chunk_id="s:0", score=0.8, page=3, snippet=PASSAGE,
                             payload={"text": PASSAGE, "subject": "Site handover record"}),
            ],
            strategy_used=SearchStrategy.VANILLA,
        )


class _Evidence(AssertionEvidence):
    def __init__(self, db: Any, retrieval: _Retrieval) -> None:
        async def factory() -> _Retrieval:
            return retrieval

        super().__init__(db, retrieval_factory=factory)
        self.excluded: List[str] = []

    async def eligible_document_ids(self, organization_id, project_id, current_user, *, exclude=()):
        self.excluded = list(exclude)
        assert (organization_id, project_id) == (harness.ORG, harness.PROJECT)
        return [SITE_DOC], []


def _setup(monkeypatch, retrieval: _Retrieval):
    llm = harness.StubLLM(analysis={"assertions": []})
    service, db, _ = harness._bench(monkeypatch, llm)
    service.evidence = _Evidence(db, retrieval)
    return service, db, llm


async def test_document_passages_reach_the_prompt_and_the_run_ledger(monkeypatch) -> None:
    retrieval = _Retrieval()
    service, db, llm = _setup(monkeypatch, retrieval)
    letter_id = await harness._opened(service)
    bench = await harness._composed(service, letter_id)

    assert service.evidence.excluded == [harness.DOC_ID]  # the incoming letter is never evidence
    assert retrieval.calls and all(c["eligible"] == [SITE_DOC] and c["log"] is False for c in retrieval.calls)
    prompts = [p for p in llm.calls if "write the reply paragraph" in p]
    assert prompts and all(PASSAGE in p for p in prompts)
    assert not any("FOREIGN ORGANISATION TEXT" in p for p in llm.calls)

    run = DraftRun(**next(d for d in db.letter_draft_runs.docs if d["run_id"] == bench.board.draft_run_id))
    retrieved = [s for s in run.sources if s.metadata.get("retrieved")]
    assert retrieved and {s.document_id for s in retrieved} == {SITE_DOC}
    assert all(s.organization_id == harness.ORG and s.project_id == harness.PROJECT for s in retrieved)
    assert retrieved[0].page_numbers == [3]
    points = [p for p in bench.board.reply_paragraphs if p.part == "point"]
    assert all(any(i.startswith("document_passage:") for i in p.source_ids) for p in points)


async def test_a_retrieval_failure_is_a_note_and_no_passages(monkeypatch) -> None:
    retrieval = _Retrieval(fail=True)
    service, db, llm = _setup(monkeypatch, retrieval)
    letter_id = await harness._opened(service)
    bench = await harness._composed(service, letter_id)
    assert "Project document search unavailable: TimeoutError" in bench.board.internal_note
    assert "timed out" not in bench.board.internal_note  # the type, never the message
    run = DraftRun(**next(d for d in db.letter_draft_runs.docs if d["run_id"] == bench.board.draft_run_id))
    assert not [s for s in run.sources if s.metadata.get("retrieved")]


async def test_no_eligible_documents_means_no_search(monkeypatch) -> None:
    retrieval = _Retrieval()
    service, _, _ = _setup(monkeypatch, retrieval)

    async def none(*args, **kwargs):
        return [], []

    service.evidence.eligible_document_ids = none  # type: ignore[method-assign]
    letter_id = await harness._opened(service)
    await harness._composed(service, letter_id)
    assert retrieval.calls == []


def test_the_default_facade_builds_no_retrieval_until_it_is_needed() -> None:
    evidence = AssertionEvidence(SimpleNamespace())
    assert evidence._retrieval is None

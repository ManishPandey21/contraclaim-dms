"""Letter Bench Phase 2, M3: precedence and the per-assertion assessment.

Precedence is decided by ``resolve_precedence`` from canonical legal effects
only, and applied to a clause only where two instruments of one contract both
carry it. The amended wording is never dropped: it is marked as not
governing, and the governing wording always comes with it. With no canonical
effect the clause is unresolved, never picked by relevance.

The assessment has eleven fields; each is populated or carries a reason, and
contradicting evidence is never dropped.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from rbac_backend.models.contract_document import ApplicableInstrument, ContractDocumentType
from rbac_backend.models.letter_bench import Assertion, ClauseCheck, ReplyParagraph
from rbac_backend.models.letter_drafting import DraftRun, GroundingStatement, SourceEvidence
from rbac_backend.services.assertion_evidence import (
    AssertionEvidence,
    apply_clause_precedence,
    render_passages,
    select_for_assertion,
)
from rbac_backend.services.letter_drafting.assessment import ASSESSMENT_FIELDS, build_assessment
from rbac_backend.tests import test_letter_bench_service as harness

ORG, PROJECT = "org-p", "proj-p"


def _instrument(cd_id: str, doc_id: str, kind: ContractDocumentType, contract: str = "MAIN") -> ApplicableInstrument:
    return ApplicableInstrument(
        contract_document_id=cd_id,
        document_id=doc_id,
        document_version_id=f"{doc_id}-v1",
        organization_id=ORG,
        project_id=PROJECT,
        contract_id=contract,
        contract_document_type=kind,
        classification_revision=1,
        applicability_event_id=f"ev-{cd_id}",
    )


GCC = _instrument("cd-gcc", "doc-gcc", ContractDocumentType.GENERAL_CONDITIONS)
SCC = _instrument("cd-scc", "doc-scc", ContractDocumentType.PARTICULAR_CONDITIONS)
OTHER_GCC = _instrument("cd-gcc-2", "doc-gcc-2", ContractDocumentType.GENERAL_CONDITIONS, contract="SIDE")
OVERRIDE = {"kind": "OVERRIDE", "source_contract_document_id": "cd-scc", "target_contract_document_id": "cd-gcc"}


def _clause(number: str, instrument: ApplicableInstrument, text: str) -> SourceEvidence:
    kind = instrument.contract_document_type.value
    return SourceEvidence(
        source_id=f"clause_record:{instrument.document_id}:{number}",
        source_type="contract_clause",
        allowed_use="clause",
        organization_id=ORG,
        project_id=PROJECT,
        label=f"Clause {number} ({kind})",
        text=text,
        document_id=instrument.document_id,
        clause_number=number,
        metadata={
            "contract_id": instrument.contract_id,
            "contract_document_id": instrument.contract_document_id,
            "contract_document_type": kind,
        },
    )


def _ledger() -> List[SourceEvidence]:
    return [
        _clause("8.4", GCC, "The Contractor is entitled to an extension of time for delay caused by the Employer."),
        _clause("8.4", SCC, "Clause 8.4 is replaced: extension of time only where notice was given within 14 days."),
        _clause("14.1", GCC, "The Contract Price is the lump sum."),
    ]


# --------------------------------------------------------------------------- #
# Precedence


def test_an_overriding_scc_governs_and_the_gcc_wording_is_kept_as_not_governing() -> None:
    ledger = _ledger()
    assert apply_clause_precedence(ledger, [GCC, SCC], [OVERRIDE]) == []
    gcc, scc, lone = ledger
    assert scc.metadata["precedence"] == "governs" and scc.metadata["supersedes"] is True
    assert gcc.metadata["precedence"] == "superseded"
    assert gcc.metadata["governed_by"] == scc.label
    assert "precedence" not in lone.metadata  # nothing amends a clause only one instrument has


def test_supersede_is_an_overriding_effect_too() -> None:
    ledger = _ledger()
    effect = {**OVERRIDE, "kind": "supersede"}
    apply_clause_precedence(ledger, [GCC, SCC], [effect])
    assert [s.metadata.get("precedence") for s in ledger[:2]] == ["superseded", "governs"]


def test_without_a_canonical_effect_the_clause_is_unresolved_never_picked() -> None:
    ledger = _ledger()
    noise = {"kind": "REFERENCES", "source_contract_document_id": "cd-scc", "target_contract_document_id": "cd-gcc"}
    apply_clause_precedence(ledger, [GCC, SCC], [noise])
    assert [s.metadata.get("precedence") for s in ledger[:2]] == ["unresolved", "unresolved"]
    assert all(s.metadata.get("governed_by") is None for s in ledger[:2])


def test_clauses_of_different_contracts_are_never_compared() -> None:
    ledger = [_clause("8.4", GCC, "a"), _clause("8.4", OTHER_GCC, "b")]
    apply_clause_precedence(ledger, [GCC, OTHER_GCC], [])
    assert all("precedence" not in s.metadata for s in ledger)


def test_a_clause_without_a_resolved_instrument_is_left_alone() -> None:
    ledger = _ledger()
    apply_clause_precedence(ledger, [GCC], [OVERRIDE])  # the SCC is not in the universe
    assert all("precedence" not in s.metadata for s in ledger)


def test_a_chosen_clause_brings_its_whole_precedence_group() -> None:
    ledger = _ledger()
    apply_clause_precedence(ledger, [GCC, SCC], [OVERRIDE])
    chosen = select_for_assertion(ledger, "The Contractor claims an extension of time.", ["8.4"], limit=1)
    assert {s.source_id for s in chosen} == {ledger[0].source_id, ledger[1].source_id}


def test_the_prompt_says_which_wording_governs() -> None:
    ledger = _ledger()
    apply_clause_precedence(ledger, [GCC, SCC], [OVERRIDE])
    text = render_passages(ledger[:2])
    assert f"[amended - does not govern; {ledger[1].label} governs] {ledger[0].label}" in text
    assert f"[governs - amends the clause below] {ledger[1].label}" in text
    unresolved = _ledger()
    apply_clause_precedence(unresolved, [GCC, SCC], [])
    assert "[precedence unresolved - confirm which instrument governs]" in render_passages(unresolved[:1])


class _Cursor:
    def __init__(self, rows: List[Dict[str, Any]]) -> None:
        self.rows = rows

    def limit(self, n: int) -> "_Cursor":
        return self

    def __aiter__(self):
        async def gen():
            for row in self.rows:
                yield row

        return gen()


async def test_the_clause_ledger_applies_precedence_from_the_universe() -> None:
    rows = [
        {"clause_uid": "g84", "clause_no": "8.4", "document_id": "doc-gcc", "cleaned_text": "GCC 8.4 words"},
        {"clause_uid": "s84", "clause_no": "8.4", "document_id": "doc-scc", "cleaned_text": "SCC 8.4 words"},
    ]
    queries: List[Dict[str, Any]] = []

    def find(query: Dict[str, Any]) -> _Cursor:
        queries.append(query)
        return _Cursor(rows)

    db = SimpleNamespace(contract_clauses=SimpleNamespace(find=find))

    async def resolver(db, user, *, organization_id, project_id, mode):
        return SimpleNamespace(
            eligible_document_ids=frozenset({"doc-gcc", "doc-scc"}),
            instruments=(GCC, SCC),
            legal_effects=(OVERRIDE,),
        )

    ledger, warnings = await AssertionEvidence(db, universe_resolver=resolver).clause_ledger(
        ORG, PROJECT, SimpleNamespace(id="u")
    )
    assert warnings == []
    assert queries[0]["document_id"] == {"$in": ["doc-gcc", "doc-scc"]}
    states = {s.document_id: s.metadata.get("precedence") for s in ledger}
    assert states == {"doc-gcc": "superseded", "doc-scc": "governs"}
    assert {s.metadata["contract_document_type"] for s in ledger} == {"general_conditions", "particular_conditions"}


# --------------------------------------------------------------------------- #
# Assessment


def _source(source_id: str, use: str, **extra: Any) -> SourceEvidence:
    return SourceEvidence(
        source_id=source_id,
        source_type="prior_correspondence" if use == "history_only" else "context_document",
        allowed_use=use,
        organization_id=ORG,
        project_id=PROJECT,
        label=source_id,
        text=source_id,
        **extra,
    )


def _statement(text: str, status: str, source_id: Optional[str] = None, **extra: Any) -> GroundingStatement:
    return GroundingStatement(text=text, classification="verified_fact", status=status, source_id=source_id, **extra)


def test_every_field_is_populated_and_contradictions_are_kept() -> None:
    ledger = _ledger()
    apply_clause_precedence(ledger, [GCC, SCC], [])  # unresolved -> a risk
    assertion = Assertion(
        assertion_id="A1",
        quoted_text="The Employer delayed handover of the site.",
        clause_checks=[ClauseCheck(clause_number="8.4"), ClauseCheck(clause_number="20.1")],
    )
    paragraph = ReplyParagraph(
        paragraph_id="P-A1",
        assertion_id="A1",
        text="Handover took place on 4 March 2026. The site was free of obstruction. "
        "Notice was late. [CONFIRM: date of the notice]",
    )
    passages = [
        *ledger[:2],
        _source("document_passage:d1:0", "fact", document_id="d1", page_numbers=[3]),
        _source("register:claims:c1", "fact"),
        _source("thread:L1", "history_only", letter_id="L1"),
    ]
    grounding = [
        _statement("Handover took place on 4 March 2026.", "supported", "document_passage:d1:0"),
        _statement(
            "The site was free of obstruction.", "contradicted", "register:claims:c1", contradiction="Hindrance H-3 open"
        ),
        _statement("Notice was late.", "unsupported"),
        _statement("A sentence of another paragraph.", "contradicted", "document_passage:d1:0"),
    ]
    record = build_assessment(
        assertion,
        sender="Employer's Engineer",
        paragraph=paragraph,
        passages=passages,
        grounding=grounding,
        residual_risks=["Time bar may apply."],
    )
    assert record.party == "Employer's Engineer" and record.party_basis
    assert [p.precedence for p in record.provisions] == ["unresolved", "unresolved"]
    assert [s.source_id for s in record.supporting_evidence] == ["document_passage:d1:0"]
    assert record.supporting_evidence[0].page_numbers == [3]
    assert [c.note for c in record.contradicting_evidence] == ["Hindrance H-3 open"]
    assert [p.letter_id for p in record.previous_position] == ["L1"]
    assert any("20.1" in m for m in record.missing_information)
    assert not any("8.4" in m for m in record.missing_information)
    assert "To confirm: date of the notice" in record.missing_information
    assert record.proposed_paragraph_id == "P-A1"
    assert len(record.citations) == len(passages)
    assert "date of the notice" in record.facts_requiring_confirmation
    assert "Notice was late." in record.facts_requiring_confirmation
    assert "Time bar may apply." in record.risks
    assert any(r.startswith("Contradicting evidence:") for r in record.risks)
    assert any("Clause 8.4" in r and "not settled" in r for r in record.risks)
    assert record.verifier == "not_run"
    for name in ASSESSMENT_FIELDS:
        assert getattr(record, name) or name in record.none_found, name


def test_an_empty_assessment_says_why_for_every_field() -> None:
    record = build_assessment(
        Assertion(assertion_id="A2", quoted_text=""), sender=None, paragraph=None, passages=[], grounding=[]
    )
    assert set(record.none_found) == set(ASSESSMENT_FIELDS)
    assert "semantic verifier has not run" in record.none_found["contradicting_evidence"]


async def test_compose_records_one_assessment_per_assertion(monkeypatch) -> None:
    llm = harness.StubLLM(analysis={"assertions": []})
    service, db, _ = harness._bench(monkeypatch, llm)
    letter_id = await harness._opened(service)
    bench = await harness._composed(service, letter_id)
    board = bench.board
    assert board.assertions
    assert [a.assertion_id for a in board.assessments] == [
        a.assertion_id for a in sorted(board.assertions, key=lambda item: item.order)
    ]
    run = DraftRun(**next(d for d in db.letter_draft_runs.docs if d["run_id"] == board.draft_run_id))
    ledger_ids = {s.source_id for s in run.sources}
    for record in board.assessments:
        for name in ASSESSMENT_FIELDS:
            assert getattr(record, name) or name in record.none_found, name
        assert {c.source_id for c in record.citations} <= ledger_ids

"""Evidence passages per assertion: authorised, relevant, and what the check sees.

The Bench used to give the model clause numbers and titles only, and the
grounding check matched the draft against a ledger the model never saw. These
tests pin the fix: the clause words reach the paragraph prompt, they come only
from the actor's eligible universe for the letter's own project, and the
grounding check judges the draft against those same passages.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, List

from rbac_backend.models.letter_drafting import DraftRun, SourceEvidence
from rbac_backend.services.assertion_evidence import AssertionEvidence, render_passages, select_for_assertion
from rbac_backend.tests import test_letter_bench_service as bench_tests
from rbac_backend.tests.bench_fakes import FakeDB

ORG, PROJECT = bench_tests.ORG, bench_tests.PROJECT
NOTICE = "The claiming Party shall give a Notice to the Engineer within 28 days after becoming aware of the event."


def _clause(doc: str, number: str, text: str, *, org: str = ORG, project: str = PROJECT, **extra: Any) -> dict:
    return {
        "clause_uid": f"{doc}:{number}", "document_id": doc, "org_id": org, "project_id": project,
        "is_current": True, "is_authorised_for_ai": True, "clause_no": number,
        "clause_title": extra.pop("title", None), "cleaned_text": text, "document_type": extra.pop("document_type", "GCC"),
        **extra,
    }


class _Universe:
    """Stands in for resolve_authorized_project_universe and records its calls."""

    def __init__(self, eligible: List[str], *, fail: bool = False) -> None:
        self.eligible = eligible
        self.fail = fail
        self.calls: List[tuple] = []

    async def __call__(self, db, current_user, *, organization_id, project_id, mode):
        self.calls.append((getattr(current_user, "id", None), organization_id, project_id, type(mode).__name__))
        if self.fail:
            raise RuntimeError("applicability not resolvable")
        return SimpleNamespace(eligible_document_ids=frozenset(self.eligible))


def _source(number: str, text: str, title: str = "") -> SourceEvidence:
    return SourceEvidence(source_id=f"c:{number}", source_type="contract_clause", allowed_use="clause",
                          label=f"Clause {number}", clause_number=number, clause_title=title, text=text)


# --------------------------------------------------------------------------- #
# Authorisation: the universe is part of the query
# --------------------------------------------------------------------------- #
async def test_only_clauses_of_the_actors_eligible_documents_are_read() -> None:
    db = FakeDB()
    db.contract_clauses.docs.extend([
        _clause("gcc", "20.2", NOTICE),
        _clause("superseded-doc", "20.2", "Old wording: notice within 56 days."),  # not eligible
        _clause("gcc", "8.4", "Extension of time.", is_authorised_for_ai=False),
        _clause("gcc", "8.5", "Delays by authorities.", is_current=False),
        _clause("gcc", "1.1", "Definitions.", org="org-other"),  # mis-stamped row of another org
        _clause("gcc", "1.2", "Interpretation.", project="proj-other"),
    ])
    universe = _Universe(["gcc"])
    user = SimpleNamespace(id="user1")
    ledger, warnings = await AssertionEvidence(db, universe_resolver=universe).clause_ledger(ORG, PROJECT, user)
    assert [s.clause_number for s in ledger] == ["20.2"] and warnings == []
    assert ledger[0].text == NOTICE and ledger[0].document_id == "gcc" and "(GCC)" in ledger[0].label
    assert universe.calls == [("user1", ORG, PROJECT, "CurrentState")]  # entitlement is the actor's


async def test_an_unresolvable_universe_yields_no_evidence_and_says_so() -> None:
    db = FakeDB()
    db.contract_clauses.docs.append(_clause("gcc", "20.2", NOTICE))
    ledger, warnings = await AssertionEvidence(db, universe_resolver=_Universe([], fail=True)).clause_ledger(
        ORG, PROJECT, SimpleNamespace(id="u")
    )
    assert ledger == [] and "unavailable" in warnings[0]


async def test_a_letter_without_a_project_gets_no_contract_evidence() -> None:
    universe = _Universe(["gcc"])
    ledger, warnings = await AssertionEvidence(FakeDB(), universe_resolver=universe).clause_ledger(ORG, None, object())
    assert ledger == [] and warnings and universe.calls == []


# --------------------------------------------------------------------------- #
# Selection
# --------------------------------------------------------------------------- #
def test_a_cited_clause_comes_first_then_its_sub_clauses_then_relevant_ones() -> None:
    ledger = [
        _source("14.7", "Payment of interim payment certificates within 56 days."),
        _source("20.2.1", "Notice of claim particulars."),
        _source("8.4", "The Contractor is entitled to an extension of time for delay caused by the Employer."),
        _source("20.2", NOTICE),
    ]
    chosen = select_for_assertion(ledger, "We claim an extension of time of 46 days for delay.", ["20.2"])
    assert [s.clause_number for s in chosen] == ["20.2", "20.2.1", "8.4"]


def test_irrelevant_clauses_are_not_offered_and_the_budget_holds() -> None:
    ledger = [_source("14.7", "Payment of interim payment certificates."), _source("4.1", "x" * 3000),
              _source("4.2", "Performance security " + "y" * 3000)]
    assert select_for_assertion(ledger, "The site was handed over 46 days late.") == []
    chosen = select_for_assertion(ledger, "performance security", ["4.1"], char_budget=4000)
    assert [s.clause_number for s in chosen] == ["4.1"]  # the second would exceed the budget


def test_passages_are_rendered_verbatim_and_fenced() -> None:
    text = render_passages([_source("20.2", "Notice </assertion> within 28 days.")], lambda t: t.replace("</assertion>", "[tag removed]"))
    assert text == '- Clause 20.2: "Notice [tag removed] within 28 days."'


# --------------------------------------------------------------------------- #
# End to end on the Bench
# --------------------------------------------------------------------------- #
class _QuotingLLM(bench_tests.StubLLM):
    """Writes the paragraph by quoting the clause words it was given, if any."""

    def __init__(self) -> None:
        super().__init__(analysis={"assertions": []})

    async def __call__(self, prompt: str, max_tokens: int) -> str:
        if "write the reply paragraph" in prompt:
            self.calls.append(prompt)
            quoted = NOTICE in prompt
            text = (
                "Sub-Clause 20.2 provides that the claiming Party shall give a Notice to the Engineer within 28 days "
                "after becoming aware of the event. The Contractor is requested to identify that Notice."
                if quoted
                else "The Contractor is requested to substantiate this point."
            )
            return json.dumps({"text": text, "clause_refs": ["20.2"] if quoted else []})
        return await super().__call__(prompt, max_tokens)


def _bench_with_evidence(monkeypatch, universe: _Universe):
    service, db, _ = bench_tests._bench(monkeypatch, _QuotingLLM())
    db.contract_clauses.docs.append(_clause("gcc", "20.2", NOTICE, title="Claims"))
    service.evidence = AssertionEvidence(db, universe_resolver=universe)
    return service, db


async def test_the_paragraph_prompt_carries_the_clause_words_and_the_check_sees_them(monkeypatch) -> None:
    service, db = _bench_with_evidence(monkeypatch, _Universe(["gcc"]))
    letter_id = await bench_tests._opened(service)
    bench = await bench_tests._composed(service, letter_id)
    prompts = [c for c in service.executor.llm.calls if "write the reply paragraph" in c]
    points = {p.assertion_id: p for p in bench.board.reply_paragraphs if p.part == "point"}
    # A1 is the notice under Sub-Clause 20.2: it gets the clause words. The
    # other assertions share no terms with it and are not given it.
    assert points["A1"].source_ids == ["clause_record:gcc:20.2"]
    assert all(points[a].source_ids == [] for a in ("A2", "A3", "A4"))
    assert len(prompts) == 4 and sum(NOTICE in p for p in prompts) == 1
    run = DraftRun(**next(d for d in db.letter_draft_runs.docs if d["run_id"] == bench.board.draft_run_id))
    assert "clause_record:gcc:20.2" in {s.source_id for s in run.sources}
    provision = next(s for s in run.grounding if "within 28 days" in s.text)
    assert provision.status == "supported" and provision.source_id == "clause_record:gcc:20.2"


async def test_without_eligible_clauses_the_model_is_told_to_confirm_wording(monkeypatch) -> None:
    service, db = _bench_with_evidence(monkeypatch, _Universe([]))  # nothing eligible
    letter_id = await bench_tests._opened(service)
    bench = await bench_tests._composed(service, letter_id)
    point = next(p for p in bench.board.reply_paragraphs if p.part == "point")
    assert point.source_ids == [] and "28 days" not in point.text


async def test_a_cited_clause_brings_both_the_gcc_text_and_its_scc_amendment() -> None:
    """Both instruments are offered, labelled by type; which governs is M3 (precedence)."""
    db = FakeDB()
    db.contract_clauses.docs.extend([
        _clause("gcc", "8.4", "The Contractor is entitled to an extension of time.", document_type="GCC"),
        _clause("scc", "8.4", "Sub-Clause 8.4 is deleted and replaced: no extension for weather.", document_type="SCC"),
        _clause("gcc", "8.4", "Old GCC wording.", is_current=False, clause_uid="gcc:8.4-v1"),
    ])
    ledger, _ = await AssertionEvidence(db, universe_resolver=_Universe(["gcc", "scc"])).clause_ledger(
        ORG, PROJECT, SimpleNamespace(id="u")
    )
    chosen = select_for_assertion(ledger, "We claim an extension of time under Sub-Clause 8.4.", ["8.4"])
    labels = sorted(s.label for s in chosen)
    assert labels == ["Clause 8.4 (GCC)", "Clause 8.4 (SCC)"]
    assert all("Old GCC wording" not in (s.text or "") for s in chosen)  # superseded version never offered

"""The clause check must find a cited clause however large the project's index is.

`_load_records` used to read the first 400 authorised rows of the project and
look the cited numbers up among those. A project with more rows than that (one
contract volume can carry more) then had real clauses reported as "not found in
the project's clause index", with legal review demanded on a false negative.
The query is now narrowed to the cited numbers.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

from rbac_backend.models.letter_drafting import CitedClauseEvaluation, IncomingLetterAnalysis
from rbac_backend.services.letter_drafting.clause_checker import ClauseCheckingAgent

ORG, PROJECT = "org-1", "project-1"


class _Cursor:
    def __init__(self, rows: List[Dict[str, Any]]) -> None:
        self.rows = list(rows)

    def limit(self, value: int) -> "_Cursor":
        self.rows = self.rows[:value]
        return self

    def __aiter__(self):
        async def _gen():
            for row in self.rows:
                yield row

        return _gen()


class _Collection:
    """Honours equality and ``$in`` filters, in insertion order, like a real find."""

    def __init__(self, rows: List[Dict[str, Any]]) -> None:
        self.rows = rows
        self.queries: List[Dict[str, Any]] = []

    def find(self, query: Dict[str, Any]) -> _Cursor:
        self.queries.append(query)

        def matches(row: Dict[str, Any]) -> bool:
            for key, wanted in query.items():
                value = row.get(key)
                if isinstance(wanted, dict) and "$in" in wanted:
                    if str(value) not in {str(item) for item in wanted["$in"]}:
                        return False
                elif value != wanted:
                    return False
            return True

        return _Cursor([row for row in self.rows if matches(row)])


class _DB:
    def __init__(self, clauses: List[Dict[str, Any]]) -> None:
        self._c = {"contract_clauses": _Collection(clauses), "documents": _Collection([])}

    def __getitem__(self, name: str) -> _Collection:
        return self._c.setdefault(name, _Collection([]))

    def __getattr__(self, name: str) -> _Collection:
        return self[name]


def _clause(number: str, *, project: str = PROJECT, authorised: bool = True) -> Dict[str, Any]:
    return {
        "_id": f"cc-{project}-{number}",
        "org_id": ORG,
        "project_id": project,
        "document_id": "doc-1",
        "clause_no": number,
        "clause_title": f"Title of {number}",
        "is_current": True,
        "is_authorised_for_ai": authorised,
        "cleaned_text": f"Wording of clause {number} on extension of time for completion.",
    }


def _analysis(*cited: str) -> IncomingLetterAnalysis:
    return IncomingLetterAnalysis(
        subject="Extension of time for completion",
        main_request="Grant an extension of time for completion",
        cited_clause_evaluations=[CitedClauseEvaluation(clause_number=number) for number in cited],
    )


def _enrich(db: _DB, *cited: str) -> Dict[str, CitedClauseEvaluation]:
    agent = ClauseCheckingAgent(db)
    enriched = asyncio.run(agent.enrich(_analysis(*cited), ORG, PROJECT))
    return {item.clause_number: item for item in enriched.cited_clause_evaluations}


def _large_index(extra: List[Dict[str, Any]]) -> _DB:
    # 1,000 rows ahead of the cited one: far past the old 400-row window.
    return _DB([_clause(f"90.{n}") for n in range(1000)] + extra)


def test_a_cited_clause_beyond_the_first_400_rows_is_found() -> None:
    result = _enrich(_large_index([_clause("8.4")]), "GCC 8.4")["GCC 8.4"]
    assert result.exists_in_contract is True
    assert result.clause_title == "Title of 8.4"
    assert "clause 8.4" in (result.quoted_text or "")


def test_a_clause_that_is_not_in_a_large_index_is_still_reported_missing() -> None:
    result = _enrich(_large_index([]), "8.4")["8.4"]
    assert result.exists_in_contract is False
    assert "not found" in (result.drafter_comment or "")
    assert result.legal_or_commercial_review_required is True


def test_a_project_with_no_index_is_not_told_the_clause_is_missing() -> None:
    result = _enrich(_DB([]), "8.4")["8.4"]
    assert result.exists_in_contract is None
    assert "not clause-indexed" in (result.drafter_comment or "")


def test_an_unauthorised_or_foreign_row_never_answers_for_the_project() -> None:
    db = _large_index([_clause("8.4", authorised=False), _clause("8.4", project="project-2")])
    result = _enrich(db, "8.4")["8.4"]
    assert result.exists_in_contract is False


def test_each_cited_number_is_asked_for_with_every_authority_filter() -> None:
    db = _large_index([_clause("8.4")])
    _enrich(db, "Sub-Clause 8.4", "SCC 9.2")
    asked = [q for q in db["contract_clauses"].queries if "clause_no" in q]
    assert [q["clause_no"] for q in asked] == ["8.4", "9.2"]
    for query in asked:
        assert query["org_id"] == ORG and query["project_id"] == PROJECT
        assert query["is_current"] is True and query["is_authorised_for_ai"] is True


# ---------------------------------------------------------------------------
# A letter cites "Sub-Clauses 17.8 and 17.9" or "GCC Sub-Clause 17.5(b)". The
# contract holds one row per printed clause, so an item is inside its clause.
def _check(rows: List[Dict[str, Any]], *cited: str) -> List[CitedClauseEvaluation]:
    found = _enrich(_DB(rows), *cited)
    return [found[number] for number in cited]


def _clause_17_5() -> Dict[str, Any]:
    return {
        **_clause("17.5"),
        "cleaned_text": (
            "Disputes shall be settled as follows: (a) by conciliation, as provided; "
            "(b) by arbitration, where the time for completion is disputed."
        ),
    }


def test_a_plural_prefix_does_not_hide_the_clause() -> None:
    checked = _check([_clause("17.8")], "Sub-Clauses 17.8", "Clauses 17.8")
    assert [e.exists_in_contract for e in checked] == [True, True]


def test_an_item_is_found_inside_the_clause_that_holds_it() -> None:
    (checked,) = _check([_clause_17_5()], "GCC Sub-Clause 17.5(b)")
    assert checked.exists_in_contract is True
    assert (checked.quoted_text or "").startswith("(b) by arbitration")
    assert "17.5" in (checked.drafter_comment or "")


def test_a_clause_without_the_cited_item_is_not_reported_as_found() -> None:
    (checked,) = _check([_clause_17_5()], "17.5(f)")
    assert checked.exists_in_contract is False
    assert "17.5" in (checked.drafter_comment or "")
    assert checked.legal_or_commercial_review_required is True


def test_a_row_of_its_own_wins_over_the_parent_clause() -> None:
    own = {**_clause("17.5(b)"), "cleaned_text": "The item has its own row."}
    (checked,) = _check([_clause_17_5(), own], "17.5(b)")
    assert checked.quoted_text == "The item has its own row."


def test_an_unauthorised_parent_clause_is_not_read_for_an_item() -> None:
    parent = {**_clause_17_5(), "is_authorised_for_ai": False}
    (checked,) = _check([parent, _clause("1.1")], "17.5(b)")
    assert checked.exists_in_contract is False

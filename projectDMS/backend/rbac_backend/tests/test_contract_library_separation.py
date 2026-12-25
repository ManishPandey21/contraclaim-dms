"""The contract library and the general Document Library do not mix.

A document uploaded through Contract Upload (``uploadType`` "contract") is
listed by the contract library and the contract screens only. The Document
Library, its search, export, counts and reports go through
``general_library_only`` / ``NOT_A_CONTRACT_UPLOAD``; the general upload and the
metadata edit go through ``refuse_contract_type_in_general_workflow``.

The HTTP behaviour over real Mongo is in
``integration/test_enclosure_child_processing_mongo.py``.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest

from rbac_backend.services import document_service as document_service_module
from rbac_backend.services.contract_source import (
    NOT_A_CONTRACT_UPLOAD,
    GeneralWorkflowContractTypeRefused,
    general_library_only,
    is_contract_upload,
    is_contract_upload_type,
    refuse_contract_type_in_general_workflow,
)


@pytest.mark.parametrize("value", ["contract", "Contract", "CONTRACT", " contract ", "contract\n"])
def test_contract_type_is_recognised_in_any_spelling(value: str) -> None:
    assert is_contract_upload_type(value)
    assert is_contract_upload({"uploadType": value})


@pytest.mark.parametrize("value", [None, "", "incoming", "outgoing", "contracts", "subcontract"])
def test_other_types_are_not_the_contract_type(value: Any) -> None:
    assert not is_contract_upload_type(value)


def test_unfiltered_query_gets_the_exclusion() -> None:
    assert general_library_only({"organization_id": "org"}) == {
        "organization_id": "org",
        **NOT_A_CONTRACT_UPLOAD,
    }


@pytest.mark.parametrize("asked", ["incoming", "contract", {"$regex": "^(incoming|outgoing)$", "$options": "i"}])
def test_a_caller_filter_narrows_but_never_reopens_the_library(asked: Any) -> None:
    restricted = general_library_only({"uploadType": asked, "$and": [{"status": "Received"}]})
    assert restricted["uploadType"] == asked
    assert restricted["$and"] == [{"status": "Received"}, NOT_A_CONTRACT_UPLOAD]


def test_the_helper_does_not_mutate_its_argument_or_the_shared_clause() -> None:
    query: Dict[str, Any] = {"uploadType": "incoming"}
    general_library_only(query)["$and"].append({"x": 1})
    assert query == {"uploadType": "incoming"}
    assert NOT_A_CONTRACT_UPLOAD == {
        "uploadType": {"$not": {"$regex": r"^\s*contract\s*$", "$options": "i"}}
    }


def _listed_filter(monkeypatch: pytest.MonkeyPatch, query: Dict[str, Any], **kwargs: Any) -> Dict[str, Any]:
    seen: List[Dict[str, Any]] = []

    async def fake_fetch(collection: Any, *, filter: Dict[str, Any], **_: Any) -> Any:
        seen.append(filter)

        class _Page:
            total = 0

        return [], _Page()

    class _Db:
        documents = object()

    service = document_service_module.DocumentService.__new__(document_service_module.DocumentService)

    async def _get_db() -> Any:
        return _Db()

    service._get_db = _get_db  # type: ignore[method-assign]
    monkeypatch.setattr(document_service_module, "fetch_paginated", fake_fetch)
    asyncio.run(service.list_documents(query, {"skip": 0, "limit": 10}, **kwargs))
    return seen[0]


def test_list_documents_excludes_contract_uploads_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    listed = _listed_filter(monkeypatch, {"organization_id": "org"})
    assert listed["uploadType"] == NOT_A_CONTRACT_UPLOAD["uploadType"]


def test_list_documents_does_not_serve_contracts_to_a_plain_caller_who_names_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listed = _listed_filter(monkeypatch, {"uploadType": "contract"})
    assert NOT_A_CONTRACT_UPLOAD in listed["$and"]


def test_only_the_opted_in_caller_naming_the_contract_type_gets_contracts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listed = _listed_filter(monkeypatch, {"uploadType": "contract"}, contract_uploads_on_request=True)
    assert listed["uploadType"] == "contract" and "$and" not in listed
    # Opting in without naming the type, or with a pattern, changes nothing.
    assert _listed_filter(monkeypatch, {}, contract_uploads_on_request=True)["uploadType"] == (
        NOT_A_CONTRACT_UPLOAD["uploadType"]
    )
    pattern = {"$regex": "contract", "$options": "i"}
    listed = _listed_filter(monkeypatch, {"uploadType": pattern}, contract_uploads_on_request=True)
    assert NOT_A_CONTRACT_UPLOAD in listed["$and"]


@pytest.mark.parametrize("requested", ["contract", "Contract", " CONTRACT "])
def test_general_upload_cannot_create_a_contract_document(requested: str) -> None:
    with pytest.raises(GeneralWorkflowContractTypeRefused):
        refuse_contract_type_in_general_workflow(requested=requested, creating=True)


@pytest.mark.parametrize("requested", ["incoming", "outgoing"])
def test_general_upload_creates_correspondence(requested: str) -> None:
    refuse_contract_type_in_general_workflow(requested=requested, creating=True)


@pytest.mark.parametrize(
    ("stored", "requested"),
    [("contract", "outgoing"), ("contract", "incoming"), ("incoming", "contract"), (None, "Contract")],
)
def test_an_edit_cannot_cross_between_the_libraries(stored: Any, requested: str) -> None:
    with pytest.raises(GeneralWorkflowContractTypeRefused):
        refuse_contract_type_in_general_workflow(stored=stored, requested=requested)


@pytest.mark.parametrize(
    ("stored", "requested"),
    [("incoming", "outgoing"), ("outgoing", "incoming"), ("contract", "contract"), ("contract", None), ("incoming", None)],
)
def test_an_edit_within_a_library_is_allowed(stored: Any, requested: Any) -> None:
    refuse_contract_type_in_general_workflow(stored=stored, requested=requested)

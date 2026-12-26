"""Whether a document's derived evidence belongs to the contract writers.

A contract's evidence - clause rows with page provenance and their vector
points - has exactly two writers: contract ingest (and its reindex) before
promotion, and the contract-worker's reprojection once a Contract Master
instrument names the document. Every generic writer (the ingestion pipeline,
the general reprocess path, storage-sync repair, the vector reconcilers) must
leave such a document alone, and every one asks this module, so they cannot
drift apart.

A document is a contract source when either holds:

* it is a contract upload (``uploadType`` "contract", any casing or padding,
  as the document model accepts), promoted or not; or
* a Contract Master instrument names it (``governed_by_contract_master``),
  whatever its upload type says.

The second check reads the database, so a writer that runs for a while asks
again immediately before each destructive step: promotion can commit, and an
upload type can be edited, while it works.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

CONTRACT_UPLOAD_TYPE = "contract"

#: Mongo clause matching every Document that is NOT a contract upload, with the
#: same tolerance as ``is_contract_upload`` (any casing or padding). A row with
#: no ``uploadType`` matches: it is not a contract upload.
NOT_A_CONTRACT_UPLOAD: Dict[str, Any] = {
    "uploadType": {"$not": {"$regex": r"^\s*contract\s*$", "$options": "i"}}
}


def is_contract_upload_type(value: Any) -> bool:
    """True when ``value`` is the contract upload type, any casing or padding."""
    return str(value or "").strip().lower() == CONTRACT_UPLOAD_TYPE


def general_library_only(query: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """``query`` restricted to the general Document Library: no contract upload.

    A document uploaded through Contract Upload belongs to the contract library
    (``/contracts/list``, the clause and Contract Master screens) and never to
    the Document Library, its search, export, counts or reports. The clause is
    ANDed with whatever ``query`` already says about ``uploadType``, so a
    caller-supplied filter can narrow the library but never reopen it to
    contracts.
    """
    restricted = dict(query or {})
    if "uploadType" not in restricted:
        restricted.update(NOT_A_CONTRACT_UPLOAD)
        return restricted
    restricted["$and"] = [*restricted.get("$and", []), dict(NOT_A_CONTRACT_UPLOAD)]
    return restricted


class GeneralWorkflowContractTypeRefused(ValueError):
    """A general document workflow tried to set or clear the contract type."""


def refuse_contract_type_in_general_workflow(
    *, stored: Any = None, requested: Any = None, creating: bool = False
) -> None:
    """Keep classification a property of the upload page, not of an edit.

    Only Contract Upload creates a contract document. The general upload may
    not create one, and a metadata edit may neither turn correspondence into a
    contract nor a contract into correspondence: either would move a document
    between the two libraries without the contract verification workflow.
    """
    if creating:
        if is_contract_upload_type(requested):
            raise GeneralWorkflowContractTypeRefused(
                "Contract documents are uploaded through Contract Upload, not the document upload"
            )
        return
    if requested is None:
        return
    if is_contract_upload_type(stored) != is_contract_upload_type(requested):
        raise GeneralWorkflowContractTypeRefused(
            "A document cannot be moved between the contract library and the document "
            "library by editing its type; upload it through the page it belongs to"
        )


class ContractSourceWriteRefused(RuntimeError):
    """A generic writer reached a contract source; nothing was written."""


def is_contract_upload(document: Optional[Mapping[str, Any]]) -> bool:
    """The upload-type half of the rule; needs no database read."""
    return is_contract_upload_type((document or {}).get("uploadType"))


async def is_contract_source(
    db: Any, document_id: Any, document: Optional[Mapping[str, Any]] = None
) -> bool:
    """The whole rule. ``document`` is the canonical row when the caller has it.

    Fails closed: an unreadable instrument collection raises (see
    ``governed_by_contract_master``) rather than answering "not a contract".
    """
    if is_contract_upload(document):
        return True
    from .document_service import governed_by_contract_master

    stored_id = (document or {}).get("_id")
    return await governed_by_contract_master(db, document_id, stored_id)


async def refuse_contract_source_write(
    db: Any, document_id: Any, document: Optional[Mapping[str, Any]], *, step: str
) -> None:
    """Raise ``ContractSourceWriteRefused`` if ``document_id`` is a contract source.

    ``document`` should be re-read by the caller just before ``step``, so an
    upload type edited mid-run counts; the instrument is always read fresh.
    """
    if await is_contract_source(db, document_id, document):
        raise ContractSourceWriteRefused(
            f"Document {document_id} is a contract source (a contract upload or "
            f"governed by a Contract Master instrument); {step} was not performed. "
            "Its evidence is rebuilt by the contract ingest, reindex and reprojection."
        )

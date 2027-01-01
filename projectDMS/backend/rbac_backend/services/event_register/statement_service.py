"""Statements and party roles of the event register (Phase 2): authorised reads and writes.

A statement is one thing one letter says, at one place on one page of one
revision, attributed to the party who wrote the letter. This service takes
statements from a letter's canonical page text, lets people check them against
the page, and keeps the project's party role map that says who a sender is
under the Contract.

Rules every write keeps (owner, 26 December 2026: people can verify evidence
and correct its extraction; they cannot manufacture factual or adjudicated
status by selecting it):

* a letter is read only by someone who may view that letter, in the selected
  project, and never when it is a contract source (``contract_source``): the
  correspondence pipeline writes nothing from, or to, the contract layer;
* taking statements twice from the same revision writes nothing new;
* a review says the record matches the page. It never says the statement is
  true, and there is no input that sets a standing;
* a correction never edits a statement. It writes a new one by a named person
  at the same place and keeps the old one, superseded. It may change how the
  statement was read (stance, type, dates, wording of the restatement, which
  party of the role map wrote it). It cannot turn a party's position into a
  record;
* verification is by a different person from the reviewer;
* a party's role comes only from the role map. Setting a role is an audited
  act of an administrator of the chronology, with a reason.
"""

from __future__ import annotations

import inspect
import logging
import re
from datetime import date, datetime, timezone
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from ...core.permissions import Permissions
from ...models.event_register import (
    AssertionKind,
    Origin,
    PartyRole,
    RecordState,
    ReviewState,
    Stance,
    assert_storable,
)
from . import identifiers, scope, statements
from .service import RegisterNotFound, _plain
from .store import ASSERTIONS, PARTY_ROLES, RegisterConflict, RegisterError, RegisterStore

__all__ = ["StatementService"]

logger = logging.getLogger(__name__)

_CHECKED = (ReviewState.REVIEWED.value, ReviewState.VERIFIED.value)
_PARTY_FLAGS = ("unidentified_party", "ambiguous_party", "party_role_unreviewed")
_CORRECTABLE = frozenset({"stance", "event_type", "dates", "proposition", "party_key", "kind"})
_SLUG = re.compile(r"[^a-z0-9]+")

#: ``proposer(document, pages) -> iterable of {page_number, quote, stance, event_type?}``.
#: None is wired unless ``EVENT_REGISTER_MODEL_PROPOSALS`` is set: see ``statement_proposer``.
#: It may be a plain function or a coroutine function (``statement_proposer.ModelProposer``).
Proposer = Callable[
    [Mapping[str, Any], Sequence[statements.PageText]],
    Union[Iterable[Mapping[str, Any]], Awaitable[Iterable[Mapping[str, Any]]]],
]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _actor(current_user: Any) -> str:
    return str(getattr(current_user, "id", "") or "")


def _iso_date(value: Any) -> Optional[str]:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value or "").strip()
    return text[:10] if re.match(r"\d{4}-\d{2}-\d{2}", text) else (text or None)


def _same_words(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """Whether two readings of one revision cite the same words: one place lies within the other."""
    ca, cb = a.get("citation") or {}, b.get("citation") or {}
    if ca.get("page_number") != cb.get("page_number") or (a.get("kind") == "record") != (b.get("kind") == "record"):
        return False
    first, last = int(ca.get("start") or 0), int(ca.get("end") or 0)
    start, end = int(cb.get("start") or 0), int(cb.get("end") or 0)
    return (start <= first and last <= end) or (first <= start and end <= last)


class StatementService:
    def __init__(self, db: Any, policy_service: Any = None, proposer: Optional[Proposer] = None,
                 model_name: Optional[str] = None, prompt_version: Optional[str] = None,
                 model_unavailable: bool = False) -> None:
        self.db = db
        self.policy_service = policy_service
        self.store = RegisterStore(db)
        self.proposer = proposer
        self.model_name = model_name
        self.prompt_version = prompt_version
        #: The model step is switched on but no model is configured: said in every result.
        self.model_unavailable = model_unavailable

    async def _authorize(self, current_user: Any, key: Mapping[str, str], permission: str) -> None:
        if self.policy_service is not None:
            await self.policy_service.authorize(
                current_user, permission, resource_type="event_register",
                organization_id=key["organization_id"], project_id=key["project_id"],
            )
        # After authorisation, so that the answer tells an unauthorised caller nothing.
        # While a pilot list is set, a project outside it has no statements to read or review.
        if not scope.reading_allowed(key["organization_id"], key["project_id"]):
            raise RegisterNotFound("The event register is not switched on for this project")

    @staticmethod
    def _must_be_processed(key: Mapping[str, str]) -> None:
        """Statements are taken only for a project the register processes: switched on and on the pilot list."""
        if not scope.processing_allowed(key["organization_id"], key["project_id"]):
            raise RegisterNotFound("The event register is not switched on for this project")

    async def _party_roles(self, key: Mapping[str, str]) -> List[Dict[str, Any]]:
        # A record merged into another party is history: its names now belong to that party.
        return [row async for row in self.db[PARTY_ROLES].find(dict(key)).sort([("party_label", 1)])
                if not row.get("merged_into_party_key")]

    # ------------------------------------------------------------------ #
    # Taking statements from a letter
    # ------------------------------------------------------------------ #
    async def extract_document(self, current_user: Any, *, org_id: str, project_id: str, document_id: str,
                               selection: Any) -> Dict[str, Any]:
        """Take the statements of one letter from its canonical page text. Idempotent per revision."""
        from ..canonical_evidence_service import _find_document, get_document_canonical_evidence

        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_CREATE)
        self._must_be_processed(key)
        # Authorises the caller for this document and binds it to the navbar selection.
        evidence = await get_document_canonical_evidence(
            self.db, str(document_id), current_user=current_user, selection=selection, policy=self.policy_service
        )
        if str(evidence.organization_id or "") != key["organization_id"] or str(evidence.project_id or "") != key["project_id"]:
            raise RegisterNotFound("No such document in this project")
        document = await _find_document(self.db, str(document_id)) or {}
        return await self._take(key, document, evidence, _actor(current_user))

    async def extract_for_run(self, key: Mapping[str, str], document: Mapping[str, Any],
                              run: Mapping[str, Any]) -> Dict[str, Any]:
        """The same taking of statements for a queued run, which has no user and no navbar selection.

        The run's authority is the queue's: the document row decides the scope
        and must be of the organisation and project the run was queued for. A
        deleted document, a contract source and a revision that is no longer
        the published one are refused, exactly as for a person.
        """
        from ..canonical_evidence_service import _read_canonical_evidence

        key = self.store.key(key.get("organization_id"), key.get("project_id"))
        self._must_be_processed(key)
        organization = str(document.get("organization_id") or document.get("organizationId") or "")
        project = str(document.get("project_id") or document.get("projectId") or "")
        if (organization, project) != (key["organization_id"], key["project_id"]):
            raise RegisterNotFound("The document is not of the project this run was queued for")
        if document.get("lifecycle_state") == "deleted":
            raise RegisterNotFound("The document has been deleted")
        evidence = await _read_canonical_evidence(self.db, dict(document))
        wanted = run.get("canonical_revision")
        if wanted is not None and evidence.canonical_revision is not None and int(wanted) != int(evidence.canonical_revision):
            raise RegisterConflict(
                f"The run was queued for revision {wanted}; revision {evidence.canonical_revision} is the published one"
            )
        return await self._take(key, document, evidence, None)

    async def _take(self, key: Mapping[str, str], document: Mapping[str, Any], evidence: Any,
                    actor_id: Optional[str]) -> Dict[str, Any]:
        from ..canonical_evidence_service import EVIDENCE_PUBLISHED
        from ..contract_source import is_contract_source

        if await is_contract_source(self.db, evidence.document_id, document):
            raise RegisterConflict(
                "This is a contract document. Statements are taken from correspondence only; "
                "what the Contract provides is read from its authorised clauses"
            )
        out: Dict[str, Any] = {"document_id": evidence.document_id, "canonical_revision": evidence.canonical_revision,
                               "recorded": 0, "already_recorded": 0, "carried_forward": 0, "made_stale": 0, "read_again": 0,
                               "model_proposals": None, "unavailable": None}
        if evidence.status != EVIDENCE_PUBLISHED or not evidence.pages:
            out["unavailable"] = (f"The page text of this document is not available to read (evidence {evidence.status}). "
                                  "No statement is taken without a page to cite.")
            return out
        pages = [
            statements.PageText(page.page_number, page.start, evidence.page_text(page.page_number), bool(page.needs_review))
            for page in evidence.pages if not page.text_withheld
        ]
        source = {
            "document_id": evidence.document_id,
            "canonical_revision": int(evidence.canonical_revision or 0),
            "canonical_sha256": (evidence.manifest or {}).get("canonical_sha256"),
            "sender": document.get("from"),
            # The party a person confirmed, or the project's registered names resolved, for this letter's sender.
            "sender_party_key": (((document.get("party_identification") or {}).get("sender") or {}).get("party_key")
                                 if ((document.get("party_identification") or {}).get("sender") or {}).get("state")
                                 in {"matched", "confirmed"} else None),
            "recipient": document.get("to"),
            "letter_no": document.get("letterNo"),
            "letter_date": _iso_date(document.get("date")),
        }
        roles = await self._party_roles(key)
        result = statements.extract_statements(source, pages, roles)
        rows = list(result["statements"])
        if self.proposer is not None:
            # A failed model step never stops the letter: the rules' statements are recorded and the
            # result says the model step failed.
            try:
                proposed = self.proposer(source, pages)
                if inspect.isawaitable(proposed):
                    proposed = await proposed
                accepted = statements.accept_model_proposals(
                    source, pages, list(proposed), roles, model=self.model_name,
                    prompt_version=self.prompt_version, already=rows,
                )
                rows.extend(accepted["statements"])
                out["model_proposals"] = {"kept": len(accepted["statements"]), "dropped": accepted["dropped"],
                                          "failed": None}
            except Exception as exc:  # noqa: BLE001 - any provider or parsing failure degrades to rules only
                logger.warning("[event_register] model proposals failed for document %s: %s", evidence.document_id, exc)
                out["model_proposals"] = {"kept": 0, "dropped": {}, "failed": str(exc)[:300] or type(exc).__name__}
        elif self.model_unavailable:
            out["model_proposals"] = {"kept": 0, "dropped": {}, "failed": "no model is configured"}
        await self._resolve_references(key, evidence.document_id, rows)
        out["truncated"] = result["truncated"]
        out["sender"] = result["sender"]

        earlier = [
            row async for row in self.db[ASSERTIONS].find({
                **key, "citation.document_id": evidence.document_id, "state": RecordState.ACTIVE.value,
                "citation.canonical_revision": {"$lt": source["canonical_revision"]},
            })
        ]
        # The same revision read before by an earlier version of the rules. What a person wrote or checked at a
        # place stands, and the new reading does not repeat it; the rest gives way to the new reading.
        older = [
            row async for row in self.db[ASSERTIONS].find({
                **key, "citation.document_id": evidence.document_id, "state": RecordState.ACTIVE.value,
                "citation.canonical_revision": source["canonical_revision"],
                "extraction.extractor_version": {"$ne": statements.EXTRACTOR_VERSION},
                "origin": {"$in": [Origin.RULE.value, Origin.PERSON.value]},
            })
        ]
        stands = [row for row in older if row.get("origin") == Origin.PERSON.value
                  or row.get("review_state") not in (None, ReviewState.UNREVIEWED.value)]
        rows = [row for row in rows if not any(
            _same_words(row, kept) and (kept.get("review_state") != ReviewState.REJECTED.value
                                        or kept.get("stance") == row.get("stance")) for kept in stands)]
        given_way = [row for row in older if row not in stands]
        # The same words on the same page keep the checks people already made.
        carried: Dict[Any, Dict[str, Any]] = {}
        for old in earlier:
            citation = old.get("citation") or {}
            carried.setdefault(
                (citation.get("page_number"), citation.get("quote_sha256"), old.get("kind"), old.get("origin")), old)
        replaced: Dict[str, str] = {}
        for row in rows:
            citation = row["citation"]
            old = carried.get((citation["page_number"], citation["quote_sha256"], row["kind"], row["origin"]))
            if old and old.get("review_state") in _CHECKED:
                for field in ("review_state", "reviewed_by", "reviewed_at", "verified_by", "verified_at"):
                    if old.get(field) is not None:
                        row[field] = old[field]
                row["extraction"]["carried_from_assertion_id"] = old["assertion_id"]
            if await self.store.record_assertion(key, row):
                out["recorded"] += 1
                if old:
                    replaced[old["assertion_id"]] = row["assertion_id"]
                    out["carried_forward"] += 1 if row["extraction"].get("carried_from_assertion_id") else 0
            else:
                out["already_recorded"] += 1
                if old:
                    replaced[old["assertion_id"]] = row["assertion_id"]
        now = _now()
        for old in given_way:
            new_id = next((row["assertion_id"] for row in rows if _same_words(row, old) and row["kind"] == old.get("kind")),
                          None)
            gone = {"state": RecordState.SUPERSEDED.value, "superseded_by_assertion_id": new_id,
                    "replaced_by_extractor": f"{statements.EXTRACTOR_ID}@{statements.EXTRACTOR_VERSION}"}
            updated = await self.db[ASSERTIONS].update_one(
                {**key, "assertion_id": old["assertion_id"], "state": RecordState.ACTIVE.value,
                 "review_state": {"$in": [None, ReviewState.UNREVIEWED.value]}},
                {"$set": {**gone, "updated_at": now}},
            )
            if updated.modified_count:
                out["read_again"] += 1
                await self.store._revise(
                    key, "assertion", old["assertion_id"],
                    await self.store._next_revision(key, "assertion", old["assertion_id"]), "superseded_by_newer_rules",
                    actor_id=actor_id, origin=Origin.RULE.value,
                    reason=f"The letter was read again by version {statements.EXTRACTOR_VERSION} of the rules",
                    before={"state": RecordState.ACTIVE.value}, after=gone,
                )
        for old in earlier:
            new_id = replaced.get(old["assertion_id"])
            change = ({"state": RecordState.SUPERSEDED.value, "superseded_by_assertion_id": new_id} if new_id
                      else {"state": RecordState.STALE.value})
            updated = await self.db[ASSERTIONS].update_one(
                {**key, "assertion_id": old["assertion_id"], "state": RecordState.ACTIVE.value},
                {"$set": {**change, "updated_at": now}},
            )
            if updated.modified_count:
                out["made_stale"] += 0 if new_id else 1
                await self.store._revise(
                    key, "assertion", old["assertion_id"],
                    await self.store._next_revision(key, "assertion", old["assertion_id"]),
                    "superseded_by_new_revision" if new_id else "source_revision_changed",
                    actor_id=actor_id, origin=Origin.RULE.value,
                    reason=f"Canonical revision {source['canonical_revision']} of the document was read",
                    before={"state": RecordState.ACTIVE.value}, after=change,
                )
        return out

    async def _resolve_references(self, key: Mapping[str, str], own_document_id: str,
                                  rows: Sequence[Dict[str, Any]]) -> None:
        """Name the letter a statement cites, when exactly one letter of the project has that number."""
        from ..contract_source import general_library_only
        from ..falkor_graph_service import normalize_letter_code

        wanted: Dict[str, List[Dict[str, Any]]] = {}
        for row in rows:
            for reference in row.get("references") or []:
                code = normalize_letter_code(str(reference.get("letter_no_raw") or ""))
                if code:
                    wanted.setdefault(code, []).append(reference)
        if not wanted:
            return
        scope = {"$or": [{"organization_id": key["organization_id"]}, {"organizationId": key["organization_id"]}],
                 "$and": [{"$or": [{"project_id": key["project_id"]}, {"projectId": key["project_id"]}]}],
                 "lifecycle_state": {"$ne": "deleted"}, "letterNoNormalized": {"$in": sorted(wanted)}}
        found: Dict[str, List[str]] = {}
        async for document in self.db.documents.find(general_library_only(scope), {"letterNoNormalized": 1}):
            found.setdefault(str(document.get("letterNoNormalized")), []).append(str(document["_id"]))
        for code, references in wanted.items():
            ids = [item for item in found.get(code, []) if item != str(own_document_id)]
            if len(ids) == 1:
                for reference in references:
                    reference["document_id"] = ids[0]

    # ------------------------------------------------------------------ #
    # Reading
    # ------------------------------------------------------------------ #
    async def list_statements(self, current_user: Any, *, org_id: str, project_id: str,
                              document_id: Optional[str] = None, review_state: Optional[str] = None,
                              include_replaced: bool = False, limit: int = 200, skip: int = 0) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_VIEW)
        query: Dict[str, Any] = dict(key)
        if document_id:
            query["citation.document_id"] = str(document_id)
        if review_state:
            query["review_state"] = review_state
        if not include_replaced:
            query["state"] = {"$in": [RecordState.ACTIVE.value, RecordState.STALE.value]}
        total = await self.db[ASSERTIONS].count_documents(query)
        cursor = self.db[ASSERTIONS].find(query).sort(
            [("citation.document_id", 1), ("citation.page_number", 1), ("citation.start", 1)]
        ).skip(max(0, skip)).limit(max(1, min(int(limit), 500)))
        items = [self._shown(row) async for row in cursor]
        return {"items": items, "total": total}

    @staticmethod
    def _shown(row: Mapping[str, Any]) -> Dict[str, Any]:
        out = _plain(dict(row))
        party = out.get("asserted_by") or {}
        # Said on every read, so a statement is never read as more than whose it is.
        out["reading"] = {
            "statement_of": party,
            "is_party_position": out.get("kind") == AssertionKind.POSITION.value,
            "checked_against_page": out.get("review_state") in _CHECKED,
            "note": "A review confirms the record matches the page. It does not make the statement true.",
        }
        return out

    async def _statement(self, key: Mapping[str, str], assertion_id: str) -> Dict[str, Any]:
        row = await self.db[ASSERTIONS].find_one({**key, "assertion_id": str(assertion_id)})
        if not row:
            raise RegisterNotFound("No such statement in this project")
        return row

    async def get_statement(self, current_user: Any, *, org_id: str, project_id: str, assertion_id: str,
                            selection: Any) -> Dict[str, Any]:
        """One statement, with the words it cites read from the page when the caller may view the letter."""
        from ..canonical_evidence_service import EVIDENCE_PUBLISHED, get_document_canonical_evidence

        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_VIEW)
        row = await self._statement(key, assertion_id)
        out = self._shown(row)
        citation = row.get("citation") or {}
        out["source"] = {"quote": None, "current": False, "reason": None}
        evidence = await get_document_canonical_evidence(
            self.db, str(citation.get("document_id")), current_user=current_user, selection=selection,
            policy=self.policy_service,
        )
        if evidence.status != EVIDENCE_PUBLISHED:
            out["source"]["reason"] = "The page text of the document is not available"
        elif int(evidence.canonical_revision or 0) != int(citation.get("canonical_revision") or 0):
            out["source"]["reason"] = "The document has been read again since; this statement cites an earlier revision"
        else:
            quote = (evidence.text or "")[int(citation.get("start") or 0):int(citation.get("end") or 0)]
            if statements._sha(quote) == citation.get("quote_sha256"):
                out["source"] = {"quote": quote, "current": True, "reason": None}
            else:
                out["source"]["reason"] = "The words at the cited place have changed"
        return out

    # ------------------------------------------------------------------ #
    # Review, verification, rejection, correction
    # ------------------------------------------------------------------ #
    async def review(self, current_user: Any, *, org_id: str, project_id: str, assertion_id: str,
                     note: Optional[str] = None) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_EDIT)
        await self._reviewable(key, assertion_id)
        row = await self.store.record_review(key, collection=ASSERTIONS, id_field="assertion_id",
                                             record_id=str(assertion_id), kind="assertion",
                                             actor_id=_actor(current_user), note=note)
        return self._shown(row)

    async def verify(self, current_user: Any, *, org_id: str, project_id: str, assertion_id: str,
                     note: Optional[str] = None) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_VERIFY)
        await self._reviewable(key, assertion_id)
        row = await self.store.record_review(key, collection=ASSERTIONS, id_field="assertion_id",
                                             record_id=str(assertion_id), kind="assertion",
                                             actor_id=_actor(current_user), verify=True, note=note)
        return self._shown(row)

    async def _reviewable(self, key: Mapping[str, str], assertion_id: str) -> Dict[str, Any]:
        row = await self._statement(key, assertion_id)
        if row.get("state") != RecordState.ACTIVE.value:
            raise RegisterConflict("This statement was replaced or its source changed; review the current one")
        return row

    async def reject(self, current_user: Any, *, org_id: str, project_id: str, assertion_id: str,
                     reason: str) -> Dict[str, Any]:
        """Record that the statement was not read correctly from the page. The record is kept."""
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_EDIT)
        row = await self._reviewable(key, assertion_id)
        if row.get("review_state") == ReviewState.REJECTED.value:
            raise RegisterConflict("The statement is already rejected")
        actor, now = _actor(current_user), _now()
        change = {"review_state": ReviewState.REJECTED.value, "reviewed_by": actor, "reviewed_at": now,
                  "verified_by": None, "verified_at": None}
        updated = await self.db[ASSERTIONS].update_one(
            {**key, "assertion_id": row["assertion_id"], "review_state": row.get("review_state"),
             "state": RecordState.ACTIVE.value},
            {"$set": {**change, "updated_at": now}},
        )
        if not updated.modified_count:
            raise RegisterConflict("The statement changed while it was being rejected; read it again")
        await self.store._revise(key, "assertion", row["assertion_id"],
                                 await self.store._next_revision(key, "assertion", row["assertion_id"]), "rejected",
                                 actor_id=actor, origin=Origin.PERSON.value, reason=reason,
                                 before={"review_state": row.get("review_state")}, after=change)
        return self._shown(await self._statement(key, row["assertion_id"]))

    async def correct(self, current_user: Any, *, org_id: str, project_id: str, assertion_id: str,
                      changes: Mapping[str, Any], reason: str) -> Dict[str, Any]:
        """Replace how a statement was read with a named person's reading, at the same place on the page."""
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_EDIT)
        old = await self._reviewable(key, assertion_id)
        wanted = {name: value for name, value in dict(changes).items() if value is not None}
        unknown = set(wanted) - _CORRECTABLE
        if unknown or not wanted:
            raise RegisterError("A correction changes the stance, type, dates, restatement or writing party of a statement")
        actor, now = _actor(current_user), _now()
        new = {name: value for name, value in old.items() if name not in {
            "_id", "review_state", "reviewed_by", "reviewed_at", "verified_by", "verified_at", "created_at",
            "updated_at", "superseded_by_assertion_id", "confidence"}}
        if "kind" in wanted:
            if wanted["kind"] != AssertionKind.POSITION.value:
                raise RegisterError(
                    "A correction can mark a statement as a party's position. It cannot make a statement a record"
                )
            new["kind"] = AssertionKind.POSITION.value
        if "stance" in wanted:
            if wanted["stance"] not in {item.value for item in Stance}:
                raise RegisterError("Unknown stance")
            new["stance"] = wanted["stance"]
        if new["kind"] == AssertionKind.POSITION.value and not new.get("stance"):
            raise RegisterError("A party's position is recorded with its stance")
        if "event_type" in wanted:
            new["event_type"] = str(wanted["event_type"])[:80]
        if "dates" in wanted:
            new["dates"] = [dict(item) for item in wanted["dates"]]
        if "proposition" in wanted:
            new["proposition"] = " ".join(str(wanted["proposition"]).split())[:300]
            if not new["proposition"]:
                raise RegisterError("The restatement cannot be empty")
        flags = set(old.get("review_flags") or [])
        if "party_key" in wanted:
            party = await self.db[PARTY_ROLES].find_one({**key, "party_key": str(wanted["party_key"])})
            if not party:
                raise RegisterError("The writing party is chosen from the project's party role map")
            new["asserted_by"] = {"party_role": party.get("party_role"), "party_label": party.get("party_label"),
                                  "party_key": party.get("party_key")}
            flags -= set(_PARTY_FLAGS)
            if party.get("party_role") == PartyRole.UNIDENTIFIED.value:
                flags.add("unidentified_party")
        flags.discard("low_confidence")
        new.update({
            "assertion_id": identifiers.new_uuid(),
            "origin": Origin.PERSON.value,
            "extraction": {"method": "manual", "extractor_id": "correction", "corrects_assertion_id": old["assertion_id"]},
            "review_flags": sorted(flags),
            # The person who corrected it has read it against the page; a second person verifies.
            "review_state": ReviewState.REVIEWED.value, "reviewed_by": actor, "reviewed_at": now,
            "state": RecordState.ACTIVE.value, "created_at": now, "updated_at": now,
        })
        assert_storable(new)
        taken = await self.db[ASSERTIONS].update_one(
            {**key, "assertion_id": old["assertion_id"], "state": RecordState.ACTIVE.value},
            {"$set": {"state": RecordState.SUPERSEDED.value, "superseded_by_assertion_id": new["assertion_id"],
                      "updated_at": now}},
        )
        if not taken.modified_count:
            raise RegisterConflict("The statement changed while it was being corrected; read it again")
        await self.db[ASSERTIONS].insert_one(dict(new))
        await self.store._revise(key, "assertion", old["assertion_id"],
                                 await self.store._next_revision(key, "assertion", old["assertion_id"]), "corrected",
                                 actor_id=actor, origin=Origin.PERSON.value, reason=reason,
                                 before={"state": RecordState.ACTIVE.value},
                                 after={"state": RecordState.SUPERSEDED.value,
                                        "superseded_by_assertion_id": new["assertion_id"]})
        await self.store._revise(key, "assertion", new["assertion_id"], 1, "recorded_as_correction", actor_id=actor,
                                 origin=Origin.PERSON.value, reason=reason, after=new)
        return self._shown(new)

    # ------------------------------------------------------------------ #
    # Party role map
    # ------------------------------------------------------------------ #
    async def list_party_roles(self, current_user: Any, *, org_id: str, project_id: str) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_VIEW)
        rows = await self._party_roles(key)
        return {"items": _plain(rows), "total": len(rows),
                "note": "The role under the Contract. It is not the party this organisation represents."}

    async def propose_party_roles(self, current_user: Any, *, org_id: str, project_id: str) -> Dict[str, Any]:
        """List the senders and recipients of the project's letters as entries with no role yet.

        The system proposes the names only. The role is set by a person: it is
        never read from a name, a designation or the kind of upload.
        """
        from ..contract_source import general_library_only

        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_CREATE)
        known: set = set()
        for row in await self._party_roles(key):
            known.update(statements.normalise_party(name)
                         for name in [row.get("party_key"), row.get("party_label"), *(row.get("aliases") or [])] if name)
        scope = {"$or": [{"organization_id": key["organization_id"]}, {"organizationId": key["organization_id"]}],
                 "$and": [{"$or": [{"project_id": key["project_id"]}, {"projectId": key["project_id"]}]}],
                 "lifecycle_state": {"$ne": "deleted"}}
        names: Dict[str, str] = {}
        async for document in self.db.documents.find(general_library_only(scope), {"from": 1, "to": 1}).limit(20000):
            for label in (document.get("from"), document.get("to")):
                normal = statements.normalise_party(label)
                if normal and normal not in known:
                    names.setdefault(normal, str(label).strip()[:300])
        added, now = 0, _now()
        for normal, label in sorted(names.items()):
            row = {**key, "party_key": _SLUG.sub("-", normal).strip("-")[:200], "party_label": label,
                   "party_role": PartyRole.UNIDENTIFIED.value, "aliases": [label], "origin": Origin.RULE.value,
                   "review_state": ReviewState.UNREVIEWED.value, "created_at": now, "updated_at": now}
            result = await self.db[PARTY_ROLES].update_one(
                {**key, "party_key": row["party_key"]}, {"$setOnInsert": row}, upsert=True
            )
            if result.upserted_id is not None:
                added += 1
                await self.store._revise(key, "party_role", row["party_key"], 1, "proposed",
                                         actor_id=_actor(current_user), origin=Origin.RULE.value, after=row)
        return {"proposed": added, "total": len(await self._party_roles(key))}

    async def statements_follow(self, key: Mapping[str, str], slug: str, names: Iterable[str], party_role: str,
                                label: str, now: datetime) -> Tuple[int, int]:
        """Make the statements of a party follow its record: ``(updated, flagged)``.

        Statements nobody has checked yet take the party and its role. Checked
        ones, and ones a person wrote, are left as read and flagged. ``names``
        are the normalised names the party answers to.
        """
        # Statements nobody has checked yet follow the map. Checked ones are left as read and flagged.
        normal = sorted(set(names))
        party = {"party_role": party_role, "party_label": label, "party_key": slug}
        followed = flagged = 0
        async for row in self.db[ASSERTIONS].find({**key, "state": RecordState.ACTIVE.value}):
            holder = row.get("asserted_by") or {}
            if holder.get("party_key") != slug and statements.normalise_party(holder.get("party_label")) not in normal:
                continue
            if holder.get("party_role") == party_role and holder.get("party_key") == slug:
                continue
            if row.get("review_state") in _CHECKED or row.get("origin") == Origin.PERSON.value:
                flagged += (await self.db[ASSERTIONS].update_one(
                    {**key, "assertion_id": row["assertion_id"]},
                    {"$addToSet": {"review_flags": "party_role_changed"}, "$set": {"updated_at": now}},
                )).modified_count
                continue
            flags = sorted((set(row.get("review_flags") or []) - set(_PARTY_FLAGS))
                           | ({"unidentified_party"} if party_role == PartyRole.UNIDENTIFIED.value else set()))
            followed += (await self.db[ASSERTIONS].update_one(
                {**key, "assertion_id": row["assertion_id"], "review_state": ReviewState.UNREVIEWED.value},
                {"$set": {"asserted_by": party, "review_flags": flags, "updated_at": now}},
            )).modified_count
        return followed, flagged

    async def set_party_role(self, current_user: Any, *, org_id: str, project_id: str, party_key: str,
                             party_label: str, party_role: str, aliases: Sequence[str], reason: str) -> Dict[str, Any]:
        """Record who a named party is under the Contract. Audited; earlier values stay in the history."""
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_ADMIN)
        if party_role not in {item.value for item in PartyRole}:
            raise RegisterError("Unknown role")
        slug = _SLUG.sub("-", str(party_key).lower()).strip("-")[:200]
        label = " ".join(str(party_label).split())[:300]
        if not slug or not label:
            raise RegisterError("A party needs a key and a name")
        names = sorted({" ".join(str(alias).split())[:300] for alias in [label, *aliases] if str(alias).strip()})
        mine = {statements.normalise_party(name) for name in [slug, *names]} - {""}
        for other in await self._party_roles(key):
            if other.get("party_key") == slug:
                continue
            theirs = {statements.normalise_party(name)
                      for name in [other.get("party_key"), other.get("party_label"), other.get("short_name"),
                                   other.get("abbreviation"), *(other.get("aliases") or [])] if name}
            if mine & theirs:
                raise RegisterConflict(f"'{other.get('party_label')}' already answers to one of these names")
        actor, now = _actor(current_user), _now()
        before = await self.db[PARTY_ROLES].find_one({**key, "party_key": slug})
        change = {"party_label": label, "party_role": party_role, "aliases": names,
                  "review_state": ReviewState.REVIEWED.value, "reviewed_by": actor, "reviewed_at": now, "updated_at": now}
        await self.db[PARTY_ROLES].update_one(
            {**key, "party_key": slug},
            {"$set": change, "$setOnInsert": {**key, "party_key": slug, "origin": Origin.PERSON.value, "created_at": now}},
            upsert=True,
        )
        followed, flagged = await self.statements_follow(key, slug, mine, party_role, label, now)
        await self.store._revise(
            key, "party_role", slug, await self.store._next_revision(key, "party_role", slug),
            "role_set", actor_id=actor, origin=Origin.PERSON.value, reason=reason, before=before,
            after={**change, "unreviewed_statements_updated": followed, "checked_statements_flagged": flagged},
        )
        row = await self.db[PARTY_ROLES].find_one({**key, "party_key": slug})
        return {**_plain(row), "unreviewed_statements_updated": followed, "checked_statements_flagged": flagged}

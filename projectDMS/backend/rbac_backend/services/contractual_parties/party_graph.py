"""The project's contractual parties in the graph (correspondence layer).

A copy of the records in MongoDB, made after they change. What it writes:

* a ``Party`` node for each registered party of one project of one
  organisation. Its key holds the organisation and the project, so the same
  company in another project is another node with its own role;
* a ``PartyRepresentative`` node for each named person, joined to the party by
  ``ACTS_FOR``, which carries the designation and the authority recorded;
* ``SENT_BY`` and ``ADDRESSED_TO`` from a letter to a party, only where the
  name on the letter is a registered name of exactly one party or a person
  confirmed it. The edge belongs to the document that states it and carries
  the text as written on that letter.

What it never writes: a user account, an account's role, or the represented
party of the organisation using ContraClaim. Those are not properties of a
contractual party and have no node or property here. A role on a node is the
party's role under the Contract; it says nothing about whether anything the
party wrote is correct.

Off unless ``CONTRACTUAL_PARTY_GRAPH`` is set. A failure is logged and
reported as a word, never raised.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..graph_layers import LAYER_PROPERTY, GraphLayer, assert_layer_write
from ..event_register.store import PARTY_ROLES
from . import matching

logger = logging.getLogger(__name__)

__all__ = ["PartyGraphService", "FORBIDDEN_PROPERTIES", "party_key", "plan_documents", "plan_parties", "representative_key"]

_LAYER = GraphLayer.CORRESPONDENCE
Statement = Tuple[str, Dict[str, Any]]
_EDGES = {"sender": "SENT_BY", "recipient": "ADDRESSED_TO"}
_RESOLVED = {"matched", "confirmed"}

#: Never a property of a party, a representative or their edges.
FORBIDDEN_PROPERTIES = frozenset({
    "user_id", "account_id", "rbac_role", "role_key", "represented_party", "is_represented_party", "acting_as",
    "established", "is_fact", "is_true", "standing",
})


def _scope(organization_id: Any, project_id: Any) -> str:
    return f"{organization_id}:{project_id}"


def party_key(organization_id: Any, project_id: Any, key: Any) -> str:
    return f"{_scope(organization_id, project_id)}:party:{key}"


def representative_key(organization_id: Any, project_id: Any, key: Any, representative_id: Any) -> str:
    return f"{_scope(organization_id, project_id)}:party:{key}:representative:{representative_id}"


def _day(value: Any) -> Optional[str]:
    return str(value)[:10] if value else None


def plan_parties(parties: Sequence[Mapping[str, Any]], *, organization_id: str, project_id: str) -> List[Statement]:
    """Statements that make the project's Party and PartyRepresentative nodes equal to the records."""
    scope = _scope(organization_id, project_id)
    statements: List[Statement] = []
    party_keys: List[str] = []
    person_keys: List[str] = []
    for row in parties:
        if row.get("merged_into_party_key"):
            continue
        own = party_key(organization_id, project_id, row.get("party_key"))
        party_keys.append(own)
        appointments = [item for item in row.get("appointments") or [] if item.get("active") is not False]
        statements.append((
            "MERGE (p:Party {key: $key}) SET p = $props",
            {"key": own, "props": {
                "key": own, LAYER_PROPERTY: _LAYER.value, "scope": scope,
                "organization_id": str(organization_id), "project_id": str(project_id),
                "party_key": str(row.get("party_key")), "name": row.get("party_label"),
                "short_name": row.get("short_name"), "abbreviation": row.get("abbreviation"),
                "names": matching.names_of(row),
                # The role under the Contract of this project, as a person recorded it.
                "contractual_role": str(row.get("party_role") or "unidentified"),
                "appointed_roles": [str(item.get("role")) for item in appointments],
                "appointments": [f"{item.get('role')}|{_day(item.get('effective_from')) or ''}|{_day(item.get('effective_to')) or ''}"
                                 for item in appointments],
                "active": matching.is_active(row),
                "review_state": row.get("review_state") or "unreviewed",
            }},
        ))
        for person in row.get("representatives") or []:
            pkey = representative_key(organization_id, project_id, row.get("party_key"), person.get("representative_id"))
            person_keys.append(pkey)
            statements.append((
                "MERGE (r:PartyRepresentative {key: $key}) SET r = $props",
                {"key": pkey, "props": {
                    "key": pkey, LAYER_PROPERTY: _LAYER.value, "scope": scope,
                    "organization_id": str(organization_id), "project_id": str(project_id),
                    "name": person.get("name"), "designation": person.get("designation"),
                    "active": person.get("active") is not False,
                }},
            ))
            statements.append((
                "MATCH (r:PartyRepresentative {key: $key}) MATCH (p:Party {key: $party}) "
                "MERGE (r)-[a:ACTS_FOR]->(p) SET a = $props",
                {"key": pkey, "party": own, "props": {
                    LAYER_PROPERTY: _LAYER.value, "designation": person.get("designation"),
                    # What was delegated, in the words recorded. Not a reading of whether an act was within it.
                    "delegated_authority": person.get("authority"),
                    "effective_from": _day(person.get("effective_from")), "effective_to": _day(person.get("effective_to")),
                    "document_ids": [str(item) for item in person.get("document_ids") or []],
                }},
            ))
    # Whatever this project no longer registers goes, with its edges. Only nodes of this project are matched.
    statements.append((
        "MATCH (r:PartyRepresentative) WHERE r.scope = $scope AND NOT r.key IN $keys DETACH DELETE r",
        {"scope": scope, "keys": person_keys},
    ))
    statements.append((
        "MATCH (p:Party) WHERE p.scope = $scope AND NOT p.key IN $keys DETACH DELETE p",
        {"scope": scope, "keys": party_keys},
    ))
    return statements


def plan_documents(documents: Sequence[Mapping[str, Any]], *, organization_id: str, project_id: str) -> List[Statement]:
    """Statements that make each letter's sender and recipient edges equal to its stored identification."""
    statements: List[Statement] = []
    for document in documents:
        owner = str(document.get("_id"))
        for edge in _EDGES.values():
            statements.append((
                f"MATCH (:Letter)-[e:{edge}]->(:Party) WHERE e.owner_document_id = $owner DELETE e", {"owner": owner},
            ))
        code = document.get("letterNoNormalized")
        if not code:
            continue
        held = document.get("party_identification") or {}
        for side, edge in _EDGES.items():
            found = held.get(side) or {}
            if found.get("state") not in _RESOLVED or not found.get("party_key"):
                continue
            statements.append((
                f"MATCH (l:Letter {{normCode: $code}}) MATCH (p:Party {{key: $party}}) "
                f"MERGE (l)-[e:{edge} {{owner_document_id: $owner}}]->(p) SET e = $props",
                {"code": code, "party": party_key(organization_id, project_id, found.get("party_key")), "owner": owner,
                 "props": {
                     LAYER_PROPERTY: _LAYER.value, "owner_document_id": owner,
                     "organization_id": str(organization_id), "project_id": str(project_id),
                     # The text on the letter, kept beside the party it resolves to.
                     "as_written": found.get("original"),
                     "role_on_letter_date": found.get("party_role"),
                     "decided_by": found.get("decided_by") or "rule", "method": found.get("method"),
                 }},
            ))
    return statements


def _allowed(settings: Optional[Any]) -> bool:
    if settings is None:
        from ...core.config import settings as live

        settings = live
    return bool(getattr(settings, "CONTRACTUAL_PARTY_GRAPH", False))


class PartyGraphService:
    """Makes the party nodes and letter edges of one project equal to the records. Never raises."""

    def __init__(self, db: Any, falkor: Any = None, settings: Optional[Any] = None) -> None:
        self.db = db
        self._falkor = falkor
        self._settings = settings

    def _graph(self) -> Any:
        if self._falkor is None:
            from ..falkor_graph_service import FalkorGraphService

            self._falkor = FalkorGraphService()
        return self._falkor

    async def plan(self, organization_id: str, project_id: str,
                   document_ids: Optional[Sequence[Any]] = None) -> List[Statement]:
        key = {"organization_id": str(organization_id), "project_id": str(project_id)}
        parties = [row async for row in self.db[PARTY_ROLES].find(key)]
        scope = {"$or": [{"organization_id": key["organization_id"]}, {"organizationId": key["organization_id"]}],
                 "$and": [{"$or": [{"project_id": key["project_id"]}, {"projectId": key["project_id"]}]}]}
        query: Dict[str, Any] = {**scope, "party_identification": {"$exists": True}}
        if document_ids is not None:
            query["_id"] = {"$in": list(document_ids)}
        documents = [row async for row in self.db.documents.find(
            query, {"letterNoNormalized": 1, "party_identification": 1, "lifecycle_state": 1})]
        for row in documents:
            if row.get("lifecycle_state") == "deleted":
                row["party_identification"] = {}
        return plan_parties(parties, **key) + plan_documents(documents, **key)

    async def reconcile(self, organization_id: str, project_id: str, document_ids: Optional[Sequence[Any]] = None) -> str:
        """``published``, ``disabled`` or ``failed``."""
        try:
            if not _allowed(self._settings) or not getattr(self._graph(), "enabled", False):
                return "disabled"
            statements = await self.plan(organization_id, project_id, document_ids)
            for cypher, params in statements:
                assert_layer_write(cypher, _LAYER)
                leaked = FORBIDDEN_PROPERTIES & set((params.get("props") or {}).keys())
                if leaked:
                    raise ValueError(f"A contractual party does not carry {sorted(leaked)}")
            await asyncio.to_thread(self._run, statements)
            return "published"
        except Exception as exc:  # noqa: BLE001 - the records are the truth; the graph is a copy
            logger.warning("contractual parties of %s:%s not published to the graph: %s", organization_id, project_id, exc)
            return "failed"

    def _run(self, statements: Sequence[Statement]) -> None:
        graph = self._graph()
        for cypher, params in statements:
            graph._execute(cypher, params, layer=_LAYER)

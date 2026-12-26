"""The authority graph: what the contract provides, as people have authorised it.

This is the last step of Contract Upload. Extraction, structure review, clause
correction and verification all happen in MongoDB; only what a person has
authorised is published here, and it is taken back when the authorisation is.

What is published, per contract document:

* ``(:Contract:Authorised)`` and ``(:ContractDocument:Authorised)``;
* one ``(:Clause:Authorised)`` per authorised clause (not per stored part), with
  its number, title, section, pages and who authorised it - **not its wording**.
  The wording stays in the clause record, which is what drafting reads, so a
  correction can never leave an old text standing in the graph;
* one ``(:SpecialConditionItem:Authorised)`` per Special Conditions item a
  person has verified, linked ``(clause)-[:MODIFIED_BY {effect}]->(item)`` to
  each authorised General Conditions clause it names, and ``SUPERSEDED_BY`` as
  well where the verified effect replaces or deletes the clause;
* the project's approved order of priority as ``(:PrecedenceEntry:Authorised)``
  nodes joined highest-first by ``PREVAILS_OVER``.

Every node carries ``Authorised`` as a second label and ``graph_layer =
contract_authority``. Readers of the authority graph match ``:Authorised``;
the nodes the search expansion writes at ingest (``ContractGraphService``) do
not carry it and are topology, not authority.

``reconcile_document`` is the only writer. It reads the records as they stand
now and makes the graph equal to them: stale nodes of that document are
removed, current ones written. It is called after a document is authorised and
after any correction or review of a clause or item, so the graph follows the
records instead of the extraction run.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..graph_layers import LAYER_PROPERTY, GraphLayer, assert_layer_write

logger = logging.getLogger(__name__)

__all__ = ["AuthorityGraphService", "AuthorityGraph", "build_authority_graph", "reconcile_after_change"]

CLAUSES = "contract_clauses"
STRUCTURES = "contract_document_structures"
MODIFICATIONS = "contract_clause_modifications"

GENERAL_CONDITIONS = "general_conditions"
#: Verified effects that take the place of the whole General Conditions clause.
SUPERSEDING_EFFECTS = frozenset({"substitutes", "deletes"})

_LAYER = GraphLayer.CONTRACT_AUTHORITY
Statement = Tuple[str, Dict[str, Any]]


def _scope_key(org_id: str, project_id: str) -> str:
    return f"{org_id}:{project_id}"


def contract_key(org_id: str, project_id: str, contract_id: str) -> str:
    return f"{_scope_key(org_id, project_id)}:contract:{contract_id}"


def document_key(org_id: str, project_id: str, document_id: str) -> str:
    return f"{_scope_key(org_id, project_id)}:document:{document_id}"


def clause_key(org_id: str, project_id: str, document_id: str, section: Optional[str],
               part: Optional[str], clause_no: str) -> str:
    """Identity of one clause: tenant, document, the conditions it belongs to, number.

    The organisation and project are part of it, so two tenants' "Clause 20.1"
    can never be the same node.
    """
    return f"{_scope_key(org_id, project_id)}:clause:{document_id}:{section or 'unsectioned'}:{part or '-'}:{clause_no}"


def item_key(org_id: str, project_id: str, modification_id: str) -> str:
    return f"{_scope_key(org_id, project_id)}:item:{modification_id}"


def precedence_key(org_id: str, project_id: str, contract_id: str, label: str) -> str:
    return f"{_scope_key(org_id, project_id)}:precedence:{contract_id}:{label}"


def _iso(value: Any) -> Optional[str]:
    return value.isoformat() if hasattr(value, "isoformat") else (str(value) if value else None)


def _publishable(row: Dict[str, Any]) -> bool:
    """A clause record a person has authorised and nothing has since withdrawn."""
    return bool(
        row.get("is_authorised_for_ai")
        and row.get("is_current", True)
        and not row.get("excluded_from_ai")
        and not row.get("withheld_from_ai")
        and not row.get("correction_pending_review")
        and not row.get("correction_required")
        and not row.get("is_superseded")
        and row.get("clause_no")
        and row.get("chunk_type") != "table"
    )


class AuthorityGraph:
    """The graph one document should have: nodes by label and key, and edges."""

    def __init__(self) -> None:
        self.nodes: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.edges: List[Tuple[str, str, str, Dict[str, Any]]] = []

    def add_node(self, label: str, key: str, props: Dict[str, Any]) -> None:
        self.nodes.setdefault((label, key), props)

    def add_edge(self, from_key: str, rel: str, to_key: str, props: Optional[Dict[str, Any]] = None) -> None:
        edge = (from_key, rel, to_key, dict(props or {}))
        if edge not in self.edges:
            self.edges.append(edge)

    def keys(self, label: str) -> List[str]:
        return [key for (node_label, key) in self.nodes if node_label == label]

    def has_edge(self, rel: str, from_key: Optional[str] = None, to_key: Optional[str] = None) -> bool:
        return any(
            edge_rel == rel and (from_key is None or a == from_key) and (to_key is None or b == to_key)
            for a, edge_rel, b, _ in self.edges
        )


def build_authority_graph(
    document: Dict[str, Any],
    clause_rows: Sequence[Dict[str, Any]],
    verified_items: Sequence[Dict[str, Any]] = (),
) -> AuthorityGraph:
    """The authority graph of one document, from its records. Pure.

    ``clause_rows`` may hold any rows of the document; only publishable ones
    become nodes. ``verified_items`` are Special Conditions items of the
    document's confirmed structure; only verified ones become nodes.
    """
    graph = AuthorityGraph()
    org_id = str(document.get("org_id") or "")
    project_id = str(document.get("project_id") or "")
    document_id = str(document.get("document_id") or "")
    if not (org_id and project_id and document_id):
        return graph
    rows = [row for row in clause_rows if _publishable(row)]
    items = [item for item in verified_items if item.get("verified") and item.get("modification_id")]
    if not rows and not items:
        return graph

    contract_id = str(document.get("contract_id") or document_id)
    tenant = {"organization_id": org_id, "project_id": project_id}
    c_key = contract_key(org_id, project_id, contract_id)
    d_key = document_key(org_id, project_id, document_id)
    graph.add_node("Contract", c_key, {**tenant, "contract_id": contract_id})
    graph.add_node("ContractDocument", d_key, {
        **tenant, "contract_id": contract_id, "document_id": document_id,
        "title": document.get("document_title"),
    })
    graph.add_edge(c_key, "HAS_DOCUMENT", d_key)

    by_number: Dict[Tuple[Optional[str], Optional[str], str], str] = {}
    for row in sorted(rows, key=lambda r: (int(r.get("chunk_part") or 0), str(r.get("clause_uid") or ""))):
        section = row.get("contract_section")
        part = row.get("special_conditions_part")
        number = str(row["clause_no"])
        key = clause_key(org_id, project_id, document_id, section, part, number)
        existing = graph.nodes.get(("Clause", key))
        if existing is not None:
            existing["clause_uids"].append(str(row.get("clause_uid")))
            existing["page_end"] = row.get("page_end") or existing.get("page_end")
            continue
        by_number[(section, part, number)] = key
        graph.add_node("Clause", key, {
            **tenant,
            "contract_id": contract_id,
            "document_id": document_id,
            "authority_document_id": document_id,
            "clause_no": number,
            "title": row.get("clause_title"),
            "contract_section": section,
            "special_conditions_part": part,
            "document_type": row.get("document_type"),
            "page_start": row.get("page_start"),
            "page_end": row.get("page_end"),
            "clause_uids": [str(row.get("clause_uid"))],
            "authority_state": "authorised",
            "authorisation_basis": row.get("authorisation_basis"),
            "authorised_at": _iso(row.get("authorised_at") or row.get("verified_at")),
            "record_revision": row.get("record_revision"),
        })
        graph.add_edge(d_key, "HAS_CLAUSE", key)

    for (section, part, number), key in by_number.items():
        row_parent = next(
            (r.get("parent_clause_no") for r in rows
             if str(r.get("clause_no")) == number and r.get("contract_section") == section
             and r.get("special_conditions_part") == part and r.get("parent_clause_no")),
            None,
        )
        parent_key = by_number.get((section, part, str(row_parent))) if row_parent else None
        if parent_key and parent_key != key:
            graph.add_edge(parent_key, "HAS_SUBCLAUSE", key)

    for item in items:
        key = item_key(org_id, project_id, str(item["modification_id"]))
        graph.add_node("SpecialConditionItem", key, {
            **tenant,
            "contract_id": contract_id,
            "document_id": document_id,
            "authority_document_id": document_id,
            "modification_id": str(item["modification_id"]),
            "item_no": str(item.get("item_no") or ""),
            "special_conditions_part": item.get("special_conditions_part"),
            "title": item.get("title"),
            "effect": item.get("effect"),
            "amendment_classification": item.get("amendment_classification"),
            "base_clause_nos": _item_targets(item),
            "page_start": item.get("page_start"),
            "page_end": item.get("page_end"),
            "authority_state": "verified",
            "verified_at": _iso(item.get("verified_at")),
            "record_revision": item.get("record_revision"),
        })
        graph.add_edge(d_key, "HAS_ITEM", key)
    return graph


def _item_targets(item: Dict[str, Any]) -> List[str]:
    """The General Conditions clause numbers a verified item names, in order."""
    numbers: List[str] = []
    for target in item.get("targets") or []:
        numbers.append(str(target.get("base_clause_no") or ""))
    if item.get("base_clause_no"):
        numbers.insert(0, str(item["base_clause_no"]))
    for further in item.get("further_effects") or []:
        numbers.append(str(further.get("base_clause_no") or ""))
    return [n for n in dict.fromkeys(numbers) if n]


def _node_statement(label: str, key: str, props: Dict[str, Any]) -> Statement:
    return (
        f"MERGE (n:{label}:Authorised {{key: $key}}) SET n = $props",
        {"key": key, "props": {**props, "key": key, LAYER_PROPERTY: _LAYER.value}},
    )


def _edge_statement(from_key: str, rel: str, to_key: str, props: Dict[str, Any]) -> Statement:
    return (
        "MATCH (a:Authorised {key: $from}) MATCH (b:Authorised {key: $to}) "
        f"MERGE (a)-[r:{rel}]->(b) SET r = $props",
        {"from": from_key, "to": to_key, "props": {**props, LAYER_PROPERTY: _LAYER.value}},
    )


class AuthorityGraphService:
    """Makes the authority graph equal to the authorised records. Never raises."""

    def __init__(self, db: Any, falkor: Any = None) -> None:
        self.db = db
        self._falkor = falkor

    def _graph(self) -> Any:
        if self._falkor is None:
            from ..falkor_graph_service import FalkorGraphService

            self._falkor = FalkorGraphService()
        return self._falkor

    @property
    def enabled(self) -> bool:
        try:
            return bool(getattr(self._graph(), "enabled", False))
        except Exception:  # configuration unreadable: treated as off
            return False

    # ------------------------------------------------------------------ #
    async def reconcile_document(self, document_id: str) -> str:
        """Publish what is authorised for this document and remove what is not.

        Returns the outcome as a word for the caller to record: ``published``,
        ``withdrawn`` (nothing is authorised, or the document may not publish),
        ``disabled`` or ``failed``. A failure is logged and reported, never
        raised: the records in MongoDB are the authority and stay as written.
        """
        if not self.enabled:
            return "disabled"
        document_id = str(document_id)
        try:
            statements, published, scope = await self._plan(document_id)
            for cypher, _ in statements:
                assert_layer_write(cypher, _LAYER)
            await asyncio.to_thread(self._run, statements)
            if scope is not None:
                await self._reconcile_links(*scope)
            return "published" if published else "withdrawn"
        except Exception as exc:
            logger.warning("authority graph not reconciled for %s: %s", document_id, exc)
            return "failed"

    async def reconcile_documents(self, document_ids: Sequence[str]) -> Dict[str, str]:
        return {
            str(document_id): await self.reconcile_document(str(document_id))
            for document_id in dict.fromkeys(str(d) for d in document_ids if d)
        }

    # ------------------------------------------------------------------ #
    async def _plan(self, document_id: str) -> Tuple[List[Statement], bool, Optional[Tuple[str, str]]]:
        from ..publication_policy import blocked_document_ids

        rows = [row async for row in self.db[CLAUSES].find({"document_id": document_id})]
        graph = AuthorityGraph()
        scope: Optional[Tuple[str, str]] = None
        if rows and not await blocked_document_ids(self.db, [document_id]):
            first = rows[0]
            structure = await self.db[STRUCTURES].find_one({"document_id": document_id})
            items: List[Dict[str, Any]] = []
            if structure and structure.get("status") == "confirmed":
                items = [
                    item async for item in self.db[MODIFICATIONS].find(
                        {"document_id": document_id, "verified": True}
                    )
                ]
            graph = build_authority_graph(
                {
                    "org_id": first.get("org_id"),
                    "project_id": first.get("project_id"),
                    "contract_id": first.get("contract_id"),
                    "document_id": document_id,
                    "document_title": first.get("document_title"),
                },
                rows,
                items,
            )
            scope = (str(first.get("org_id") or ""), str(first.get("project_id") or ""))
        elif rows:
            scope = (str(rows[0].get("org_id") or ""), str(rows[0].get("project_id") or ""))

        keep = graph.keys("Clause") + graph.keys("SpecialConditionItem")
        statements: List[Statement] = [
            # Everything this document published before and no longer should.
            (
                "MATCH (n:Authorised) WHERE n.authority_document_id = $document_id "
                "AND NOT (n.key IN $keep) DETACH DELETE n",
                {"document_id": document_id, "keep": keep},
            ),
        ]
        if not graph.nodes:
            statements.append((
                "MATCH (d:ContractDocument:Authorised) WHERE d.document_id = $document_id DETACH DELETE d",
                {"document_id": document_id},
            ))
            # A contract none of whose documents is published any more.
            statements.append((
                "MATCH (c:Contract:Authorised) WHERE NOT (c)-[:HAS_DOCUMENT]->(:ContractDocument) DETACH DELETE c",
                {},
            ))
        statements.extend(_node_statement(label, key, props) for (label, key), props in graph.nodes.items())
        statements.extend(_edge_statement(*edge) for edge in graph.edges)
        return statements, bool(keep), scope

    async def _reconcile_links(self, org_id: str, project_id: str) -> None:
        """Amendment links and the order of priority for one project.

        These join nodes of different documents (an item in the Special
        Conditions volume to a clause in the General Conditions volume), so
        they are rewritten for the project whenever one of its documents is.
        """
        if not (org_id and project_id):
            return
        statements: List[Statement] = [
            (
                "MATCH (c:Clause:Authorised)-[r:MODIFIED_BY|SUPERSEDED_BY]->(i:SpecialConditionItem:Authorised) "
                "WHERE i.organization_id = $org AND i.project_id = $project DELETE r",
                {"org": org_id, "project": project_id},
            ),
            (
                "MATCH (i:SpecialConditionItem:Authorised), (c:Clause:Authorised) "
                "WHERE i.organization_id = $org AND i.project_id = $project "
                "AND c.organization_id = $org AND c.project_id = $project "
                "AND c.contract_section = $general AND c.clause_no IN i.base_clause_nos "
                "MERGE (c)-[r:MODIFIED_BY]->(i) "
                "SET r.effect = i.effect, r.item_no = i.item_no, "
                "r.special_conditions_part = i.special_conditions_part, r.graph_layer = $layer",
                {"org": org_id, "project": project_id, "general": GENERAL_CONDITIONS, "layer": _LAYER.value},
            ),
            (
                "MATCH (i:SpecialConditionItem:Authorised), (c:Clause:Authorised) "
                "WHERE i.organization_id = $org AND i.project_id = $project "
                "AND c.organization_id = $org AND c.project_id = $project "
                "AND c.contract_section = $general AND c.clause_no IN i.base_clause_nos "
                "AND i.effect IN $superseding "
                "MERGE (c)-[r:SUPERSEDED_BY]->(i) SET r.effect = i.effect, r.graph_layer = $layer",
                {"org": org_id, "project": project_id, "general": GENERAL_CONDITIONS,
                 "superseding": sorted(SUPERSEDING_EFFECTS), "layer": _LAYER.value},
            ),
        ]
        statements.extend(await self._precedence_statements(org_id, project_id))
        for cypher, _ in statements:
            assert_layer_write(cypher, _LAYER)
        await asyncio.to_thread(self._run, statements)

    async def _precedence_statements(self, org_id: str, project_id: str) -> List[Statement]:
        """The approved order of priority, highest first. Nothing when none is approved."""
        from .precedence_governance import read_approved_precedence
        from .structure_service import profile_from_record

        statements: List[Statement] = [(
            "MATCH (p:PrecedenceEntry:Authorised) WHERE p.organization_id = $org AND p.project_id = $project "
            "DETACH DELETE p",
            {"org": org_id, "project": project_id},
        )]
        approved = await read_approved_precedence(self.db, org_id, project_id)
        if not approved.approved:
            return statements
        try:
            profile = profile_from_record(approved.record or {})
        except Exception:
            return statements
        contract_id = profile.contract_id or "primary"
        previous: Optional[str] = None
        for rank, entry in enumerate(profile.entries, start=1):
            key = precedence_key(org_id, project_id, contract_id, entry.label)
            statements.append(_node_statement("PrecedenceEntry", key, {
                "organization_id": org_id,
                "project_id": project_id,
                "contract_id": contract_id,
                "label": entry.label,
                "name": entry.name,
                "rank": rank,
                "document_classes": list(entry.document_classes),
                "source_reference": profile.source_reference,
                "authority_state": "approved",
            }))
            if previous:
                statements.append(_edge_statement(previous, "PREVAILS_OVER", key, {}))
            previous = key
        return statements

    def _run(self, statements: Sequence[Statement]) -> None:
        graph = self._graph()
        for cypher, params in statements:
            graph._execute(cypher, params, layer=_LAYER)


async def reconcile_after_change(
    db: Any,
    document_ids: Sequence[Any] = (),
    *,
    project: Optional[Tuple[Any, Any]] = None,
) -> str:
    """Bring the authority graph in step after records changed. Never raises.

    Called by the services that authorise, correct, review or withdraw clause
    records, verify Special Conditions items, or approve an order of priority.
    ``project`` (organisation, project) refreshes only the amendment links and
    the order of priority. Returns one word for the caller's own record.
    """
    try:
        service = AuthorityGraphService(db)
        if not service.enabled:
            return "disabled"
        outcomes = await service.reconcile_documents([d for d in document_ids if d])
        if project and project[0] and project[1] and not outcomes:
            await service._reconcile_links(str(project[0]), str(project[1]))
            return "published"
        if any(value == "failed" for value in outcomes.values()):
            return "failed"
        if any(value == "published" for value in outcomes.values()):
            return "published"
        return "withdrawn" if outcomes else "nothing_to_do"
    except Exception as exc:
        logger.warning("authority graph not reconciled: %s", exc)
        return "failed"

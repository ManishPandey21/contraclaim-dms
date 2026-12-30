"""The adjudication layer of the graph: decisions and the passages verified from them.

A third layer beside the contract authority and the correspondence layers
(``services/graph_layers.py``). It is published only from the records in
MongoDB, which stay the authority:

* a ``Decision`` node for a decision document whose source is verified and
  whose classification is not withdrawn, with its issuing authority, whether
  it is interim or final and binding, and its legal status after later
  decisions;
* a ``DecisionPassage`` node for each passage a second person has verified,
  with its kind, its standing and whether it may be relied on, exactly as
  ``decision_findings.standing`` computes them at that moment;
* ``FOUND_IN`` from a passage to its decision, ``AFFECTED_BY`` from a decision
  to the later decision that stayed, modified, challenged, superseded or
  upheld it, ``APPLIES`` from a passage to an authorised contract clause it is
  linked to, and ``REFERS_TO`` from a passage to an event of the register it
  is linked to, when that event is published.

Nothing else writes these labels. A party's letter cannot create a finding
here, and this writer changes no node of another layer: ``APPLIES`` is attached
to an authorised clause that already exists and is matched by its key, never
created or altered. Links to documents, claims, events and Key Reply Points
are records in MongoDB, not graph nodes, so they are carried as properties of
the passage.

Reconciling a decision makes its part of the graph equal to the records:
everything it published before is replaced. That is how a stay, a withdrawal,
a correction or a rejected passage reaches the graph. A failure is logged and
reported as a word, never raised.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .decision_documents import DECISIONS, WITHDRAWN, reliance_eligible
from .decision_findings import CLAUSE, FINDINGS, VERIFIED, standing
from .graph_layers import LAYER_PROPERTY, GraphLayer, assert_layer_write

logger = logging.getLogger(__name__)

__all__ = ["AdjudicationGraphService", "decision_key", "passage_key", "plan_decision", "reconcile_decisions"]

_LAYER = GraphLayer.ADJUDICATION
Statement = Tuple[str, Dict[str, Any]]


def _scope(record: Dict[str, Any]) -> str:
    return f"{record.get('organization_id')}:{record.get('project_id')}"


def decision_key(record: Dict[str, Any]) -> str:
    return f"{_scope(record)}:decision:{record.get('decision_id')}"


def passage_key(record: Dict[str, Any]) -> str:
    return f"{_scope(record)}:passage:{record.get('finding_id')}"


def _iso(value: Any) -> Optional[str]:
    return value.isoformat() if hasattr(value, "isoformat") else (str(value) if value else None)


def _publishable(decision: Optional[Dict[str, Any]]) -> bool:
    return decision is not None and decision.get("status") == "source_verified"


def plan_decision(
    decision: Optional[Dict[str, Any]],
    passages: Sequence[Dict[str, Any]],
    *,
    decision_id: str,
    scope: str,
    clause_keys: Optional[Dict[str, str]] = None,
    later_keys: Optional[Dict[str, str]] = None,
) -> List[Statement]:
    """The statements that make one decision's part of the graph equal to its records."""
    own = f"{scope}:decision:{decision_id}"
    statements: List[Statement] = [
        # Passages first, then the decision: everything published before goes.
        ("MATCH (p:DecisionPassage) WHERE p.decision_key = $key DETACH DELETE p", {"key": own}),
    ]
    if not _publishable(decision):
        statements.append(("MATCH (d:Decision {key: $key}) DETACH DELETE d", {"key": own}))
        return statements
    assert decision is not None
    statements.append((
        "MERGE (d:Decision {key: $key}) SET d = $props",
        {"key": own, "props": {
            "key": own,
            LAYER_PROPERTY: _LAYER.value,
            "organization_id": str(decision.get("organization_id")),
            "project_id": str(decision.get("project_id")),
            "decision_id": str(decision.get("decision_id")),
            "document_id": str(decision.get("document_id")),
            "kind": decision.get("kind"),
            "issuing_authority": decision.get("issuing_authority"),
            "case_reference": decision.get("case_reference"),
            "decision_date": decision.get("decision_date"),
            "parties": list(decision.get("parties") or []),
            "finality": decision.get("finality") or "not_stated",
            "binding": decision.get("binding") or "not_stated",
            "legal_status": decision.get("legal_status") or "in_force",
            "reliance_eligible": reliance_eligible(decision),
            "source_verified_by": ((decision.get("source_verification") or {}).get("verified_by")),
            "source_verified_at": _iso((decision.get("source_verification") or {}).get("verified_at")),
        }},
    ))
    # What later decisions did to this one. The edge is replaced as a set.
    statements.append(("MATCH (d:Decision {key: $key})-[r:AFFECTED_BY]->(:Decision) DELETE r", {"key": own}))
    for entry in decision.get("subsequent") or []:
        later = (later_keys or {}).get(str(entry.get("by_decision_id")))
        if later:
            statements.append((
                "MATCH (d:Decision {key: $key}) MATCH (l:Decision {key: $later}) "
                "CREATE (d)-[r:AFFECTED_BY]->(l) SET r = $props",
                {"key": own, "later": later, "props": {
                    LAYER_PROPERTY: _LAYER.value, "effect": entry.get("effect"), "note": entry.get("note"),
                    "recorded_at": _iso(entry.get("recorded_at"))}},
            ))
    for passage in passages:
        if passage.get("status") != VERIFIED:
            continue
        view = standing(passage, decision)
        key = passage_key(passage)
        links = passage.get("links") or []

        def ids(kind: str) -> List[str]:
            return [str(item.get("target_id")) for item in links if item.get("target_type") == kind]

        statements.append((
            "MERGE (p:DecisionPassage {key: $key}) SET p = $props",
            {"key": key, "props": {
                "key": key,
                LAYER_PROPERTY: _LAYER.value,
                "decision_key": own,
                "organization_id": str(passage.get("organization_id")),
                "project_id": str(passage.get("project_id")),
                "finding_id": str(passage.get("finding_id")),
                "document_id": str(passage.get("document_id")),
                "passage_kind": passage.get("passage_kind"),
                "text": passage.get("text"),
                "summary": passage.get("summary"),
                "page_start": passage.get("page_start"),
                "page_end": passage.get("page_end"),
                "paragraph": passage.get("paragraph"),
                "outcome": passage.get("outcome"),
                "attributed_to": view["attributed_to"],
                "standing": view["kind"],
                "is_finding": view["is_finding"],
                "ai_reliance": view["ai_reliance"],
                "cautions": list(view["cautions"]),
                "revision": passage.get("revision"),
                "verified_by": ((passage.get("verification") or {}).get("verified_by")),
                "verified_at": _iso((passage.get("verification") or {}).get("verified_at")),
                "linked_document_ids": ids("document"),
                "linked_claim_ids": ids("claim"),
                "linked_chronology_event_ids": ids("chronology_event"),
                "linked_project_event_ids": ids("project_event"),
                "linked_register_event_ids": ids("register_event"),
                "linked_event_development_ids": ids("event_development"),
                "linked_letter_statement_ids": ids("letter_statement"),
                "linked_key_reply_points": [f"{item.get('target_id')}#{item.get('index')}" for item in links
                                            if item.get("target_type") == "key_reply_point"],
            }},
        ))
        statements.append((
            "MATCH (p:DecisionPassage {key: $key}) MATCH (d:Decision {key: $decision}) "
            "MERGE (p)-[r:FOUND_IN]->(d) SET r = $props",
            {"key": key, "decision": own, "props": {LAYER_PROPERTY: _LAYER.value}},
        ))
        for item in links:
            target = (clause_keys or {}).get(str(item.get("target_id"))) if item.get("target_type") == CLAUSE else None
            if target:
                # The clause is matched by its key and layer, never by a label of
                # the contract layer, and only an edge is attached to it.
                statements.append((
                    "MATCH (p:DecisionPassage {key: $key}) MATCH (c {key: $clause}) "
                    f"WHERE c.{LAYER_PROPERTY} = $contract_layer "
                    "MERGE (p)-[r:APPLIES]->(c) SET r = $props",
                    {"key": key, "clause": target, "contract_layer": GraphLayer.CONTRACT_AUTHORITY.value,
                     "props": {LAYER_PROPERTY: _LAYER.value, "note": item.get("note"), "basis": item.get("basis")}},
                ))
            if item.get("target_type") == "register_event":
                # The event is matched by its key and layer and only an edge is attached to it.
                # While the register is not published to the graph there is no node and no edge;
                # the link stays a record and a property of the passage.
                statements.append((
                    "MATCH (p:DecisionPassage {key: $key}) MATCH (e {key: $event}) "
                    f"WHERE e.{LAYER_PROPERTY} = $register_layer "
                    "MERGE (p)-[r:REFERS_TO]->(e) SET r = $props",
                    {"key": key, "event": f"{scope}:event:{item.get('target_id')}",
                     "register_layer": GraphLayer.EVENT_REGISTER.value,
                     "props": {LAYER_PROPERTY: _LAYER.value, "note": item.get("note"), "basis": item.get("basis")}},
                ))
    return statements


class AdjudicationGraphService:
    """Makes the adjudication layer equal to the verified records. Never raises."""

    def __init__(self, db: Any, falkor: Any = None) -> None:
        self.db = db
        self._falkor = falkor

    def _graph(self) -> Any:
        if self._falkor is None:
            from .falkor_graph_service import FalkorGraphService

            self._falkor = FalkorGraphService()
        return self._falkor

    @property
    def enabled(self) -> bool:
        try:
            return bool(getattr(self._graph(), "enabled", False))
        except Exception:  # configuration unreadable: treated as off
            return False

    async def _clause_keys(self, passages: Sequence[Dict[str, Any]]) -> Dict[str, str]:
        from .contract_clause.authority_graph import _publishable as clause_publishable
        from .contract_clause.authority_graph import clause_key

        keys: Dict[str, str] = {}
        for passage in passages:
            for item in passage.get("links") or []:
                uid = str(item.get("target_id"))
                if item.get("target_type") != CLAUSE or uid in keys:
                    continue
                row = await self.db.contract_clauses.find_one({"clause_uid": uid})
                # Only a clause the authority graph itself would publish today.
                if row and clause_publishable(row):
                    keys[uid] = clause_key(str(row.get("org_id")), str(row.get("project_id")), str(row.get("document_id")),
                                           row.get("contract_section"), row.get("special_conditions_part"),
                                           str(row.get("clause_no")))
        return keys

    async def plan(self, organization_id: str, project_id: str, decision_id: str) -> List[Statement]:
        key = {"organization_id": str(organization_id), "project_id": str(project_id)}
        decision = await self.db[DECISIONS].find_one({**key, "decision_id": str(decision_id)})
        if decision and decision.get("status") == WITHDRAWN:
            decision = None
        passages = [row async for row in self.db[FINDINGS].find({**key, "decision_id": str(decision_id)})]
        later_keys: Dict[str, str] = {}
        for entry in (decision or {}).get("subsequent") or []:
            later = await self.db[DECISIONS].find_one({**key, "decision_id": str(entry.get("by_decision_id"))})
            if later is not None and _publishable(later):
                later_keys[str(later["decision_id"])] = decision_key(later)
        return plan_decision(
            decision, passages, decision_id=str(decision_id), scope=f"{key['organization_id']}:{key['project_id']}",
            clause_keys=await self._clause_keys(passages), later_keys=later_keys,
        )

    async def reconcile_decision(self, organization_id: str, project_id: str, decision_id: str) -> str:
        """``published``, ``withdrawn``, ``disabled`` or ``failed``."""
        if not self.enabled:
            return "disabled"
        try:
            statements = await self.plan(organization_id, project_id, decision_id)
            for cypher, _ in statements:
                assert_layer_write(cypher, _LAYER)
            await asyncio.to_thread(self._run, statements)
            return "published" if len(statements) > 2 else "withdrawn"
        except Exception as exc:
            logger.warning("adjudication graph not reconciled for %s: %s", decision_id, exc)
            return "failed"

    def _run(self, statements: Sequence[Statement]) -> None:
        graph = self._graph()
        for cypher, params in statements:
            graph._execute(cypher, params, layer=_LAYER)


async def reconcile_decisions(db: Any, organization_id: Any, project_id: Any, decision_ids: Sequence[Any]) -> str:
    """Bring the adjudication layer in step after records changed. Never raises.

    Called by the decision and finding services after every change. A decision
    that affects another is reconciled before it, so the edge finds its node.
    """
    try:
        service = AdjudicationGraphService(db)
        if not service.enabled:
            return "disabled"
        outcomes = [
            await service.reconcile_decision(str(organization_id), str(project_id), str(decision_id))
            for decision_id in dict.fromkeys(str(d) for d in decision_ids if d)
        ]
        if "failed" in outcomes:
            return "failed"
        return "published" if "published" in outcomes else ("withdrawn" if outcomes else "nothing_to_do")
    except Exception as exc:
        logger.warning("adjudication graph not reconciled: %s", exc)
        return "failed"

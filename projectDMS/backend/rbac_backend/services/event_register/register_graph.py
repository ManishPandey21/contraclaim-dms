"""The event register layer of the graph: events, their developments and issues.

A fourth layer beside the contract authority, correspondence and adjudication
layers (``services/graph_layers.py``). It is a projection: the register's
records in MongoDB stay the authority, and this module only makes one event's
part of the graph equal to them.

* a ``ContractualEvent`` node for an event of the register, with its code,
  title, category and how far a person has reviewed it;
* an ``EventDevelopment`` node for each current development of that event:
  one statement of one letter read as a step in the event. It carries whose
  statement it is (the party and its role under the Contract), the stance, the
  page it was read from, where it came from (a rule, the AI model or a person)
  and whether a person has checked it against the page;
* a ``ContractualIssue`` node for each issue the event is filed under;
* ``DEVELOPS`` from a development to its event, ``CONCERNS`` from an event to
  an issue, and ``MERGED_INTO`` from an event a person merged away to the
  event it joined;
* a ``LinkedRecord`` node for a claim or a variation an event is linked to,
  and ``LINKED_TO`` from the event to it, one edge per active link of the
  register (``event_record_links``). The edge carries the link's relation in
  the register's own neutral words (relates to, supports claim, indicates
  potential breach and so on), who or what proposed it and how far it has
  been reviewed. It is an assessment and is marked as one; a withdrawn or
  superseded link is no edge.

What is deliberately absent: there is no property and no relationship that
says a statement is true, proved, admitted or established. A development of
kind ``determination`` is a party reporting a determination; the decision
itself is published only by the adjudication layer from a verified decision
document. A withdrawn, superseded or stale development is not published.

Nothing here writes a node of another layer. Letters, clauses and decisions
are named by identifier in properties; the adjudication layer attaches its own
``REFERS_TO`` edge to an event node.

Publishing needs three things at once: the register switched on, the project
on the register's list (``scope.processing_allowed``) and
``EVENT_REGISTER_GRAPH``. A failure is logged and reported as a word, never
raised, so a graph outage cannot fail a register write.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ...models.event_register import RecordState
from ..graph_layers import LAYER_PROPERTY, GraphLayer, assert_layer_write
from . import scope
from .store import DEVELOPMENTS, EVENTS, ISSUES, RECORD_LINKS

logger = logging.getLogger(__name__)

__all__ = [
    "RegisterGraphService",
    "after_change",
    "development_key",
    "event_key",
    "issue_key",
    "linked_record_key",
    "plan_event",
    "publishing_allowed",
    "reconcile_events",
]

_LAYER = GraphLayer.EVENT_REGISTER
Statement = Tuple[str, Dict[str, Any]]

#: Properties this layer must never write, whatever a record holds.
FORBIDDEN_PROPERTIES = frozenset({"established", "is_established", "proved", "admitted", "is_fact", "is_true",
                                  "confirmed_fact", "standing", "is_finding"})


def _scope(organization_id: Any, project_id: Any) -> str:
    return f"{organization_id}:{project_id}"


def event_key(organization_id: Any, project_id: Any, event_uuid: Any) -> str:
    return f"{_scope(organization_id, project_id)}:event:{event_uuid}"


def development_key(organization_id: Any, project_id: Any, development_id: Any) -> str:
    return f"{_scope(organization_id, project_id)}:development:{development_id}"


def issue_key(organization_id: Any, project_id: Any, issue_uuid: Any) -> str:
    return f"{_scope(organization_id, project_id)}:issue:{issue_uuid}"


def linked_record_key(organization_id: Any, project_id: Any, target_type: Any, target_id: Any) -> str:
    return f"{_scope(organization_id, project_id)}:record:{target_type}:{target_id}"


#: Where the label of a linked record is read from, and which of its fields names it.
_RECORD_SOURCES = {"claim": ("claims", ("claim_ref", "title")), "variation": ("variations", ("variation_number", "description"))}


def _party_edge(label: str, own: str, edge: str, party: Any, organization_id: Any, project_id: Any) -> List[Statement]:
    """Join a node of this layer to the project's party it names, when that party has a node.

    The party node belongs to the correspondence layer and is matched by its
    key and layer, never created or changed here. The edge is replaced each
    time, so a corrected attribution leaves no edge to the earlier party. With
    no party key, or no party node yet, the attribution stays a property.
    """
    statements: List[Statement] = [(f"MATCH (n:{label} {{key: $key}})-[r:{edge}]->() DELETE r", {"key": own})]
    if party:
        statements.append((
            f"MATCH (n:{label} {{key: $key}}) MATCH (p {{key: $party}}) WHERE p.{LAYER_PROPERTY} = $party_layer "
            f"MERGE (n)-[r:{edge}]->(p) SET r = $props",
            {"key": own, "party": f"{_scope(organization_id, project_id)}:party:{party}",
             "party_layer": GraphLayer.CORRESPONDENCE.value,
             # Whose statement it is. Not that the statement is correct.
             "props": {LAYER_PROPERTY: _LAYER.value, "nature": "attribution"}},
        ))
    return statements


def _iso(value: Any) -> Optional[str]:
    return value.isoformat() if hasattr(value, "isoformat") else (str(value) if value else None)


def _party(ref: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    ref = ref or {}
    return {"role": ref.get("party_role") or "unidentified", "label": ref.get("party_label"), "key": ref.get("party_key")}


def publishing_allowed(organization_id: Any, project_id: Any, settings: Optional[Any] = None) -> bool:
    """Whether this project's register may be published to the graph."""
    config = scope._settings(settings)
    return bool(getattr(config, "EVENT_REGISTER_GRAPH", False)) and \
        scope.processing_allowed(organization_id, project_id, config)


def plan_event(
    event: Optional[Mapping[str, Any]],
    developments: Sequence[Mapping[str, Any]],
    issues: Sequence[Mapping[str, Any]],
    *,
    organization_id: str,
    project_id: str,
    event_uuid: str,
    merged_into_exists: bool = False,
    record_links: Sequence[Mapping[str, Any]] = (),
    record_labels: Optional[Mapping[str, str]] = None,
) -> List[Statement]:
    """The statements that make one event's part of the graph equal to its records.

    Pure: the same records give the same statements. Everything the event
    published before is replaced, which is how a move, a split, a merge, a
    withdrawal or a correction reaches the graph.
    """
    own = event_key(organization_id, project_id, event_uuid)
    statements: List[Statement] = [
        ("MATCH (d:EventDevelopment) WHERE d.event_key = $key DETACH DELETE d", {"key": own}),
        ("MATCH (e:ContractualEvent {key: $key})-[r:CONCERNS]->(:ContractualIssue) DELETE r", {"key": own}),
        ("MATCH (e:ContractualEvent {key: $key})-[r:MERGED_INTO]->(:ContractualEvent) DELETE r", {"key": own}),
        ("MATCH (e:ContractualEvent {key: $key})-[r:LINKED_TO]->(:LinkedRecord) DELETE r", {"key": own}),
    ]
    # A reference no event links to any more is removed; one another event still links to stays.
    sweep: Statement = (
        "MATCH (n:LinkedRecord) WHERE n.scope = $scope AND NOT (n)<-[:LINKED_TO]-(:ContractualEvent) DELETE n",
        {"scope": _scope(organization_id, project_id)},
    )
    state = (event or {}).get("state")
    if event is None or state not in {RecordState.ACTIVE.value, RecordState.MERGED.value}:
        statements.append(sweep)
        statements.append(("MATCH (e:ContractualEvent {key: $key}) DETACH DELETE e", {"key": own}))
        return statements
    originator = _party(event.get("originating_party"))
    statements.append((
        "MERGE (e:ContractualEvent {key: $key}) SET e = $props",
        {"key": own, "props": {
            "key": own,
            LAYER_PROPERTY: _LAYER.value,
            "organization_id": str(organization_id),
            "project_id": str(project_id),
            "event_uuid": str(event_uuid),
            "event_code": event.get("event_code"),
            "title": event.get("title"),
            "category": event.get("category"),
            "location": event.get("location"),
            "work_type": event.get("work_type"),
            "issue_nature": event.get("issue_nature"),
            "originating_party_role": originator["role"],
            "originating_party_label": originator["label"],
            "origin": event.get("origin"),
            "review_state": event.get("review_state") or "unreviewed",
            "state": state,
            "revision": event.get("revision"),
            "merged_into_event_uuid": event.get("merged_into_event_uuid"),
        }},
    ))
    statements.extend(_party_edge("ContractualEvent", own, "ORIGINATED_BY", originator["key"], organization_id, project_id))
    if state == RecordState.MERGED.value:
        # A merged event keeps its node, so an old reference still resolves, and points at the event it joined.
        target = event.get("merged_into_event_uuid")
        if target and merged_into_exists:
            statements.append((
                "MATCH (e:ContractualEvent {key: $key}) MATCH (t:ContractualEvent {key: $target}) "
                "MERGE (e)-[r:MERGED_INTO]->(t) SET r = $props",
                {"key": own, "target": event_key(organization_id, project_id, target),
                 "props": {LAYER_PROPERTY: _LAYER.value}},
            ))
        statements.append(sweep)
        return statements
    known = {str(issue.get("issue_uuid")): issue for issue in issues if issue.get("state") == RecordState.ACTIVE.value}
    for issue_uuid in event.get("issue_uuids") or []:
        issue = known.get(str(issue_uuid))
        if not issue:
            continue
        ikey = issue_key(organization_id, project_id, issue_uuid)
        statements.append((
            "MERGE (i:ContractualIssue {key: $key}) SET i = $props",
            {"key": ikey, "props": {
                "key": ikey, LAYER_PROPERTY: _LAYER.value, "organization_id": str(organization_id),
                "project_id": str(project_id), "issue_uuid": str(issue_uuid), "title": issue.get("title"),
                "issue_codes": list(issue.get("issue_codes") or []), "origin": issue.get("origin"),
                "review_state": issue.get("review_state") or "unreviewed",
            }},
        ))
        statements.append((
            "MATCH (e:ContractualEvent {key: $key}) MATCH (i:ContractualIssue {key: $issue}) "
            "MERGE (e)-[r:CONCERNS]->(i) SET r = $props",
            {"key": own, "issue": ikey, "props": {LAYER_PROPERTY: _LAYER.value}},
        ))
    for development in developments:
        if development.get("state") != RecordState.ACTIVE.value or str(development.get("event_uuid")) != str(event_uuid):
            continue
        dkey = development_key(organization_id, project_id, development.get("development_id"))
        speaker = _party(development.get("asserted_by"))
        citation = development.get("citation") or {}
        props = {
            "key": dkey,
            LAYER_PROPERTY: _LAYER.value,
            "event_key": own,
            "organization_id": str(organization_id),
            "project_id": str(project_id),
            "development_id": str(development.get("development_id")),
            "assertion_id": development.get("assertion_id"),
            "kind": development.get("kind"),
            "summary": development.get("summary"),
            "development_date": _iso(development.get("development_date")),
            "date_type": development.get("date_type"),
            "document_date": _iso(development.get("document_date")),
            # Whose statement this is. A development is that party's statement, read from the page cited.
            "asserted_by_role": speaker["role"],
            "asserted_by_label": speaker["label"],
            "asserted_by_key": speaker["key"],
            "stance": development.get("stance"),
            "document_id": citation.get("document_id"),
            "page_number": citation.get("page_number"),
            "canonical_revision": citation.get("canonical_revision"),
            # Set only when a verified decision document is the source; the decision itself is in the adjudication layer.
            "decision_id": development.get("decision_id"),
            "origin": development.get("origin"),
            "review_state": development.get("review_state") or "unreviewed",
            "checked_against_page": (development.get("review_state") in {"reviewed", "verified"}),
            "review_flags": list(development.get("review_flags") or []),
        }
        statements.append(("MERGE (d:EventDevelopment {key: $key}) SET d = $props", {"key": dkey, "props": props}))
        statements.append((
            "MATCH (d:EventDevelopment {key: $key}) MATCH (e:ContractualEvent {key: $event}) "
            "MERGE (d)-[r:DEVELOPS]->(e) SET r = $props",
            {"key": dkey, "event": own, "props": {
                LAYER_PROPERTY: _LAYER.value, "origin": development.get("origin"),
                "review_state": development.get("review_state") or "unreviewed",
            }},
        ))
        statements.extend(_party_edge("EventDevelopment", dkey, "STATED_BY", speaker["key"], organization_id, project_id))
    for link in record_links:
        if link.get("state") != RecordState.ACTIVE.value or str(link.get("event_uuid")) != str(event_uuid):
            continue
        target_type, target_id = str(link.get("target_type")), str(link.get("target_id"))
        rkey = linked_record_key(organization_id, project_id, target_type, target_id)
        statements.append((
            "MERGE (n:LinkedRecord {key: $key}) SET n = $props",
            {"key": rkey, "props": {
                "key": rkey, LAYER_PROPERTY: _LAYER.value, "scope": _scope(organization_id, project_id),
                "organization_id": str(organization_id), "project_id": str(project_id),
                "target_type": target_type, "target_id": target_id,
                # Read from the claim or variation when published, not from the link.
                "label": (record_labels or {}).get(f"{target_type}:{target_id}"),
            }},
        ))
        statements.append((
            "MATCH (e:ContractualEvent {key: $key}) MATCH (n:LinkedRecord {key: $record}) "
            "MERGE (e)-[r:LINKED_TO {link_id: $link}]->(n) SET r = $props",
            {"key": own, "record": rkey, "link": str(link.get("link_id")), "props": {
                LAYER_PROPERTY: _LAYER.value,
                "link_id": str(link.get("link_id")),
                "relation": link.get("relation"),
                # A link is somebody's assessment of how the event bears on the record, never a finding.
                "nature": "assessment",
                "origin": link.get("origin"),
                "proposed_by": link.get("proposed_by"),
                "review_state": link.get("review_state") or "unreviewed",
                "basis_development_ids": [str(item) for item in link.get("basis_development_ids") or []],
            }},
        ))
    statements.append(sweep)
    return statements


class RegisterGraphService:
    """Makes the event register layer equal to the register's records. Never raises."""

    def __init__(self, db: Any, falkor: Any = None, settings: Optional[Any] = None) -> None:
        self.db = db
        self._falkor = falkor
        self._settings = settings

    def _graph(self) -> Any:
        if self._falkor is None:
            from ..falkor_graph_service import FalkorGraphService

            self._falkor = FalkorGraphService()
        return self._falkor

    def allowed(self, organization_id: Any, project_id: Any) -> bool:
        if not publishing_allowed(organization_id, project_id, self._settings):
            return False
        try:
            return bool(getattr(self._graph(), "enabled", False))
        except Exception:  # configuration unreadable: treated as off
            return False

    async def plan(self, organization_id: str, project_id: str, event_uuid: str) -> List[Statement]:
        key = {"organization_id": str(organization_id), "project_id": str(project_id)}
        event = await self.db[EVENTS].find_one({**key, "event_uuid": str(event_uuid)})
        developments = [row async for row in self.db[DEVELOPMENTS].find(
            {**key, "event_uuid": str(event_uuid), "state": RecordState.ACTIVE.value})]
        wanted = [str(item) for item in (event or {}).get("issue_uuids") or []]
        issues = [row async for row in self.db[ISSUES].find({**key, "issue_uuid": {"$in": wanted}})] if wanted else []
        target = (event or {}).get("merged_into_event_uuid")
        joined = await self.db[EVENTS].find_one({**key, "event_uuid": str(target)}) if target else None
        links = [row async for row in self.db[RECORD_LINKS].find(
            {**key, "event_uuid": str(event_uuid), "state": RecordState.ACTIVE.value})]
        return plan_event(event, developments, issues, organization_id=key["organization_id"],
                          project_id=key["project_id"], event_uuid=str(event_uuid),
                          merged_into_exists=joined is not None, record_links=links,
                          record_labels=await self._record_labels(key, links))

    async def _record_labels(self, key: Mapping[str, str], links: Sequence[Mapping[str, Any]]) -> Dict[str, str]:
        """The name of each linked claim or variation, read from that record in this project only."""
        from bson import ObjectId
        from bson.errors import InvalidId

        labels: Dict[str, str] = {}
        for link in links:
            target_type, target_id = str(link.get("target_type")), str(link.get("target_id"))
            source = _RECORD_SOURCES.get(target_type)
            if not source or f"{target_type}:{target_id}" in labels:
                continue
            ids: List[Any] = [target_id]
            try:
                ids.append(ObjectId(target_id))
            except (InvalidId, TypeError):
                pass
            row = await self.db[source[0]].find_one({"_id": {"$in": ids}})
            if row and str(row.get("organization_id") or "") == key["organization_id"] \
                    and str(row.get("project_id") or "") == key["project_id"]:
                name = next((row.get(field) for field in source[1] if row.get(field)), None)
                if name:
                    labels[f"{target_type}:{target_id}"] = str(name)[:300]
        return labels

    async def reconcile_event(self, organization_id: str, project_id: str, event_uuid: str) -> str:
        """``published``, ``removed``, ``disabled`` or ``failed``."""
        if not self.allowed(organization_id, project_id):
            return "disabled"
        try:
            statements = await self.plan(organization_id, project_id, event_uuid)
            for cypher, params in statements:
                assert_layer_write(cypher, _LAYER)
                leaked = FORBIDDEN_PROPERTIES & set((params.get("props") or {}).keys())
                if leaked:
                    raise ValueError(f"The event register layer does not carry {sorted(leaked)}")
            await asyncio.to_thread(self._run, statements)
            removed = any(cypher.startswith("MATCH (e:ContractualEvent {key: $key}) DETACH") for cypher, _ in statements)
            return "removed" if removed else "published"
        except Exception as exc:
            logger.warning("event register graph not reconciled for %s: %s", event_uuid, exc)
            return "failed"

    def _run(self, statements: Sequence[Statement]) -> None:
        graph = self._graph()
        for cypher, params in statements:
            graph._execute(cypher, params, layer=_LAYER)


async def _refresh_referring_passages(db: Any, key: Mapping[str, str], event_uuids: Sequence[str]) -> None:
    """Let the adjudication layer attach its own edge to an event that has just been published.

    A verified passage linked to an event before the event had a node has no
    edge yet. The adjudication layer owns that edge, so its reconciler is asked
    to run again for the decisions concerned; nothing of it is written here.
    """
    from ..adjudication_graph import reconcile_decisions
    from ..decision_findings import FINDINGS, REGISTER_EVENT

    wanted = {str(item) for item in event_uuids}
    decisions: List[str] = []
    async for row in db[FINDINGS].find(dict(key)):
        if any(item.get("target_type") == REGISTER_EVENT and str(item.get("target_id")) in wanted
               for item in row.get("links") or []):
            decisions.append(str(row.get("decision_id")))
    if decisions:
        await reconcile_decisions(db, key["organization_id"], key["project_id"], decisions)


async def reconcile_events(db: Any, organization_id: Any, project_id: Any, event_uuids: Iterable[Any],
                           *, falkor: Any = None, settings: Optional[Any] = None) -> str:
    """Bring the event register layer in step after records changed. Never raises.

    For the register's writers to call after a placement, a review, a move, a
    split, a merge or an unmerge, naming every event whose developments
    changed. An event another one merged into is reconciled first, so the
    ``MERGED_INTO`` edge finds its node.
    """
    try:
        service = RegisterGraphService(db, falkor=falkor, settings=settings)
        if not service.allowed(organization_id, project_id):
            return "disabled"
        wanted = list(dict.fromkeys(str(item) for item in event_uuids if item))
        key = {"organization_id": str(organization_id), "project_id": str(project_id)}
        merged = {str(row["event_uuid"]) async for row in db[EVENTS].find(
            {**key, "event_uuid": {"$in": wanted}, "state": RecordState.MERGED.value}, {"event_uuid": 1})}
        ordered = [item for item in wanted if item not in merged] + [item for item in wanted if item in merged]
        outcomes = [await service.reconcile_event(key["organization_id"], key["project_id"], item) for item in ordered]
        await _refresh_referring_passages(db, key, wanted)
        if "failed" in outcomes:
            return "failed"
        return "published" if "published" in outcomes else ("removed" if outcomes else "nothing_to_do")
    except Exception as exc:
        logger.warning("event register graph not reconciled: %s", exc)
        return "failed"


async def after_change(db: Any, key: Mapping[str, Any], event_uuids: Iterable[Any]) -> str:
    """What every writer of the register calls once its own write is complete.

    The register in MongoDB is the record; the graph is a copy made from it.
    So this runs after the write and its history row exist, is told only which
    events changed, and its outcome never reaches the caller's answer: a graph
    that is off, unreachable or failing leaves the register exactly as written.
    """
    wanted = [item for item in dict.fromkeys(str(value) for value in event_uuids if value)]
    if not wanted:
        return "nothing_to_do"
    try:
        return await reconcile_events(db, key["organization_id"], key["project_id"], wanted)
    except Exception as exc:  # reconcile_events does not raise; this guards a replaced one
        logger.warning("event register graph not reconciled: %s", exc)
        return "failed"

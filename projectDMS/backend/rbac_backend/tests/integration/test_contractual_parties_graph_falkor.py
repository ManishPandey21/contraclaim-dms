"""Contractual parties in a real FalkorDB: nodes, edges and what changes when the records change.

Opt-in: set ``FALKOR_TEST_HOST`` (and ``FALKOR_TEST_PORT``). Every name is invented. What it pins:

* a party node per project: the same company in two projects is two nodes with two roles;
* a letter is joined to the party its sender resolves to, the edge owned by the document and
  carrying the text as written; a proposed match has no edge;
* a representative is its own node, joined to the party with the authority recorded;
* when a record is merged or a person corrects a letter, the old node and edge go and
  nothing of the other project is touched;
* a development of the event register is joined to the party by its own layer's edge, and
  that edge goes when the attribution is corrected;
* no node or edge carries an account, an account's role or the represented party;
* with the switch off nothing is written.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from bson import ObjectId

from rbac_backend.tests.authority_band_graph import (
    disposable_graph_name,
    drop_disposable_graph,
    falkor_host,
    falkor_password,
    falkor_port,
    falkor_unreachable,
)

pytestmark = pytest.mark.integration

ON = SimpleNamespace(CONTRACTUAL_PARTY_GRAPH=True)
JV = {"party_key": "northbank-jv", "party_label": "Northbank-Riverside JV", "party_role": "contractor",
      "aliases": ["NRJV"], "review_state": "reviewed",
      "representatives": [{"representative_id": "r1", "name": "A. Example", "designation": "Project Director",
                           "authority": "Signs notices"}]}


class _Cursor:
    def __init__(self, rows: List[Dict[str, Any]]) -> None:
        self._rows = rows

    def __aiter__(self):
        async def walk():
            for row in self._rows:
                yield dict(row)
        return walk()


class _Collection:
    def __init__(self, rows: List[Dict[str, Any]]) -> None:
        self.rows = rows

    def find(self, query: Dict[str, Any], *_: Any) -> _Cursor:
        def keep(row: Dict[str, Any]) -> bool:
            if "project_id" in query:
                return row.get("project_id") == query["project_id"] and row.get("organization_id") == query["organization_id"]
            project = query["$and"][0]["$or"][0]["project_id"]
            wanted = (query.get("_id") or {}).get("$in")
            return row.get("project_id") == project and "party_identification" in row and (wanted is None or row["_id"] in wanted)
        return _Cursor([row for row in self.rows if keep(row)])


class _Db(dict):
    def __getattr__(self, name: str) -> Any:
        return self[name]


@pytest.fixture()
def graph():
    pytest.importorskip("redis")
    from rbac_backend.services.falkor_graph_service import FalkorGraphConfig, FalkorGraphService

    name = disposable_graph_name("partygraph")
    service = FalkorGraphService(
        FalkorGraphConfig(host=falkor_host(), port=falkor_port(), graph_name=name,
                          password=falkor_password(), enabled=True, cleanup=False)
    )
    try:
        service._get_client().ping()
    except Exception as exc:  # pragma: no cover - environment dependent
        falkor_unreachable(exc)
    yield service, service
    drop_disposable_graph(service._get_client(), name)


def _rows(handle: Any, cypher: str, **params: Any) -> List[List[Any]]:
    return [list(row.values()) for row in handle._parse_rows(handle._execute(cypher, params or None, read_only=True))]


def test_parties_letters_and_representatives_follow_the_records(graph) -> None:
    from rbac_backend.services.contractual_parties.party_graph import FORBIDDEN_PROPERTIES, PartyGraphService, party_key
    from rbac_backend.services.event_register.register_graph import _party_edge
    from rbac_backend.services.graph_layers import GraphLayer

    service, handle = graph
    letter, other = ObjectId(), ObjectId()
    parties = [
        {**JV, "organization_id": "o", "project_id": "p1"},
        {"organization_id": "o", "project_id": "p1", "party_key": "old-entry", "party_label": "Northbank JV",
         "party_role": "unidentified"},
        {**JV, "organization_id": "o", "project_id": "p2", "party_role": "subcontractor", "representatives": []},
    ]
    documents = [
        {"_id": letter, "organization_id": "o", "project_id": "p1", "letterNoNormalized": "NRJV-117",
         "party_identification": {
             "sender": {"state": "matched", "party_key": "old-entry", "original": "Northbank JV", "party_role": "unidentified"},
             "recipient": {"state": "proposed", "party_key": None, "original": "State Metro Rail Corp0ration"}}},
        {"_id": other, "organization_id": "o", "project_id": "p2", "letterNoNormalized": "NRJV-117",
         "party_identification": {"sender": {"state": "confirmed", "party_key": "northbank-jv", "original": "NRJV",
                                             "party_role": "subcontractor", "decided_by": "person"}}},
    ]
    db = _Db(project_party_roles=_Collection(parties), documents=_Collection(documents))
    for code in ("NRJV-117",):
        service._execute("MERGE (l:Letter {normCode: $c}) SET l.graph_layer = 'correspondence'", {"c": code},
                         layer=GraphLayer.CORRESPONDENCE)

    off = PartyGraphService(db, service, SimpleNamespace(CONTRACTUAL_PARTY_GRAPH=False))
    assert asyncio.run(off.reconcile("o", "p1")) == "disabled"
    assert _rows(handle, "MATCH (p:Party) RETURN count(p)")[0][0] == 0

    publisher = PartyGraphService(db, service, ON)
    assert asyncio.run(publisher.reconcile("o", "p1")) == "published"
    assert asyncio.run(publisher.reconcile("o", "p2")) == "published"
    roles = dict(_rows(handle, "MATCH (p:Party) WHERE p.party_key = 'northbank-jv' RETURN p.project_id, p.contractual_role"))
    assert roles == {"p1": "contractor", "p2": "subcontractor"}
    sent = _rows(handle, "MATCH (:Letter)-[e:SENT_BY]->(p:Party) RETURN p.key, e.as_written, e.owner_document_id ORDER BY p.key")
    assert sent == [[party_key("o", "p1", "old-entry"), "Northbank JV", str(letter)],
                    [party_key("o", "p2", "northbank-jv"), "NRJV", str(other)]]
    assert _rows(handle, "MATCH ()-[e:ADDRESSED_TO]->() RETURN count(e)")[0][0] == 0
    acts = _rows(handle, "MATCH (r:PartyRepresentative)-[a:ACTS_FOR]->(p:Party) RETURN r.name, a.delegated_authority, p.project_id")
    assert acts == [["A. Example", "Signs notices", "p1"]]

    # The register's own edge to the party, and its removal when the attribution is corrected.
    service._execute("MERGE (d:EventDevelopment {key: 'o:p1:development:d1'}) SET d.graph_layer = 'event_register'", {},
                     layer=GraphLayer.EVENT_REGISTER)
    for cypher, params in _party_edge("EventDevelopment", "o:p1:development:d1", "STATED_BY", "old-entry", "o", "p1"):
        service._execute(cypher, params, layer=GraphLayer.EVENT_REGISTER)
    assert _rows(handle, "MATCH (:EventDevelopment)-[r:STATED_BY]->(p) RETURN p.party_key, r.nature") == [["old-entry", "attribution"]]
    for cypher, params in _party_edge("EventDevelopment", "o:p1:development:d1", "STATED_BY", "northbank-jv", "o", "p1"):
        service._execute(cypher, params, layer=GraphLayer.EVENT_REGISTER)
    assert _rows(handle, "MATCH (:EventDevelopment)-[r:STATED_BY]->(p) RETURN p.party_key") == [["northbank-jv"]]

    # The old entry is merged into the party and the letter follows: one node less, the edge moved, p2 untouched.
    parties[1]["merged_into_party_key"] = "northbank-jv"
    documents[0]["party_identification"]["sender"].update(party_key="northbank-jv", party_role="contractor")
    assert asyncio.run(publisher.reconcile("o", "p1")) == "published"
    assert _rows(handle, "MATCH (p:Party) RETURN count(p)")[0][0] == 2
    sent = _rows(handle, "MATCH (:Letter)-[e:SENT_BY]->(p:Party) RETURN p.key ORDER BY p.key")
    assert sent == [[party_key("o", "p1", "northbank-jv")], [party_key("o", "p2", "northbank-jv")]]

    def flat(value: Any) -> List[str]:
        return [item for part in value for item in flat(part)] if isinstance(value, (list, tuple)) else [str(value)]

    keys = set(flat(_rows(handle, "MATCH (n) WHERE n:Party OR n:PartyRepresentative RETURN keys(n)")))
    keys |= set(flat(_rows(handle, "MATCH ()-[e]->() RETURN keys(e)")))
    assert {"contractual_role", "delegated_authority", "as_written"} <= keys and not FORBIDDEN_PROPERTIES & keys
    assert _rows(handle, "MATCH (n:Party) RETURN DISTINCT n.graph_layer") == [["correspondence"]]

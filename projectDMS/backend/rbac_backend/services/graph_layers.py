"""The layers of the knowledge graph, and the rule that keeps them apart.

One FalkorDB graph holds two kinds of statement about a project:

* the **contract layer** - what the contract says. Contract, document, section
  and clause nodes, with the edges that give a clause its place and record that
  one provision modifies or supersedes another. It is written only from
  Contract Upload: extraction, review and authorisation of the contract's own
  volumes.
* the **correspondence layer** - what the parties said. Letter nodes and the
  reply and citation edges between them, written from Document Upload.

Two further layers were added later and follow the same rule: the
**adjudication layer** (decisions and their verified passages) and the **event
register layer** (events, the developments read from statements, and issues).
Each owns its labels and relationship types below.

A letter may quote, interpret or dispute a clause. That is an assertion by its
author and never a change to the clause, so a statement issued for one layer
must not create, change or delete anything of the other. The rule is applied
where statements are executed (``FalkorGraphService._execute``), so it does not
depend on each writer staying well behaved.

Reads are not fenced: both layers are read together, under the access rules of
the readers.

Edges that join the two layers (a letter's assertion citing a clause) do not
exist yet. When they are added they need their own relationship types, owned by
the correspondence layer, and a rule here that lets such an edge point at a
contract node without letting the statement change that node.
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Dict, FrozenSet, Set

__all__ = [
    "EXTRACTED_NOT_AUTHORISED",
    "GraphLayer",
    "GraphLayerViolation",
    "LAYER_NODE_LABELS",
    "LAYER_PROPERTY",
    "LAYER_RELATIONSHIPS",
    "assert_layer_write",
    "is_write_statement",
    "statement_labels",
    "statement_relationships",
]


class GraphLayer(str, Enum):
    CONTRACT_AUTHORITY = "contract_authority"
    CORRESPONDENCE = "correspondence"
    # Decisions of an authority and the passages verified from them
    # (services/adjudication_graph.py). Written only from source-verified
    # decision documents; no person and no letter writes here.
    ADJUDICATION = "adjudication"
    # The Master Contractual Event Register as a projection
    # (services/event_register/register_graph.py): events, the developments
    # read from statements, and issues. Published only from the register's
    # records in MongoDB; a development says whose statement it is and never
    # that the statement is true.
    EVENT_REGISTER = "event_register"


#: Node labels each layer owns. A label belongs to exactly one layer.
LAYER_NODE_LABELS: Dict[GraphLayer, FrozenSet[str]] = {
    GraphLayer.CONTRACT_AUTHORITY: frozenset(
        {
            "Contract",
            "ContractDocument",
            "Document",
            "Section",
            "Clause",
            # The authority graph (services/contract_clause/authority_graph.py):
            # the second label of everything published from authorised records.
            "Authorised",
            "SpecialConditionItem",
            "PrecedenceEntry",
        }
    ),
    # Party, PartyRepresentative: the contractual parties of one project and the people who act for them
    # (services/contractual_parties/party_graph.py). Never a user account and never the represented party.
    GraphLayer.CORRESPONDENCE: frozenset({"Letter", "Party", "PartyRepresentative"}),
    GraphLayer.ADJUDICATION: frozenset({"Decision", "DecisionPassage"}),
    # LinkedRecord: a claim or a variation an event is linked to. Claims and
    # variations have no node of their own, so the register keeps a reference.
    GraphLayer.EVENT_REGISTER: frozenset({"ContractualEvent", "EventDevelopment", "ContractualIssue", "LinkedRecord"}),
}

#: Relationship types each layer owns. A type belongs to exactly one layer.
LAYER_RELATIONSHIPS: Dict[GraphLayer, FrozenSet[str]] = {
    GraphLayer.CONTRACT_AUTHORITY: frozenset(
        {
            "HAS_DOCUMENT",
            "HAS_SECTION",
            "HAS_CLAUSE",
            "HAS_SUBCLAUSE",
            "HAS_ITEM",
            "PREVAILS_OVER",
            "MODIFIED_BY",
            "SUPERSEDED_BY",
        }
    ),
    GraphLayer.CORRESPONDENCE: frozenset({"REPLIES_TO", "CITES", "SENT_BY", "ADDRESSED_TO", "ACTS_FOR"}),
    # REFERS_TO: a verified passage of a decision refers to an event of the
    # register. Owned here; it is attached to an event node that already
    # exists and changes nothing in it.
    GraphLayer.ADJUDICATION: frozenset({"FOUND_IN", "AFFECTED_BY", "APPLIES", "REFERS_TO"}),
    # STATED_BY, ORIGINATED_BY: whose statement a development is and which party an event started with. Owned
    # here; attached to a party node that already exists (matched by key and layer) and changing nothing in it.
    GraphLayer.EVENT_REGISTER: frozenset({"DEVELOPS", "CONCERNS", "MERGED_INTO", "LINKED_TO", "STATED_BY",
                                          "ORIGINATED_BY"}),
}


#: Written on every node and relationship a layer creates, so a reader of the
#: joined graph can tell what the contract provides from what a party said
#: without relying on the label alone. The value is the layer's name.
LAYER_PROPERTY = "graph_layer"


#: ``authority_state`` on contract nodes written at extraction, before any
#: person has reviewed them. Such a node is a reading of the file, not a
#: provision; only nodes labelled ``Authorised`` state what the contract says.
EXTRACTED_NOT_AUTHORISED = "extracted_not_authorised"


class GraphLayerViolation(RuntimeError):
    """A write issued for one layer names something of the other, or nothing.

    Deliberately not a ``FalkorGraphError``: that is a transport or engine
    failure the writers log and carry on from. This is a defect in the caller,
    and nothing was sent to the graph.
    """


# Same detector the execution point uses to route reads (kept here so this
# module has no import from the graph service).
_WRITE_CLAUSE_RE = re.compile(
    r"\b(CREATE|MERGE|SET|DELETE|REMOVE|DROP|FOREACH)\b"
    r"|createNodeIndex|createIndex|dropNodeIndex|dropIndex",
    re.IGNORECASE,
)

# `(var:Label` / `(:Label` / `(var:A:B`. A property map `(a {key: $x})` has no
# colon directly after the variable, so it is not read as a label.
_NODE_LABELS_RE = re.compile(r"\(\s*(?:[A-Za-z_]\w*)?\s*((?::\s*[A-Za-z_]\w*\s*)+)")
# `[var:TYPE` / `[:TYPE` / `[:A|B` / `[:A|:B`.
_RELATIONSHIP_RE = re.compile(
    r"\[\s*(?:[A-Za-z_]\w*)?\s*:\s*([A-Za-z_]\w*(?:\s*\|\s*:?\s*[A-Za-z_]\w*)*)"
)
_NAME_RE = re.compile(r"[A-Za-z_]\w*")


def is_write_statement(cypher: str) -> bool:
    return bool(_WRITE_CLAUSE_RE.search(cypher or ""))


def statement_labels(cypher: str) -> Set[str]:
    """Every node label a statement names."""
    labels: Set[str] = set()
    for group in _NODE_LABELS_RE.findall(cypher or ""):
        labels.update(_NAME_RE.findall(group))
    return labels


def statement_relationships(cypher: str) -> Set[str]:
    """Every relationship type a statement names."""
    types: Set[str] = set()
    for group in _RELATIONSHIP_RE.findall(cypher or ""):
        types.update(_NAME_RE.findall(group))
    return types


def assert_layer_write(cypher: str, layer: GraphLayer) -> None:
    """Raise ``GraphLayerViolation`` unless a write stays inside ``layer``.

    A write must name at least one label or relationship type of its layer and
    none of any other. A statement that names nothing (``MATCH (n) SET ...``)
    could reach either layer, so it is refused as well. Reads pass.
    """
    if not is_write_statement(cypher):
        return
    layer = GraphLayer(layer)
    labels = statement_labels(cypher)
    relationships = statement_relationships(cypher)
    foreign_labels = sorted(labels - LAYER_NODE_LABELS[layer])
    foreign_relationships = sorted(relationships - LAYER_RELATIONSHIPS[layer])
    if foreign_labels or foreign_relationships:
        raise GraphLayerViolation(
            f"A {layer.value} graph write may not name "
            f"labels {foreign_labels} or relationships {foreign_relationships}: "
            "they are not part of that layer. Nothing was written."
        )
    if not labels and not relationships:
        raise GraphLayerViolation(
            f"A {layer.value} graph write names no label or relationship of its "
            "layer, so it could reach either layer. Nothing was written."
        )

"""The graph keeps the contract and the correspondence layer apart on write.

One FalkorDB graph holds both layers. The contract layer (contract, document,
section and clause nodes) is written from Contract Upload after extraction and
review; the correspondence layer (letter nodes and their reply and citation
edges) is written from Document Upload. A statement issued for one layer must
not be able to create, change or delete anything of the other, and that is
enforced where every statement is executed, not left to each writer.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from rbac_backend.graph.graph_ingestion_service import GraphIngestionService
from rbac_backend.models.contract_clause import ContractClause
from rbac_backend.services.contract_clause.graph_service import ClauseGraphService
from rbac_backend.services.contract_graph_service import (
    ClauseGraphPayload,
    ContractGraphService,
    DocumentGraphPayload,
)
from rbac_backend.services.falkor_graph_service import FalkorGraphConfig, FalkorGraphService
from rbac_backend.services.graph_layers import (
    GraphLayer,
    GraphLayerViolation,
    assert_layer_write,
    statement_labels,
    statement_relationships,
)

BACKEND = Path(__file__).resolve().parents[1]


class _RecordingClient:
    def __init__(self) -> None:
        self.statements: List[str] = []

    def ping(self) -> bool:
        return True

    def execute_command(self, command: str, graph: str, query: str, *_args: Any) -> list:
        self.statements.append(query)
        return []


def _service() -> Tuple[FalkorGraphService, _RecordingClient]:
    service = FalkorGraphService(
        FalkorGraphConfig(host="localhost", port=6379, password=None, graph_name="test", enabled=True, cleanup=True)
    )
    client = _RecordingClient()
    service._client = client  # type: ignore[assignment]
    return service, client


# --- reading a statement ----------------------------------------------------


def test_labels_and_relationships_are_read_from_a_statement() -> None:
    cypher = (
        "MATCH (src:Letter {normCode: $a}), (dst:Letter {normCode: $b}) "
        "MERGE (src)-[e:CITES {owner_document_id: $o}]->(dst) SET e.updatedAt = $t"
    )
    assert statement_labels(cypher) == {"Letter"}
    assert statement_relationships(cypher) == {"CITES"}


def test_a_property_map_is_not_read_as_a_label() -> None:
    cypher = "MATCH (a {key: $from}) MATCH (b {key: $to}) MERGE (a)-[:HAS_CLAUSE]->(b)"
    assert statement_labels(cypher) == set()
    assert statement_relationships(cypher) == {"HAS_CLAUSE"}


# --- the rule -----------------------------------------------------------------


@pytest.mark.parametrize(
    "cypher",
    [
        "MERGE (c:Clause {clause_node_id: $id}) SET c.text_content = $text",
        "MATCH (c:Clause {clause_number: $n}) DETACH DELETE c",
        "MATCH (l:Letter {normCode: $n}) MERGE (c:Clause {key: $k}) MERGE (l)-[:CITES]->(c)",
        "MATCH (l:Letter {normCode: $n}), (c:Clause {key: $k}) MERGE (c)-[:MODIFIED_BY]->(l)",
        "MATCH (d:Document {doc_id: $d}) SET d.title = $t",
        "MERGE (c:Contract {key: $k}) SET c.project_id = $p",
        "MATCH (s:Section)-[r:HAS_CLAUSE]->(c) DELETE r",
    ],
)
def test_a_correspondence_write_cannot_touch_the_contract_layer(cypher: str) -> None:
    with pytest.raises(GraphLayerViolation):
        assert_layer_write(cypher, GraphLayer.CORRESPONDENCE)


@pytest.mark.parametrize(
    "cypher",
    [
        "MERGE (l:Letter {normCode: $n}) SET l.code = $c",
        "MATCH (l:Letter {normCode: $n}) DETACH DELETE l",
        "MATCH (d:Document {doc_id: $d}) MERGE (d)-[:CITES]->(l:Letter {normCode: $n})",
    ],
)
def test_a_contract_write_cannot_touch_the_correspondence_layer(cypher: str) -> None:
    with pytest.raises(GraphLayerViolation):
        assert_layer_write(cypher, GraphLayer.CONTRACT_AUTHORITY)


@pytest.mark.parametrize(
    "cypher",
    [
        "MATCH (n) DETACH DELETE n",
        "MATCH (n {key: $k}) SET n.title = $t",
        "MATCH (n) WHERE n.clause_number = $c SET n.text_content = $t",
    ],
)
def test_a_layer_write_that_names_no_label_is_refused(cypher: str) -> None:
    """A statement that names nothing of its layer could reach either layer."""
    for layer in GraphLayer:
        with pytest.raises(GraphLayerViolation):
            assert_layer_write(cypher, layer)


def test_reads_are_not_fenced() -> None:
    """Both layers are read together; only writes are kept apart."""
    assert_layer_write(
        "MATCH (l:Letter)-[:CITES]->(m:Letter), (c:Clause) RETURN l, m, c",
        GraphLayer.CORRESPONDENCE,
    )


# --- the execution point --------------------------------------------------------


def test_the_execution_point_refuses_before_anything_is_sent() -> None:
    service, client = _service()
    with pytest.raises(GraphLayerViolation):
        service._execute(
            "MERGE (c:Clause {clause_node_id: $id}) SET c.text_content = $text",
            {"id": "x", "text": "changed by a letter"},
            layer=GraphLayer.CORRESPONDENCE,
        )
    assert client.statements == []


def test_letter_ingestion_writes_only_the_correspondence_layer() -> None:
    service, client = _service()
    service.upsert_letter_with_refs(
        {"code": "ABC/001", "subject": "Notice under Clause 20.1"},
        [{"code": "ABC/000", "type": "REPLIES_TO"}, {"code": "XYZ/9", "type": "CITES"}],
        cleanup=True,
        owner_document_id="doc-1",
    )
    service.delete_letter("ABC/001")
    assert client.statements, "the letter writer issued no statement"
    for statement in client.statements:
        assert statement_labels(statement) <= {"Letter"}, statement
        assert statement_relationships(statement) <= {"REPLIES_TO", "CITES"}, statement


def test_a_letter_that_cites_a_clause_changes_no_contract_node() -> None:
    """Document Upload of a letter citing clauses: nothing of the contract layer."""
    service, client = _service()
    ingestion = GraphIngestionService(falkor=service)

    class _Metadata:
        letter_no = "ABC/002"
        subject = "Claim under Sub-Clause 20.1"
        date = None
        contractual_clauses = ["20.1", "8.4"]
        references: List[str] = []

    ingestion.sync_document_to_falkor(
        "doc-2",
        {
            "_id": "doc-2",
            "organization_id": "org-1",
            "project_id": "proj-1",
            "uploadType": "incoming",
            "processing_status": "completed",
            "lifecycle_state": "active",
            "references": [{"letterNo": "ABC/001", "type": "REPLIES_TO"}],
        },
        _Metadata(),
        "incoming",
        raise_on_error=True,
    )
    for statement in client.statements:
        assert statement_labels(statement) <= {"Letter"}, statement


def test_contract_ingestion_writes_only_the_contract_layer() -> None:
    service, client = _service()
    ContractGraphService(falkor=service).upsert_contract_graph(
        DocumentGraphPayload(
            doc_id="vol-2",
            title="Vol-2 GCC & SCC.pdf",
            version=None,
            organization_id="org-1",
            project_id="proj-1",
            section_type="gcc",
            priority=1,
        ),
        [
            ClauseGraphPayload(
                clause_id="c-1",
                clause_number="20.1",
                title="Contractor's Claims",
                text_content="text",
                page_number=80,
                section_type="gcc",
                priority=1,
                is_active=True,
            )
        ],
    )
    writes = [s for s in client.statements if "MERGE" in s]
    assert writes, "the contract writer issued no statement"
    for statement in client.statements:
        assert "Letter" not in statement_labels(statement), statement


async def test_the_clause_graph_refuses_a_statement_outside_the_contract_layer() -> None:
    executed: List[str] = []

    def run(cypher: str, params: Optional[Dict[str, Any]] = None) -> None:
        executed.append(cypher)

    clause = ContractClause(
        clause_uid="u-1",
        org_id="org-1",
        project_id="proj-1",
        contract_id="contract-1",
        document_id="vol-2",
        document_title="Vol-2",
        document_type="GCC",
        clause_no="20.1",
        clause_title="Contractor's Claims",
        text="text",
    )
    service = ClauseGraphService()
    assert await service.sync([clause], executor=run) > 0
    for statement in executed:
        assert_layer_write(statement, GraphLayer.CONTRACT_AUTHORITY)

    class _Tampered(ClauseGraphService):
        @staticmethod
        def to_statements(model: Any) -> List[Tuple[str, Dict[str, Any]]]:
            return [("MERGE (l:Letter {normCode: $n}) SET l.code = $n", {"n": "x"})]

    executed.clear()
    with pytest.raises(GraphLayerViolation):
        await _Tampered().sync([clause], executor=run)
    assert executed == []


# --- every production statement declares itself ---------------------------------

_GRAPH_MODULES = (
    "services/falkor_graph_service.py",
    "services/contract_graph_service.py",
    "routers/storage_sync.py",
)


def test_every_graph_statement_in_production_code_is_a_read_or_names_its_layer() -> None:
    """A new writer cannot be added without saying which layer it writes."""
    missing: List[str] = []
    for relative in _GRAPH_MODULES:
        tree = ast.parse((BACKEND / relative).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (isinstance(func, ast.Attribute) and func.attr == "_execute"):
                continue
            keywords = {kw.arg: kw.value for kw in node.keywords}
            is_read = isinstance(keywords.get("read_only"), ast.Constant) and keywords["read_only"].value is True
            if "layer" not in keywords and not is_read:
                missing.append(f"{relative}:{node.lineno}")
    assert not missing, f"graph statements with neither layer= nor read_only=True: {missing}"


# --- every node and relationship says which layer it belongs to -----------------


def _sets_layer(statement: str, value: str) -> bool:
    return "graph_layer" in statement and value in statement


def test_letter_nodes_and_edges_are_marked_as_correspondence() -> None:
    service, client = _service()
    service.upsert_letter_with_refs(
        {"code": "ABC/001"},
        [{"code": "ABC/000", "type": "REPLIES_TO"}, {"code": "XYZ/9", "type": "CITES"}],
        cleanup=False,
        owner_document_id="doc-1",
    )
    merges = [s for s in client.statements if "MERGE" in s]
    assert len(merges) == 5  # the letter, two cited letters, two edges
    for statement in merges:
        assert _sets_layer(statement, GraphLayer.CORRESPONDENCE.value), statement
        assert GraphLayer.CONTRACT_AUTHORITY.value not in statement


def test_contract_nodes_and_edges_are_marked_as_contract_authority() -> None:
    service, client = _service()
    ContractGraphService(falkor=service).upsert_contract_graph(
        DocumentGraphPayload(
            doc_id="vol-2", title="Vol-2", version=None, organization_id="org-1",
            project_id="proj-1", section_type="gcc", priority=1,
        ),
        [
            ClauseGraphPayload(
                clause_id="c-1", clause_number="20.1", title="Claims", text_content="t",
                page_number=80, section_type="gcc", priority=1, is_active=True,
            )
        ],
    )
    merges = [s for s in client.statements if "MERGE" in s]
    assert len(merges) == 5  # document, section, clause and the two edges
    for statement in merges:
        assert _sets_layer(statement, GraphLayer.CONTRACT_AUTHORITY.value), statement


def test_the_clause_graph_marks_nodes_and_amendment_edges() -> None:
    clauses = [
        ContractClause(
            clause_uid=f"u-{no}", org_id="org-1", project_id="proj-1", contract_id="contract-1",
            document_id="vol-2", document_type=kind, clause_no=no, text="t",
        )
        for no, kind in (("20.1", "GCC"), ("20.1", "SCC"))
    ]
    service = ClauseGraphService()
    model = service.build_graph(
        clauses,
        [{"applicable_clause_id": "u-20.1", "base_clause_no": "20.1", "modification_type": "replace"}],
    )
    statements = service.to_statements(model)
    assert any("MODIFIED_BY" in cypher for cypher, _ in statements)
    for cypher, params in statements:
        if "props" in params:
            assert params["props"]["graph_layer"] == GraphLayer.CONTRACT_AUTHORITY.value
        else:
            assert "graph_layer" in cypher and params["layer"] == GraphLayer.CONTRACT_AUTHORITY.value

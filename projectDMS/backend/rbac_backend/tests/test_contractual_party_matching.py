"""Matching a letter's sender and recipient to the project's contractual parties, and their graph plan.

Every name here is invented for the test. What it pins:

* a registered name, short name, abbreviation or alias of exactly one party
  resolves to it, whatever the case, punctuation or company suffix;
* a near spelling (scan damage, a missing word, moved spaces) is only
  proposed: it names candidates and no party;
* a name registered for two parties, and two equally close parties, are
  proposed with both, never decided;
* an email domain can support a proposal and can never resolve a party;
* role words ("The Employer", "Contractor") on a sender line resolve nothing:
  a role comes only from the party record;
* the role is the one in force on the letter's date; a date outside every
  recorded appointment is flagged, not guessed;
* the original text is returned untouched;
* the same company in two projects is two party nodes with two roles;
* a party node and its edges never carry an account, an account's role or the
  represented party, and every statement stays inside the correspondence layer.
"""

from __future__ import annotations

from typing import Any, Dict, List

from bson import ObjectId

from rbac_backend.services.contractual_parties import matching, party_graph
from rbac_backend.services.contractual_parties.matching import MATCHED, PROPOSED, UNRESOLVED, identify
from rbac_backend.services.event_register.statements import resolve_party
from rbac_backend.services.graph_layers import GraphLayer, assert_layer_write

PARTIES: List[Dict[str, Any]] = [
    {"party_key": "northbank-riverside-jv", "party_label": "Northbank-Riverside India Metro Joint Venture",
     "party_role": "contractor", "short_name": "NB-RS JV", "abbreviation": "NRJV",
     "aliases": ["Northbank Riverside JV", "M/s Northbank-Riverside JV"], "review_state": "reviewed",
     "email_domains": ["nbrs-jv.example"]},
    {"party_key": "state-metro-rail", "party_label": "State Metro Rail Corporation Limited", "party_role": "employer",
     "abbreviation": "SMRC", "aliases": ["State Metro Rail Corporation"], "review_state": "reviewed"},
    {"party_key": "alpine-delta-jv", "party_label": "Alpine-Delta JV", "party_role": "general_consultant",
     "aliases": ["General Consultant", "Alpine Delta Joint Venture"], "review_state": "reviewed",
     "appointments": [
         {"appointment_id": "a1", "role": "general_consultant", "effective_from": "2024-01-01", "effective_to": None},
         {"appointment_id": "a2", "role": "engineers_representative", "effective_from": "2025-06-01",
          "effective_to": "2026-05-31", "authority": "Sub-Clause 3.2 delegation, excluding determinations"},
     ]},
]


def test_every_registered_name_resolves_to_the_same_party() -> None:
    for text in ("Northbank-Riverside India Metro Joint Venture", "M/S. NORTHBANK RIVERSIDE JV", "nb-rs jv", "NRJV",
                 "Northbank Riverside JV Pvt. Ltd."):
        found = identify(text, PARTIES)
        assert (found["state"], found["party_key"], found["party_role"]) == (MATCHED, "northbank-riverside-jv", "contractor"), text
        assert found["original"] == text
    assert identify("SMRC", PARTIES)["party_key"] == "state-metro-rail"


def test_a_near_spelling_is_proposed_and_names_no_party() -> None:
    for text in ("Northbank-Riverslde India Metro Joint Venture",   # scan damage
                 "Northbank Riverside India Metro JV",               # words dropped
                 "State Metro Rail Corp0ration Limited",
                 "Alpine Delta Joint Ventur"):
        found = identify(text, PARTIES)
        assert found["state"] == PROPOSED, (text, found)
        assert found["party_key"] is None and found["party_role"] == "unidentified"
        assert len(found["candidates"]) == 1 and found["candidates"][0]["score"] < 1.0


def test_moved_spaces_are_a_proposal_not_a_match() -> None:
    found = identify("North bank Riverside JV", PARTIES)
    assert found["state"] == PROPOSED and found["candidates"][0]["party_key"] == "northbank-riverside-jv"


def test_an_unknown_name_and_a_role_word_resolve_nothing() -> None:
    for text in ("Blue Harbour Contractors", "The Employer", "Contractor", "Engineer", "Project Director", "", None):
        found = identify(text, PARTIES)
        assert found["state"] == UNRESOLVED and found["party_key"] is None, text
    assert identify(None, PARTIES)["flags"] == ["no_name_on_document"]


def test_a_name_two_parties_answer_to_is_put_to_a_person() -> None:
    twice = PARTIES + [{"party_key": "other", "party_label": "Other Consultants", "party_role": "engineer",
                        "aliases": ["General Consultant"], "review_state": "reviewed"}]
    found = identify("General Consultant", twice)
    assert found["state"] == PROPOSED and found["party_key"] is None
    assert {row["party_key"] for row in found["candidates"]} == {"alpine-delta-jv", "other"}
    assert "ambiguous_party" in found["flags"]
    # The statement rules agree: two parties, so nobody.
    party, flags = resolve_party("General Consultant", twice)
    assert party["party_key"] is None and flags == ["ambiguous_party"]


def test_an_email_domain_supports_a_proposal_only() -> None:
    found = identify("Site Office <pm@nbrs-jv.example>", PARTIES)
    assert found["state"] == PROPOSED and found["method"] == "email_domain"
    assert found["candidates"][0]["party_key"] == "northbank-riverside-jv" and found["party_key"] is None
    assert identify("someone@elsewhere.example", PARTIES)["state"] == UNRESOLVED


def test_the_role_is_the_one_in_force_on_the_letters_date() -> None:
    gc = PARTIES[2]
    assert matching.role_on(gc, "2024-03-01") == ("general_consultant", [])
    assert [row["role"] for row in matching.roles_on(gc, "2025-07-01")] == ["general_consultant", "engineers_representative"]
    assert [row["role"] for row in matching.roles_on(gc, "2026-07-01")] == ["general_consultant"]
    # Before any recorded appointment: the role is not assumed from a later period.
    role, flags = matching.role_on(gc, "2023-05-01")
    assert role == "general_consultant" and flags == ["outside_appointment_dates"]
    assert "outside_appointment_dates" in identify("Alpine-Delta JV", PARTIES, on="2023-05-01")["flags"]
    # A party whose only appointment in force is not its primary role takes the appointed one.
    only = {**gc, "party_role": "engineer", "appointments": [gc["appointments"][1]]}
    assert matching.role_on(only, "2025-07-01") == ("engineers_representative", [])


def test_an_unreviewed_or_inactive_party_is_matched_and_flagged() -> None:
    rows = [{**PARTIES[0], "review_state": "unreviewed"}, {**PARTIES[1], "active": False}]
    assert "party_role_unreviewed" in identify("NRJV", rows)["flags"]
    assert "party_inactive" in identify("SMRC", rows)["flags"]
    assert "role_not_set" in identify("X Co", [{"party_key": "x", "party_label": "X Co", "party_role": "unidentified"}])["flags"]


def test_a_merged_record_answers_to_no_name_in_the_statement_rules() -> None:
    rows = [{"party_key": "old", "party_label": "Northbank JV (old entry)", "party_role": "unidentified",
             "merged_into_party_key": "northbank-riverside-jv"}, PARTIES[0]]
    party, _ = resolve_party("Northbank JV (old entry)", rows)
    assert party["party_key"] is None
    # A party a person confirmed for the letter is used whatever the sender text says.
    party, flags = resolve_party("illegible", rows, "northbank-riverside-jv")
    assert (party["party_key"], party["party_role"], flags) == ("northbank-riverside-jv", "contractor", [])


def test_the_same_company_is_a_separate_party_with_its_own_role_in_each_project() -> None:
    here = party_graph.plan_parties([PARTIES[0]], organization_id="org-a", project_id="p1")
    there = party_graph.plan_parties([{**PARTIES[0], "party_role": "employer"}], organization_id="org-a", project_id="p2")
    a, b = here[0][1]["props"], there[0][1]["props"]
    assert a["key"] != b["key"] and (a["contractual_role"], b["contractual_role"]) == ("contractor", "employer")
    assert a["project_id"] == "p1" and b["project_id"] == "p2"


def test_the_graph_plan_keeps_party_person_role_and_letter_apart() -> None:
    people = [{"representative_id": "r1", "name": "A. Example", "designation": "Project Director",
               "authority": "Signs notices under Sub-Clause 1.3", "effective_from": "2025-01-01"}]
    parties = [{**PARTIES[0], "representatives": people}, PARTIES[2],
               {"party_key": "gone", "party_label": "Gone", "party_role": "other", "merged_into_party_key": "alpine-delta-jv"}]
    letter = ObjectId()
    documents = [{"_id": letter, "letterNoNormalized": "NRJV-117", "party_identification": {
        "sender": {"state": "matched", "party_key": "northbank-riverside-jv", "original": "M/S. NORTHBANK RIVERSIDE JV",
                   "party_role": "contractor", "decided_by": "rule", "method": "registered_name"},
        "recipient": {"state": "proposed", "party_key": None, "original": "Alpine Delta Joint Ventur"}}}]
    statements = (party_graph.plan_parties(parties, organization_id="o", project_id="p")
                  + party_graph.plan_documents(documents, organization_id="o", project_id="p"))
    for cypher, params in statements:
        assert_layer_write(cypher, GraphLayer.CORRESPONDENCE)
        assert not party_graph.FORBIDDEN_PROPERTIES & set((params.get("props") or {}).keys())
    text = " ".join(cypher for cypher, _ in statements)
    nodes = [params["props"] for cypher, params in statements if cypher.startswith("MERGE (p:Party")]
    assert [node["party_key"] for node in nodes] == ["northbank-riverside-jv", "alpine-delta-jv"]   # the merged one has none
    assert nodes[1]["appointed_roles"] == ["general_consultant", "engineers_representative"]
    acts = [params["props"] for cypher, params in statements if "ACTS_FOR" in cypher]
    assert acts[0]["delegated_authority"] == "Signs notices under Sub-Clause 1.3"
    sent = [params for cypher, params in statements if "MERGE (l)-[e:SENT_BY" in cypher]
    assert len(sent) == 1 and sent[0]["props"]["as_written"] == "M/S. NORTHBANK RIVERSIDE JV"
    assert sent[0]["props"]["owner_document_id"] == str(letter)
    # A proposal is not an edge.
    assert "MERGE (l)-[e:ADDRESSED_TO" not in text
    # The document's earlier edges are removed first, by their owner only.
    assert statements[len(party_graph.plan_parties(parties, organization_id="o", project_id="p"))][1] == {"owner": str(letter)}


def test_the_register_layer_attaches_its_own_edge_to_a_party_it_does_not_create() -> None:
    from rbac_backend.services.event_register.register_graph import _party_edge

    statements = _party_edge("EventDevelopment", "o:p:development:d1", "STATED_BY", "northbank-riverside-jv", "o", "p")
    for cypher, _ in statements:
        assert_layer_write(cypher, GraphLayer.EVENT_REGISTER)
    assert statements[1][1]["party"] == party_graph.party_key("o", "p", "northbank-riverside-jv")
    assert "Party" not in statements[1][0] and statements[1][1]["props"]["nature"] == "attribution"
    assert len(_party_edge("EventDevelopment", "k", "STATED_BY", None, "o", "p")) == 1

"""Statement-to-event matching and the pilot allow-list, without a database."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

from rbac_backend.services.event_register import matching, scope


def _statement(proposition: str, **fields):
    return {"proposition": proposition, "kind": "position", "citation": {"document_id": "L9"}, **fields}


def _profile(event_uuid: str, title: str, statements=(), documents=("L1",)):
    developments = [
        {"assertion_id": f"a{n}", "citation": {"document_id": doc}, "development_date": "2026-03-05"}
        for n, doc in enumerate(documents)
    ]
    assertions = {f"a{n}": s for n, s in enumerate(statements)}
    return matching.profile_of({"event_uuid": event_uuid, "title": title}, developments, assertions)


HANDOVER = "Late handover of the Station 4 work area"


def test_a_cited_document_alone_never_attaches_a_statement():
    profile = _profile("e1", HANDOVER, [_statement(HANDOVER, issue_codes=["access.handover"])])
    unrelated = matching.statement_features(_statement(
        "Contractor requests release of retention money", references=[{"document_id": "L1"}]))
    value, reasons, attachable = matching.score(unrelated, profile)
    assert "cites a document that supports the event" in reasons and not attachable
    decision = matching.decide(unrelated, [profile])
    assert decision.event_uuid is None and decision.flags == ()  # too weak even to be a candidate


def test_content_of_the_statement_itself_attaches_it():
    profile = _profile("e1", HANDOVER, [_statement(HANDOVER, issue_codes=["access.handover"])])
    same = matching.statement_features(_statement(
        "Further delay from late handover of the Station 4 work area", issue_codes=["access.handover"],
        references=[{"document_id": "L1"}]))
    decision = matching.decide(same, [profile])
    assert decision.event_uuid == "e1" and decision.score >= matching.ATTACH_AT
    assert decision.as_record()["matcher"] == matching.MATCHER_VERSION


def test_the_same_linked_record_attaches_even_in_different_words():
    claim = [{"target_type": "claim", "target_id": "CL-7"}]
    profile = _profile("e1", HANDOVER, [_statement(HANDOVER, references=claim, issue_codes=["access.handover"])])
    statement = matching.statement_features(_statement(
        "Engineer rejects the Contractor's submission", references=claim, issue_codes=["access.handover"]))
    assert matching.decide(statement, [profile]).event_uuid == "e1"


def test_different_numbered_particulars_keep_two_matters_apart():
    profile = _profile("e1", HANDOVER, [_statement(HANDOVER, issue_codes=["access.handover"])])
    other_station = matching.statement_features(_statement(
        "Late handover of the Station 7 work area", issue_codes=["access.handover"]))
    decision = matching.decide(other_station, [profile])
    assert decision.event_uuid is None and decision.flags == ("possible_duplicate",)
    assert decision.candidates[0]["event_uuid"] == "e1"
    # A year or the number of a named clause is not a particular.
    features = matching.statement_features(_statement(
        "Notice under Sub-Clause 20.1 given in 2026", clause_mentions=[{"clause_no": "20.1"}]))
    assert features["particulars"] == frozenset()


def test_a_tie_between_two_events_attaches_to_neither():
    first = _profile("e1", "Late handover of work area", [_statement("x", issue_codes=["access.handover"])])
    second = _profile("e2", "Late handover of work area", [_statement("x", issue_codes=["access.handover"])])
    torn = matching.statement_features(_statement("Late handover of work area", issue_codes=["access.handover"]))
    decision = matching.decide(torn, [first, second])
    assert decision.event_uuid is None and "possible_duplicate" in decision.flags and len(decision.candidates) == 2


def test_no_candidate_opens_a_new_event_without_a_flag():
    decision = matching.decide(matching.statement_features(_statement("Anything")), [])
    assert decision.event_uuid is None and decision.flags == () and decision.candidates == ()


def test_the_date_of_a_development_prefers_when_it_happened_and_says_which_date_it_is():
    occurred = {"dates": [{"date_type": "document", "value": "2026-03-05"},
                          {"date_type": "occurrence", "value": "2026-03-01"}]}
    assert matching.development_date(occurred, "2026-03-05") == {
        "development_date": date(2026, 3, 1), "date_type": "occurrence", "document_date": date(2026, 3, 5), "flags": []}
    undated = matching.development_date({"dates": []}, "2026-03-05")
    assert undated["development_date"] == date(2026, 3, 5) and undated["date_type"] == "document"
    two = {"dates": [{"date_type": "occurrence", "value": "2026-03-01"}, {"date_type": "occurrence", "value": "2026-03-09"}]}
    assert matching.development_date(two)["flags"] == ["ambiguous_date"]
    assert matching.development_date({"dates": []}) == {
        "development_date": None, "date_type": None, "document_date": None, "flags": []}


def test_the_kind_of_development_is_read_from_the_statement():
    assert matching.development_kind({"event_type": "notice_of_claim"}) == "claim_submission"
    assert matching.development_kind({"event_type": "engineer_determination"}) == "determination"
    assert matching.development_kind({"stance": "notifies"}) == "notice"
    assert matching.development_kind({"stance": "denies"}) == "response"
    assert matching.development_kind({"kind": "record"}) == "occurrence"
    assert matching.development_kind({"kind": "position"}) == "other"


def test_the_allow_list_decides_which_projects_are_processed_and_read():
    def settings(enabled: bool, scopes: str):
        return SimpleNamespace(EVENT_REGISTER_ENABLED=enabled, EVENT_REGISTER_SCOPES=scopes)

    assert scope.listed_scopes(" org-a:p1 , org-b:p2,bad, ") == (False, frozenset({("org-a", "p1"), ("org-b", "p2")}))
    # Empty list: nothing is processed anywhere, even with the switch on.
    assert not scope.processing_allowed("org-a", "p1", settings(True, ""))
    assert scope.processing_allowed("org-a", "p1", settings(True, "org-a:p1"))
    assert not scope.processing_allowed("org-a", "p2", settings(True, "org-a:p1"))
    assert not scope.processing_allowed("org-b", "p1", settings(True, "org-a:p1"))
    assert not scope.processing_allowed("org-a", "p1", settings(False, "*"))
    assert scope.processing_allowed("org-z", "p9", settings(True, "*"))
    assert not scope.processing_allowed("", "p1", settings(True, "*"))
    # Reading: a listed pilot hides every other project; an empty list restricts nothing.
    assert scope.reading_allowed("org-a", "p1", settings(True, "org-a:p1"))
    assert not scope.reading_allowed("org-a", "p2", settings(True, "org-a:p1"))
    assert scope.reading_allowed("org-a", "p2", settings(True, ""))


# What the first trial on real letters showed. The wording is invented.
def _meeting(proposition: str, day: str = "2026-05-14", **fields):
    return _statement(proposition, event_type="meeting", dates=[{"date_type": "occurrence", "value": day}], **fields)


def _event(category: str, statement):
    return matching.profile_of(
        {"event_uuid": "e1", "title": statement["proposition"], "category": category},
        [{"assertion_id": "a0", "citation": {"document_id": "L1"}, "development_date": "2026-05-14"}], {"a0": statement})


def test_the_issue_of_a_letter_is_never_joined_with_another_event():
    issued = _statement("Contractor issued letter ABC/KN/2026/117", kind="record", event_type="letter_issued")
    profile = _event("letter_issued", issued)
    assert matching.decide(matching.statement_features(issued), [profile]).event_uuid is None
    # And nothing else is attached to it, however alike the words are.
    alike = matching.statement_features(_statement("Contractor issued letter ABC/KN/2026/117", event_type="letter"))
    decision = matching.decide(alike, [profile])
    assert decision.event_uuid is None and decision.candidates == ()


def test_two_accounts_of_a_meeting_on_one_date_are_one_event_and_another_date_is_another():
    profile = _event("meeting", _meeting("Contractor states: a meeting was held on 14.05.2026 on invitation"))
    told = "Employer states: the parties met and a meeting was held on 14.05.2026 at the site office"
    assert matching.decide(matching.statement_features(_meeting(told)), [profile]).event_uuid == "e1"
    later = matching.statement_features(_meeting(told.replace("14.05", "21.05"), "2026-05-21"))
    assert matching.decide(later, [profile]).event_uuid is None


def test_a_cited_memorandum_or_an_earlier_meeting_does_not_date_the_position():
    cited = _statement("Contractor disputes the Memorandum dated 03.06.2024",
                       dates=[{"date_type": "document", "value": "2024-06-03", "text_as_written": "03.06.2024"}])
    assert matching.development_date(cited, "2026-06-01")["development_date"] == date(2026, 6, 1)
    told = [{"date_type": "occurrence", "value": "2026-05-14", "text_as_written": "14.05.2026"}]
    conveyed = _statement("Employer notifies: with reference to the discussions held on 14.05.2026, conveys its decision", dates=told)
    assert matching.development_date(conveyed, "2026-06-01")["date_type"] == "document"
    stopped = _statement("Contractor alleges: work was stopped on 14.05.2026", dates=told)
    assert matching.development_date(stopped, "2026-06-01")["development_date"] == date(2026, 5, 14)
    met = _meeting("Employer states: a meeting was held on 14.05.2026")
    met["dates"] = told
    assert matching.development_date(met, "2026-06-01")["development_date"] == date(2026, 5, 14)


def test_a_title_ends_at_a_word():
    title = matching.event_title({"proposition": "Contractor alleges: " + "delayed handover " * 20})
    assert len(title) <= 161 and title.endswith(("delayed…", "handover…"))
    assert matching.event_title({"proposition": "Contractor alleges: a short matter"}) == "Contractor alleges: a short matter"

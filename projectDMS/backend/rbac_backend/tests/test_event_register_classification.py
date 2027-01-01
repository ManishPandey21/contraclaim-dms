"""Classification of register events from a letter's extracted metadata: the rules, without a database.

What it pins: a placeholder is not a value; the value most letters agree on is
suggested and a person's correction on the letter outranks it; a person's value
on the event and a reviewed event are never overwritten; responsibility is kept
only as what one letter was read as alleging; and nothing storable says who is
responsible.
"""

from __future__ import annotations

from rbac_backend.models.event_register import assert_storable
from rbac_backend.services.event_register import classification as c


def _letter(document_id: str, date: str = "2026-03-05", **fields):
    return c.letter_reading({"_id": document_id, "date": date, **fields})


def test_placeholders_are_not_values_and_an_empty_letter_gives_no_reading():
    assert _letter("L1", asset_type="N/A", location="Not specified", issue_nature=" ", claim_category=None) is None
    reading = _letter("L1", asset_type="  Tunnel ", metadata={"location": "Kanpur", "responsibility": "Employer"})
    assert reading["values"] == {
        "asset_type": {"value": "Tunnel", "basis": c.BASIS_EXTRACTED},
        "location": {"value": "Kanpur", "basis": c.BASIS_EXTRACTED},
    }
    assert reading["responsibility_as_read_from_letter"] == {"value": "Employer", "basis": c.BASIS_EXTRACTED}
    assert_storable(reading)


def test_a_correction_on_the_letter_is_marked_and_outranks_the_count():
    letters = [
        _letter("L1", asset_type="Tunnel"), _letter("L2", "2026-03-06", asset_type="tunnel"),
        _letter("L3", "2026-03-07", asset_type="Viaduct", human_edited_fields=["asset_type"]),
    ]
    field = c.summarise(letters)["asset_type"]
    assert field["value"] == "Viaduct" and field["basis"] == c.BASIS_CORRECTED
    assert field["other_values"] == ["Tunnel"] and field["letters_with_a_value"] == 3
    assert c.summarise(letters[:2])["asset_type"] == {
        "value": "Tunnel", "letters_agreeing": 2, "letters_with_a_value": 2, "basis": c.BASIS_EXTRACTED,
        "other_values": []}


def test_a_persons_value_and_a_reviewed_event_are_left_as_they_are():
    reading = _letter("L1", asset_type="Tunnel", location="Kanpur", alleged_responsibility="Employer")
    held = {"location": "Shaft 3", "human_edited_fields": ["location"], "review_flags": ["possible_duplicate"]}
    decided = c.decide(held, "L1", reading)
    assert decided["set"]["asset_type"] == "Tunnel" and "location" not in decided["set"]
    assert decided["set"]["classification"]["applied"] == ["asset_type"]
    assert decided["review_flags"] == ["possible_duplicate"]  # flags of other kinds are kept

    reviewed = c.decide({"review_state": "reviewed"}, "L1", reading)
    assert set(reviewed["set"]) == {"classification"} and reviewed["set"]["classification"]["applied"] == []

    # Nothing of the event itself says who is responsible, and the whole change is storable.
    assert not [name for name in decided["set"] if "responsib" in name]
    assert "alleged_responsibility" not in decided["set"]["classification"]["fields"]
    assert_storable(decided["set"])


def test_a_letter_that_leaves_an_event_takes_what_it_filled_with_it():
    event = {"review_flags": []}
    first = c.decide(event, "L1", _letter("L1", asset_type="Tunnel"))
    event = {**event, **first["set"], "review_flags": first["review_flags"]}
    assert c.decide(event, "L1", _letter("L1", asset_type="Tunnel")) is None  # the same reading changes nothing
    gone = c.decide(event, "L1", None)
    assert gone["set"] == {"asset_type": None, "classification": None}


def test_a_suggested_event_must_read_like_the_title_and_a_claim_category_must_name_a_claim():
    assert c.reads_like("Appointment of Sole Conciliator", "Appointment of the sole conciliator by the Employer")
    assert not c.reads_like("Appointment of Sole Conciliator", "Appointment of the Engineer's Representative")
    assert not c.reads_like("Delay", "Delay")
    assert c.is_claim_related("Extension of Time") and not c.is_claim_related("Not claim related")
    assert not c.is_claim_related(None)

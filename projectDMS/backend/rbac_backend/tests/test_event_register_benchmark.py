"""The benchmark's measures, on small hand-made placements."""

from __future__ import annotations

from rbac_backend.services.event_register import benchmark

GOLD = {"a": "E1", "b": "E1", "c": "E1", "d": "E2", "e": "E2"}
MATERIAL = {"E1": True, "E2": True}


def test_a_perfect_placement_scores_full_marks():
    card = benchmark.matching_scorecard(GOLD, {"a": "x", "b": "x", "c": "x", "d": "y", "e": "y"}, MATERIAL, {})
    assert (card["matching_precision"], card["matching_recall"], card["false_attachments"]) == (1.0, 1.0, 0)
    assert card["events"] == {"exact": 2, "split": 0, "mixed": 0}
    assert all(benchmark.meets_targets(card).values())


def test_a_split_event_costs_recall_and_review_work_but_is_not_a_false_attachment():
    card = benchmark.matching_scorecard(GOLD, {"a": "x", "b": "x", "c": "z", "d": "y", "e": "y"}, MATERIAL,
                                        {"c": ["possible_duplicate"]})
    assert card["matching_precision"] == 1.0 and card["false_attachments"] == 0
    assert card["matching_recall"] == 0.5
    assert card["events"] == {"exact": 1, "split": 1, "mixed": 0}
    assert card["review_workload"] == {"possible_duplicates_to_decide": 1, "extra_events_to_merge": 1}
    assert all(benchmark.meets_targets(card).values())


def test_a_statement_put_in_another_matter_is_a_false_attachment_and_fails_the_target():
    card = benchmark.matching_scorecard(GOLD, {"a": "x", "b": "x", "c": "y", "d": "y", "e": "y"}, MATERIAL, {})
    assert card["false_attachments"] == 2
    assert card["false_attachment_pairs"] == [["c", "d"], ["c", "e"]]
    assert card["events"]["mixed"] == 2
    assert benchmark.meets_targets(card)["false_attachments"] is False


def test_a_material_event_swallowed_by_another_is_reported_missed():
    gold = {"a": "E1", "b": "E1", "c": "E1", "d": "E2"}
    card = benchmark.matching_scorecard(gold, {"a": "x", "b": "x", "c": "x", "d": "x"}, MATERIAL, {})
    assert card["missed_material_event_ids"] == ["E2"]
    assert benchmark.meets_targets(card)["missed_material_events"] is False


def test_an_unplaced_statement_of_a_material_event_is_reported_missed():
    card = benchmark.matching_scorecard({"a": "E1", "d": "E2"}, {"a": "x"}, MATERIAL, {})
    assert card["statements_placed"] == 1 and card["missed_material_event_ids"] == ["E2"]

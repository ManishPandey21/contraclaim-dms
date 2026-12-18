"""A contract's order of priority and the effective reading of an amended clause."""

from __future__ import annotations

import pytest

from backend.rbac_backend.services.contract_clause.document_structure import (
    ModificationEffect,
)
from backend.rbac_backend.services.contract_clause.precedence import (
    DisciplineRule,
    EffectiveStatus,
    Modification,
    PrecedenceEntry,
    PrecedenceError,
    PrecedenceProfile,
    applicable_parts,
    effective_provisions,
)


def _profile(entries):
    return PrecedenceProfile(
        organization_id="org",
        project_id="proj",
        contract_id="primary",
        source_reference="Sub-Clause 1.5",
        entries=tuple(entries),
    )


# A contract whose lettering skips (c) to (f), as real ones do.
ENTRIES = [
    PrecedenceEntry("(a)", "The Contract Agreement", ("contract_agreement",)),
    PrecedenceEntry("(b)", "The Letter of Acceptance", ("letter_of_acceptance",)),
    PrecedenceEntry("(g)", "ITT"),
    PrecedenceEntry("(h)", "Specifications", ("technical_specification",)),
    PrecedenceEntry("(i)", "Drawings", ("drawing",)),
    PrecedenceEntry("(j)", "The Employer's Requirements", ("employers_requirements",)),
    PrecedenceEntry(
        "(k)", "The Special Conditions of Contract", ("special_conditions",)
    ),
    PrecedenceEntry(
        "(l)", "The General Conditions of Contract", ("general_conditions",)
    ),
]


def test_the_order_is_the_contracts_own_and_keeps_its_lettering():
    profile = _profile(ENTRIES)
    assert [e.label for e in profile.entries] == [
        "(a)",
        "(b)",
        "(g)",
        "(h)",
        "(i)",
        "(j)",
        "(k)",
        "(l)",
    ]
    assert profile.entry_for("special_conditions").label == "(k)"
    assert profile.confirmed is False


def test_the_whole_order_is_applied_not_only_special_over_general():
    profile = _profile(ENTRIES)
    assert profile.compare("special_conditions", "general_conditions") == -1
    assert profile.compare("employers_requirements", "special_conditions") == -1
    assert profile.compare("general_conditions", "technical_specification") == 1
    assert profile.compare("drawing", "drawing") == 0


def test_a_document_the_order_does_not_place_is_not_ranked_by_guess():
    profile = _profile(ENTRIES)
    assert profile.rank("boq") is None
    assert profile.compare("boq", "general_conditions") is None


def test_another_contract_may_state_the_opposite_order():
    reversed_profile = _profile(
        [
            PrecedenceEntry("1", "General Conditions", ("general_conditions",)),
            PrecedenceEntry("2", "Special Conditions", ("special_conditions",)),
        ]
    )
    assert reversed_profile.compare("special_conditions", "general_conditions") == 1


def test_a_profile_that_places_a_class_twice_or_repeats_a_marker_is_refused():
    with pytest.raises(PrecedenceError):
        _profile(
            [PrecedenceEntry("(a)", "A", ("x",)), PrecedenceEntry("(b)", "B", ("x",))]
        )
    with pytest.raises(PrecedenceError):
        _profile([PrecedenceEntry("(a)", "A"), PrecedenceEntry("(a)", "B")])


RULES = [
    DisciplineRule("civil", "1", "Civil works"),
    DisciplineRule("e&m", "2"),
    DisciplineRule("ecs", "2"),
    DisciplineRule("tvs", "2"),
]


def test_the_part_follows_the_nature_of_the_work():
    assert applicable_parts(RULES, ["Civil"]) == (("1",), ())
    assert applicable_parts(RULES, ["ECS", "TVS"]) == (("2",), ())


def test_work_of_both_kinds_reads_both_parts_separately():
    assert applicable_parts(RULES, ["civil", "e&m"]) == (("1", "2"), ())


def test_a_contract_wide_matter_reads_every_part():
    assert applicable_parts(RULES, []) == (("1", "2"), ())


def test_a_discipline_with_no_rule_is_reported_not_mapped():
    assert applicable_parts(RULES, ["signalling", "civil"]) == (("1",), ("signalling",))


def _mod(part, item, effect, verified=True, base="1.8"):
    return Modification(
        part=part,
        item_no=item,
        base_clause_no=base,
        effect=effect,
        effect_phrase="",
        text=f"text of item {item}",
        page_start=1,
        page_end=1,
        verified=verified,
    )


def test_two_parts_amending_one_clause_are_never_merged():
    mods = [
        _mod("1", "3", ModificationEffect.PARTIALLY_MODIFIES),
        _mod("2", "2", ModificationEffect.SUBSTITUTES),
    ]
    one, two = effective_provisions("1.8", mods, ["1", "2"])
    assert (one.part, one.status, one.base_text_applies) == (
        "1",
        EffectiveStatus.PARTIALLY_MODIFIED,
        True,
    )
    assert (two.part, two.status, two.base_text_applies) == (
        "2",
        EffectiveStatus.SUBSTITUTED,
        False,
    )
    assert [m.item_no for m in one.modifications] == ["3"]
    assert [m.item_no for m in two.modifications] == ["2"]


def test_a_clause_no_item_touches_is_unchanged_under_that_part():
    (only,) = effective_provisions(
        "2.1", [_mod("2", "2", ModificationEffect.SUBSTITUTES)], ["1"]
    )
    assert (
        only.status is EffectiveStatus.UNCHANGED
        and only.base_text_applies
        and not only.needs_review
    )


def test_a_deleted_clause_no_longer_applies_and_keeps_the_item_that_says_so():
    (only,) = effective_provisions(
        "7.11.5", [_mod("2", "21", ModificationEffect.DELETES, base="7.11.5")], ["2"]
    )
    assert only.status is EffectiveStatus.DELETED and only.base_text_applies is False
    assert only.modifications[0].item_no == "21"


def test_a_supplement_leaves_the_base_wording_in_force():
    (only,) = effective_provisions(
        "1.8", [_mod("1", "2", ModificationEffect.SUPPLEMENTS)], ["1"]
    )
    assert only.status is EffectiveStatus.SUPPLEMENTED and only.base_text_applies


def test_an_unstated_effect_is_flagged_not_guessed():
    (only,) = effective_provisions(
        "1.8", [_mod("2", "35", ModificationEffect.UNSTATED)], ["2"]
    )
    assert only.status is EffectiveStatus.NEEDS_REVIEW
    assert any("does not state" in reason for reason in only.review_reasons)


def test_an_unverified_item_is_flagged():
    (only,) = effective_provisions(
        "1.8", [_mod("1", "3", ModificationEffect.SUBSTITUTES, verified=False)], ["1"]
    )
    assert only.status is EffectiveStatus.SUBSTITUTED
    assert only.review_reasons == ("item 3 has not been verified",)


def test_a_replacement_beside_another_item_in_the_same_part_needs_review():
    mods = [
        _mod("1", "3", ModificationEffect.SUBSTITUTES),
        _mod("1", "9", ModificationEffect.SUPPLEMENTS),
    ]
    (only,) = effective_provisions("1.8", mods, ["1"])
    assert only.status is EffectiveStatus.NEEDS_REVIEW and only.needs_review


def test_an_item_with_no_part_is_shown_under_every_part_with_a_reason():
    mods = [_mod(None, "5", ModificationEffect.SUPPLEMENTS)]
    one, two = effective_provisions("1.8", mods, ["1", "2"])
    for provision in (one, two):
        assert [m.item_no for m in provision.modifications] == ["5"]
        assert any(
            "not assigned to a part" in reason for reason in provision.review_reasons
        )


def test_a_not_used_item_changes_nothing_and_a_disapplied_clause_does_not_apply():
    from backend.rbac_backend.services.contract_clause.precedence import EffectiveStatus as Status

    def mod(part, item, effect):
        return Modification(part=part, item_no=item, base_clause_no="2.4", effect=effect,
                            effect_phrase="", text="", page_start=1, page_end=1, verified=True)

    one, two = effective_provisions(
        "2.4",
        [mod("1", "5", ModificationEffect.DISAPPLIES), mod("2", "3", ModificationEffect.NOT_USED)],
        ["1", "2"],
    )
    assert one.status is Status.NOT_APPLICABLE and one.base_text_applies is False
    assert two.status is Status.UNCHANGED and two.modifications == () and two.base_text_applies is True

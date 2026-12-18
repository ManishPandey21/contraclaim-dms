"""Reading a conditions-of-contract file: its parts and its Special Conditions items.

The fixture follows the layout of a real bound volume: a cover naming both sets
of conditions, the General Conditions with their contents, two parts of the
Special Conditions (each with a divider, a contents table, text and schedules).
The wording of the items is the wording such documents use.
"""

from __future__ import annotations

from backend.rbac_backend.services.contract_clause.document_structure import (
    ModificationEffect,
    SectionKind,
    classify_effect,
    parse_special_condition_items,
    propose_sections,
)

COVER = (
    "VOLUME 2\nGENERAL CONDITIONS OF CONTRACT\nSPECIAL CONDITIONS OF CONTRACT (SCC)\n"
    "Part 1: for Civil works\nPart 2: for E&M, ECS & TVS"
)
GCC_DIVIDER = "VOLUME 2\nGENERAL CONDITIONS OF CONTRACT"
GCC_CONTENTS = (
    "GENERAL CONDITIONS OF CONTRACT\nCONTENTS\n1 DEFINITIONS AND INTERPRETATION 7\n"
    "1.1 Definitions 7\n1.2 Interpretation 10\n1.3 Law and Language 11\n1.4 Contract Agreement 11"
)
GCC_CONTENTS_2 = "5 DESIGN 37\n5.1 General Obligations 37\n5.2 Construction Documents 38\n5.3 Technical Standards 39\n6 STAFF AND LABOUR 43\n6.1 Engagement 43"
GCC_TEXT_1 = "GENERAL CONDITIONS OF CONTRACT\n1 DEFINITIONS AND INTERPRETATION\nDefinitions 1.1 In the Contract the following words shall have the meanings stated."
GCC_TEXT_2 = "Priority of 1.5 The documents forming the Contract are to be taken as mutually\nexplanatory of one another."
P1_DIVIDER = "SPECIAL CONDITIONS OF CONTRACT (SCC)\nPart 1: for Civil works (including Tunnel, Underground Stations)"
P1_CONTENTS = "Table of Contents\nSCC Clause No.\nReference to GCC Clause No.\nDescription\nPage No.\n1 Preamble 1\n2 1.4 Contract Agreement 1"
P1_TEXT = (
    "Special Conditions of Contract (SCC)\n"
    "1. Preamble SCC is to be read in conjunction with GCC.\n"
    "2. Clause 1.4 Contract Agreement\n"
    "In addition to the provision in Clause 1.4 of GCC the Form of Contract Agreement shall be in the format given in Schedule 1.\n"
    "3. Clause 1.8 Employer's Use of Contractor's Documents\n"
    "Last paragraph of Clause 1.8 of GCC is replaced by the following:\n"
    "In this contract, the Contractor's Documents can be used.\n"
    "1. first inner point\n"
    "2. second inner point\n"
)
P1_TEXT_2 = (
    "35. Clause 17.7 Conciliation Procedure\n"
    "Clause 17.7 of GCC is superseded and replaced as under:\n"
    "For the purpose of conciliation the conciliator shall be selected from the panel.\n"
)
P1_SCHEDULE = "Schedule 1\nCONTRACT AGREEMENT"
P1_SCHEDULE_BODY = (
    "This Agreement is made on the day of\nbetween the Employer and the Contractor."
)
P1_SCHEDULE_1A = "Schedule 1 A\nCONTRACTOR'S WARRANTY"
P2_DIVIDER = "SPECIAL CONDITIONS OF CONTRACT (SCC)\nPart 2: for E&M, ECS & TVS"
P2_CONTENTS = "Table of Contents\nS. No.\nGCC Clause\nDescription\nPage No."
P2_SCHEDULE_LIST = (
    "List of Schedules\nSchedule-1 Contract Agreement\nSchedule-2 Performance Security"
)
P2_TEXT = (
    "Special Conditions of Contract (SCC)\n"
    "1. Sub-Clause 1.4 Contract Agreement\n"
    "The Contract Agreement shall be in the form of Schedule 1.\n"
    "2. Sub-Clause 1.8 Employer's Use of Contractor's Documents\n"
    "GCC clause is replaced with\n"
    "As between the Parties, the Contractor shall retain the copyright.\n"
)
P2_TEXT_2 = (
    "21. Sub Clause 7.11.5 Interference with tests on completion\n"
    "GCC clause 7.11.5 stands deleted.\n"
    "22. Sub-Clause 9.1 Taking Over\n"
    "Following is added in the last of Clause 9.1 of GCC\n"
    "The Contractor shall hand over the records.\n"
    "40. Additional Clause Interface Management\n"
    "The Contractor shall coordinate with interfacing contractors.\n"
    "41. Additional Clause Site Access\n"
    "Supplements to Clause 4.4 of GCC\n"
    "Access shall be shared.\n"
)
P2_SCHEDULE = "SCHEDULE - 2\nPERFORMANCE SECURITY"

PAGES = [
    (1, COVER),
    (2, GCC_DIVIDER),
    (3, GCC_CONTENTS),
    (4, GCC_CONTENTS_2),
    (5, GCC_TEXT_1),
    (6, GCC_TEXT_2),
    (7, P1_DIVIDER),
    (8, P1_CONTENTS),
    (9, P1_TEXT),
    (10, P1_TEXT_2),
    (11, P1_SCHEDULE),
    (12, P1_SCHEDULE_BODY),
    (13, P1_SCHEDULE_1A),
    (14, P2_DIVIDER),
    (15, P2_CONTENTS),
    (16, P2_SCHEDULE_LIST),
    (17, P2_TEXT),
    (18, P2_TEXT_2),
    (19, P2_SCHEDULE),
]


def _shape(sections):
    return [(s.kind.value, s.part, s.page_start, s.page_end) for s in sections]


def test_every_page_is_covered_once_in_order():
    sections = propose_sections(PAGES)
    covered = [page for s in sections for page in range(s.page_start, s.page_end + 1)]
    assert covered == list(range(1, 20))


def test_the_parts_of_a_bound_volume_are_told_apart():
    sections = propose_sections(reversed(PAGES))  # order of input does not matter
    assert _shape(sections) == [
        ("cover", None, 1, 1),
        ("general_conditions", None, 2, 2),
        ("contents", None, 3, 4),
        ("general_conditions", None, 5, 6),
        ("special_conditions", "1", 7, 7),
        ("contents", None, 8, 8),
        ("special_conditions", "1", 9, 10),
        ("schedule", None, 11, 12),
        ("schedule", None, 13, 13),
        ("special_conditions", "2", 14, 14),
        ("contents", None, 15, 16),
        ("special_conditions", "2", 17, 18),
        ("schedule", None, 19, 19),
    ]


def test_a_part_keeps_the_scope_its_own_divider_states():
    sections = propose_sections(PAGES)
    part_one = next(
        s
        for s in sections
        if s.kind is SectionKind.SPECIAL_CONDITIONS and s.part == "1"
    )
    part_two = next(
        s
        for s in sections
        if s.kind is SectionKind.SPECIAL_CONDITIONS and s.part == "2"
    )
    assert part_one.part_scope.startswith("for Civil works")
    assert part_two.part_scope == "for E&M, ECS & TVS"


def test_contents_and_schedules_belong_to_the_conditions_they_sit_in():
    sections = propose_sections(PAGES)
    gcc_contents = sections[2]
    assert (gcc_contents.parent_kind, gcc_contents.parent_part) == (
        SectionKind.GENERAL_CONDITIONS,
        None,
    )
    schedules = [s for s in sections if s.kind is SectionKind.SCHEDULE]
    assert [(s.label, s.parent_part) for s in schedules] == [
        ("Schedule 1", "1"),
        ("Schedule 1 A", "1"),
        ("Schedule 2", "2"),
    ]
    assert all(s.parent_kind is SectionKind.SPECIAL_CONDITIONS for s in schedules)


def test_a_file_with_no_recognisable_heading_is_left_unclassified():
    sections = propose_sections([(1, "Some text"), (2, "More text")])
    assert _shape(sections) == [("unclassified", None, 1, 2)]


def test_items_of_part_one_name_their_base_clause_and_effect():
    items = parse_special_condition_items([(9, P1_TEXT), (10, P1_TEXT_2)])
    assert [(i.item_no, i.base_clause_no, i.effect) for i in items] == [
        ("2", "1.4", ModificationEffect.SUPPLEMENTS),
        ("3", "1.8", ModificationEffect.PARTIALLY_MODIFIES),
        ("35", "17.7", ModificationEffect.SUBSTITUTES),
    ]


def test_a_numbered_list_inside_an_item_is_not_a_new_item():
    items = parse_special_condition_items([(9, P1_TEXT)])
    item = next(i for i in items if i.item_no == "3")
    assert "first inner point" in item.text and "second inner point" in item.text
    assert [i.item_no for i in items] == ["2", "3"]


def test_a_missed_heading_does_not_lose_the_items_after_it():
    items = parse_special_condition_items([(9, P1_TEXT), (10, P1_TEXT_2)])
    assert [i.item_no for i in items] == ["2", "3", "35"]


def test_replacing_a_paragraph_is_not_replacing_the_clause():
    effect, phrase = classify_effect(
        "Last paragraph of Clause 1.8 of GCC is replaced by the following:\nNew text"
    )
    assert effect is ModificationEffect.PARTIALLY_MODIFIES
    assert phrase == "Last paragraph of Clause 1.8 of GCC is replaced by the following:"


def test_part_two_items_deletion_addition_and_additional_clauses():
    items = parse_special_condition_items([(17, P2_TEXT), (18, P2_TEXT_2)])
    by_no = {i.item_no: i for i in items}
    assert (
        by_no["1"].effect is ModificationEffect.UNSTATED
        and by_no["1"].effect_phrase == ""
    )
    assert by_no["2"].effect is ModificationEffect.SUBSTITUTES
    assert by_no["2"].base_clause_no == "1.8"
    assert (
        by_no["21"].effect is ModificationEffect.DELETES
        and by_no["21"].base_clause_no == "7.11.5"
    )
    assert by_no["22"].effect is ModificationEffect.SUPPLEMENTS
    assert (
        by_no["40"].effect is ModificationEffect.ADDITIONAL
        and by_no["40"].base_clause_no is None
    )
    assert by_no["41"].effect is ModificationEffect.SUPPLEMENTS
    assert ("4.4", ModificationEffect.SUPPLEMENTS) in [
        (c, e) for c, e, _ in by_no["41"].further_effects
    ]


def test_every_item_is_a_proposal_with_its_pages_and_text():
    items = parse_special_condition_items([(17, P2_TEXT), (18, P2_TEXT_2)])
    assert all(i.human_review_required for i in items)
    deleted = next(i for i in items if i.item_no == "21")
    assert (deleted.page_start, deleted.page_end) == (18, 18)
    assert deleted.text == "GCC clause 7.11.5 stands deleted."


def test_words_in_the_replacement_text_are_not_read_as_the_instruction():
    body = (
        "The Contract Agreement shall be in the form of Schedule 1.\n"
        + "x" * 500
        + "\nThis clause is deleted."
    )
    assert classify_effect(body)[0] is ModificationEffect.UNSTATED

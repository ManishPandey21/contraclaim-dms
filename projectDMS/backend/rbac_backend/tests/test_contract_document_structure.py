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
    sequence_gaps,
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
        ("cover", None, 2, 2),  # the divider announcing the General Conditions
        ("contents", None, 3, 4),
        ("general_conditions", None, 5, 6),
        ("cover", None, 7, 7),  # the divider announcing Part 1
        ("contents", None, 8, 8),
        ("special_conditions", "1", 9, 10),
        ("schedule", None, 11, 12),
        ("schedule", None, 13, 13),
        ("cover", None, 14, 14),
        ("contents", None, 15, 16),
        ("special_conditions", "2", 17, 18),
        ("schedule", None, 19, 19),
    ]
    dividers = [s for s in sections if s.kind is SectionKind.COVER][1:]
    assert [(d.parent_kind, d.parent_part) for d in dividers] == [
        (SectionKind.GENERAL_CONDITIONS, None),
        (SectionKind.SPECIAL_CONDITIONS, "1"),
        (SectionKind.SPECIAL_CONDITIONS, "2"),
    ]


def test_a_sentence_ending_at_the_top_of_a_page_is_not_a_heading():
    """Found on a real volume: a General Conditions page opening with the end of
    a sentence, "... as specified in / Special Conditions of Contract.", was read
    as the start of the Special Conditions, and 63 pages went with it."""
    pages = [
        (1, "GENERAL CONDITIONS OF CONTRACT\n1 DEFINITIONS AND INTERPRETATION\n" + "Text of the conditions.\n" * 12),
        (2, "upkeep, usage, return and recovery of such Materials as specified in\n"
            "Special Conditions of Contract.\n" + "(II) Unless otherwise specified, the Contractor shall not sell.\n" * 12),
        (3, "Suspension of 17.13 The reference to Conciliation shall proceed.\n" * 12),
    ]
    assert _shape(propose_sections(pages)) == [("general_conditions", None, 1, 3)]


def test_a_schedule_title_under_a_running_project_title_is_found():
    """Title pages of the forms carry the project's running title first, so the
    schedule heading sits on the seventh line."""
    running = (
        "Station) to end of the last station including four underground metro stations,\n"
        "ramp including Architectural finishes, E & M,\nTVS, ECS etc. on Corridor-1\n"
    )
    title = running + "METRO RAIL CORPORATION LIMITED\nKNPCC- 05\nSPECIAL CONDITIONS OF CONTRACT\n"
    pages = [
        (1, "VOLUME 2\nSPECIAL CONDITIONS OF CONTRACT (SCC)\nPart 2: for E&amp;M, ECS &amp; TVS"),
        (2, "Special Conditions of Contract (SCC)\n1. Sub-Clause 1.4 Contract Agreement\n" + "Text.\n" * 25),
        (3, title + "SCHEDULE 1\nCONTRACT AGREEMENT"),
        (4, running + "CONTRACT AGREEMENT\nThis Contract is made at\n" + "Text.\n" * 25),
        (5, title + "SCHEDULE - 2\nPERFORMANCE SECURITY"),
        (6, running + "Schedule 1 to these Special Conditions of Contract.\n" + "Text.\n" * 25),
    ]
    sections = propose_sections(pages)
    assert _shape(sections) == [
        ("cover", None, 1, 1),
        ("special_conditions", "2", 2, 2),
        ("schedule", None, 3, 4),
        ("schedule", None, 5, 6),
    ]
    assert sections[0].part_scope == "for E&M, ECS & TVS"
    assert [s.label for s in sections[2:]] == ["Schedule 1", "Schedule 2"]
    assert all(s.parent_part == "2" for s in sections[2:])


def test_a_part_scope_running_over_lines_is_kept_whole():
    divider = (
        "TENDER DOCUMENTS\nVOLUME 2\nSPECIAL CONDITIONS OF CONTRACT (SCC)\n"
        "Part 1: for Civil works (including Tunnel,\nUnderground Stations, Cut &amp; Cover, Ramps,\n"
        "Architectural Finishes etc.)"
    )
    section = propose_sections([(1, divider)])[0]
    assert section.part_scope == (
        "for Civil works (including Tunnel, Underground Stations, Cut & Cover, Ramps, "
        "Architectural Finishes etc.)"
    )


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
        ("1", None, ModificationEffect.PREAMBLE),
        ("2", "1.4", ModificationEffect.SUPPLEMENTS),
        ("3", "1.8", ModificationEffect.PARTIALLY_MODIFIES),
        ("35", "17.7", ModificationEffect.SUBSTITUTES),
    ]


def test_a_numbered_list_inside_an_item_is_not_a_new_item():
    items = parse_special_condition_items([(9, P1_TEXT)])
    item = next(i for i in items if i.item_no == "3")
    assert "first inner point" in item.text and "second inner point" in item.text
    assert [i.item_no for i in items] == ["1", "2", "3"]


def test_a_missed_heading_does_not_lose_the_items_after_it():
    items = parse_special_condition_items([(9, P1_TEXT), (10, P1_TEXT_2)])
    assert [i.item_no for i in items] == ["1", "2", "3", "35"]
    # ... and the numbers the text does not show are reported, not filled in.
    assert sequence_gaps(items) == list(range(4, 35))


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
    assert by_no["41"].base_clause_no == "4.4"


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


# --------------------------------------------------------------------------- #
# Heading and wording forms met on a real volume
# --------------------------------------------------------------------------- #
REAL_FORMS = (
    "1. Preamble SCC is to be read in conjunction with GCC. Entire clause of GCC is not\n"
    "replaced unless specifically mentioned in SCC against the\nrelevant Clause\n"
    "11. Clause 4.11 Access Route\nFollowing is added to Clause 4.11 of GCC:\nThe Contractor shall maintain access.\n"
    "12. Clauses 4.13 Programmes\nClause 4.13 of GCC is replaced as under:\nThe programme shall be submitted.\n"
    "13. Clauses 4.16 Safety Precautions\n"
    "and 6.7 Following shall be read with Clause 4.16 as well as with Clause\n6.7 of GCC:\n"
    "The Contractor shall, from time to time and as necessary or\n"
    "required by the Engineer, produce supplements to the Site Safety Plan.\n"
    "17. Sub Clause 5.3.2 Delayed Drawings or Instructions\nClause 5.3.2 (b) of GCC is not applicable:\n"
    "21. Sub Clause 7.11.5 Interference with tests on completion\nGCC clause 7.11.5 stands deleted.\n"
    "The issue of taking over will be governed by GCC clause 9.1\n"
    "22. Sub Clause 9.1 Taking Over Certificate\nFollowing is added in the last of Clause 9.1 of GCC\nRecords are handed over.\n"
    "24. Sub-Clause 11.1.1 Contract Price\nReplace the GCC Sub Clause 11.1.1 with following\nThe price is fixed.\n"
    "27. Sub-Clause 11.2.2 Advance against Plant and Machinery\nNo advance against plant and machinery shall be paid.\n"
    "The above provisions supersede clauses 11.2.2 of GCC.\n"
    "28. NOT USED\n"
    "29. Sub- Clause 11.17 Withholding And Lien for Sums Claimed\nIn addition to the entitlement of the employer as per Clause\n"
    "11.17 of GCC, the employer shall have lien over all money.\n"
    "30. Sub-Clause 11.3 Provisional Payment against Material at Site\nNot applicable\n"
    "31. Sub- Clause. 4.2.4 Guarantees, Warranties & Undertakings\nThe forms are given in the Schedules.\n"
    "33. Clause 14.1 Indemnity\nThe last para of Clause 14.1 of GCC shall not be applicable in\nthis contract.\n"
    "34. Clause 16.7 Optional Termination, Payment and Release\nInstead of the period of continuous 84 days, 120 days applies.\n"
    "36. Sub-Clause 17.11 Clause 17.11 of GCC is replaced as under:\nAs regard the fee of the arbitrator, the employer shall fix it.\n"
    "37. Sub-Clause 2.4 NOT USED\n"
    "52. Additional Clause Interface Requirement (Supplements to Clause 4.4 of GCC)\nThe contractor shall interface with others.\n"
)


def _real():
    return {i.item_no: i for i in parse_special_condition_items([(1, REAL_FORMS)])}


def test_plural_spaced_and_dotted_clause_headings_are_headings():
    items = _real()
    assert items["12"].base_clause_no == "4.13" and items["12"].effect is ModificationEffect.SUBSTITUTES
    assert items["29"].base_clause_no == "11.17" and items["31"].base_clause_no == "4.2.4"
    # Item 11 no longer swallows item 12, so it carries no effect on 4.13.
    assert items["11"].further_effects == ()
    assert "programme" not in items["11"].text


def test_a_heading_naming_two_clauses_reports_both():
    item = _real()["13"]
    assert item.base_clause_no == "4.16" and item.effect is ModificationEffect.READ_WITH
    assert item.further_effects == (("6.7", ModificationEffect.READ_WITH, item.effect_phrase),)
    assert item.effect_phrase == "Following shall be read with Clause 4.16 as well as with Clause"
    assert item.text.startswith("Following shall be read with Clause 4.16")


def test_the_wordings_of_disapplying_replacing_and_superseding():
    items = _real()
    assert items["17"].effect is ModificationEffect.PARTIALLY_MODIFIES  # one limb, (b), not the clause
    assert items["33"].effect is ModificationEffect.PARTIALLY_MODIFIES  # the last para only
    assert items["30"].effect is ModificationEffect.DISAPPLIES and items["30"].effect_phrase == "Not applicable"
    assert items["24"].effect is ModificationEffect.SUBSTITUTES
    assert items["27"].effect is ModificationEffect.SUBSTITUTES
    assert items["27"].effect_phrase == "The above provisions supersede clauses 11.2.2 of GCC."
    assert items["34"].effect is ModificationEffect.PARTIALLY_MODIFIES
    # The operative words stand in the heading line itself.
    assert items["36"].effect is ModificationEffect.SUBSTITUTES and items["36"].base_clause_no == "17.11"


def test_a_neighbouring_sentence_does_not_decide_another_clause():
    """"GCC clause 7.11.5 stands deleted. / The issue of taking over will be
    governed by GCC clause 9.1" was read as deleting Clause 9.1."""
    item = _real()["21"]
    assert item.effect is ModificationEffect.DELETES and item.base_clause_no == "7.11.5"
    assert all(clause != "9.1" for clause, _, _ in item.further_effects)


def test_not_used_items_and_the_preamble_are_kept_and_change_no_clause():
    items = _real()
    assert items["28"].effect is ModificationEffect.NOT_USED and items["28"].base_clause_no is None
    assert items["37"].effect is ModificationEffect.NOT_USED and items["37"].base_clause_no == "2.4"
    preamble = items["1"]
    assert preamble.effect is ModificationEffect.PREAMBLE
    assert "Entire clause of GCC is not" in preamble.text and "unless specifically mentioned" in preamble.text


def test_an_additional_clause_tied_to_a_clause_by_its_heading_names_it():
    item = _real()["52"]
    assert item.effect is ModificationEffect.SUPPLEMENTS and item.base_clause_no == "4.4"


def test_a_heading_printed_without_its_full_stop_is_still_an_item():
    text = (
        "25. Clause 11.1.1 Price Adjustment\n"
        "Clause 11.1.1 of GCC is replaced by the following.\n"
        "30 Clause 9.9 days of notice shall be given.\n"
        "26 Clause 11.2.1 Advance Payment\n"
        "Following is added in the last of Clause 11.2.1 of GCC.\n"
        "27 Clause 11.2.2 Recovery\n"
        "Clause 11.2.2 of GCC is replaced by the following.\n"
    )
    items = parse_special_condition_items([(119, text)])
    assert [item.item_no for item in items] == ["25", "26", "27"]
    assert items[1].base_clause_no == "11.2.1"
    # A numbered body line that is not the next item stays wording.
    assert "30 Clause 9.9" in items[0].text


def test_item_numbers_keep_their_printed_order_with_split_labels() -> None:
    from backend.rbac_backend.services.contract_clause.structure_service import item_order

    labels = ["35(b)", "10", None, "36", "35", "9", "A", "35(a)", "2"]
    assert sorted(labels, key=item_order) == ["2", "9", "10", "35", "35(a)", "35(b)", "36", None, "A"]

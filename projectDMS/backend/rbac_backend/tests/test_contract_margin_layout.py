"""Margin-title pages: number, margin title and wording are kept apart."""

from typing import Any, Dict, List

from backend.rbac_backend.services.contract_clause.margin_layout import read_page, read_pages

REG = "ABCDEF+CenturyGothic"
BOLD = "ABCDEF+CenturyGothic-Bold"


def row(top: float, *cells: Any, size: float = 10.02) -> List[Dict[str, Any]]:
    """cells: (x0, text, font) — each word advances from x0 by its length."""
    out = []
    for x0, text, font in cells:
        x = float(x0)
        for token in text.split():
            width = 5.0 * len(token)
            out.append({"x0": x, "x1": x + width, "top": top, "size": size, "fontname": font, "text": token})
            x += width + 3.0
    return out


def header(tops=(22.4, 33.4, 44.5, 55.6)) -> List[Dict[str, Any]]:
    words: List[Dict[str, Any]] = []
    for top in tops:
        words += row(top, (64.9, "KNPCC-05 -Design and Construction of Tunnel", REG), size=9.0)
    return words


def page_32() -> List[Dict[str, Any]]:
    words = header()
    words += row(85.6, (62.2, "Protection of the", BOLD), (150.7, "4.17", BOLD), (196.3, "The Contractor shall protect the", REG))
    words += row(99.7, (62.2, "Environment", BOLD), (196.3, "environment (both on and off the Site)", REG))
    words += row(113.8, (196.3, "and nuisance to people.", REG))
    words += row(289.0, (197.2, "The Contractor's Site Environmental Plan", REG))
    words += row(385.6, (62.2, "Electricity Water", BOLD), (150.7, "4.18", BOLD), (196.3, "The Contractor shall make his own arrangements", REG))
    words += row(399.7, (196.3, "for electricity.", REG))
    words += row(800.0, (290.0, "Page 26", REG), size=8.0)
    return words


def test_margin_title_is_not_mixed_into_the_wording():
    reading = read_page(32, page_32())
    assert [c.number for c in reading.clauses] == ["4.17", "4.18"]
    first = reading.clauses[0]
    assert first.margin_title == "Protection of the Environment"
    assert first.text.startswith("The Contractor shall protect the\nenvironment (both on and off the Site)")
    assert "Environment environment" not in first.text.replace("\n", " ")
    assert "Site Environmental Plan" in first.text
    assert reading.clauses[1].margin_title == "Electricity Water"
    assert reading.has_margin_layout
    assert reading.unplaced == []


def test_running_header_and_page_number_are_left_out():
    reading = read_page(32, page_32())
    everything = " ".join(c.text + c.margin_title for c in reading.clauses)
    assert "KNPCC-05" not in everything
    assert "Page 26" not in everything


def test_columns_are_found_per_page_not_at_a_fixed_position():
    # Page 13 layout: title at 56.9, number near 141, wording from 173.9, and
    # the second title line sits between two wording lines.
    words = header()
    words += row(270.7, (56.9, "Law and", BOLD), (141.0, "1.4", REG), (173.9, "The Contract shall be governed by", REG))
    words += row(284.8, (173.9, "the laws of India and", REG))
    words += row(290.8, (56.9, "Language", BOLD))
    words += row(298.9, (173.9, "the language is English.", REG))
    words += row(339.1, (56.9, "Priority of", BOLD), (141.0, "1.5", REG), (173.9, "The documents are mutually explanatory.", REG))
    reading = read_page(13, words)
    assert [(c.number, c.margin_title) for c in reading.clauses] == [("1.4", "Law and Language"), ("1.5", "Priority of")]
    assert reading.clauses[0].text.split("\n") == [
        "The Contract shall be governed by",
        "the laws of India and",
        "the language is English.",
    ]
    assert reading.text_column_x == 173.9


def test_number_on_the_margin_side_of_140_is_still_a_number():
    # Page 7 layout: number at 136.9, wording at 190.9, title at 64.9.
    words = header()
    words += row(80.1, (64.9, "1. GENERAL", BOLD), size=12.0)
    words += row(110.0, (64.9, "Definitions", BOLD), (136.9, "1.1", BOLD), (190.9, "In the Contract the following words", REG))
    words += row(124.0, (190.9, "have the meanings assigned.", REG))
    words += row(150.0, (136.9, "1.1.1", REG), (190.9, "The Contract", REG))
    words += row(164.0, (190.9, "\u201cAppendix\u201d", BOLD), (250.0, "means the appendix.", REG))
    reading = read_page(7, words, body_size=10.0)
    assert [c.number for c in reading.clauses] == ["1.1", "1.1.1"]
    assert reading.clauses[0].margin_title == "Definitions"
    assert reading.headings == ["1. GENERAL"]
    assert reading.clauses[1].text == "The Contract\n\u201cAppendix\u201d means the appendix."
    assert reading.clauses[0].number_is_bold and not reading.clauses[1].number_is_bold


def test_title_over_four_lines_and_a_heading_without_title():
    words = header()
    words += row(85.6, (62.2, "Suspension", BOLD), (131.3, "of", BOLD), (148.7, "17.13", BOLD), (196.2, "The reference shall proceed not", REG))
    words += row(99.7, (62.2, "Work", BOLD), (128.2, "on", BOLD), (196.2, "withstanding that the Works", REG))
    words += row(113.8, (62.2, "Account", BOLD), (131.3, "of", BOLD), (196.2, "complete, provided always", REG))
    words += row(127.9, (62.2, "Arbitration", BOLD), (196.2, "Engineer and the Contractor", REG))
    words += row(142.0, (196.2, "arbitration being conducted.", REG))
    words += row(210.4, (151.3, "18", BOLD), (196.2, "Service of Notices", BOLD))
    words += row(236.5, (62.2, "Notice to", BOLD), (148.7, "18.1", BOLD), (198.9, "a) All notices to the Contractor", REG))
    reading = read_page(95, words)
    assert [c.number for c in reading.clauses] == ["17.13", "18", "18.1"]
    assert reading.clauses[0].margin_title == "Suspension of Work on Account of Arbitration"
    assert reading.clauses[1].text == "Service of Notices" and reading.clauses[1].level == 1
    assert reading.clauses[2].margin_title == "Notice to"


def test_wording_at_the_top_of_a_page_continues_the_clause_before():
    next_page = header()
    next_page += row(79.6, (197.2, "upkeep and recovery of such Materials.", REG))
    next_page += row(93.7, (197.2, "Special Conditions of Contract.", REG))
    next_page += row(196.3, (62.2, "Sheds, Stores,", BOLD), (150.7, "4.21", BOLD), (197.2, "It shall be the responsibility", REG))
    next_page += row(210.4, (62.2, "Yards", BOLD), (197.2, "of the Contractor.", REG))
    clauses, readings = read_pages([(33, next_page), (32, page_32())])
    assert [c.number for c in clauses] == ["4.17", "4.18", "4.21"]
    assert clauses[1].text.endswith("upkeep and recovery of such Materials.\nSpecial Conditions of Contract.")
    assert (clauses[1].page_start, clauses[1].page_end) == (32, 33)
    assert clauses[2].margin_title == "Sheds, Stores, Yards"
    assert readings[1].unplaced == []


def test_page_without_columns_gives_nothing_invented():
    short = read_page(7, header() + row(110.0, (136.9, "1.1", BOLD), (190.9, "In the Contract", REG)))
    assert short.clauses == []  # header outnumbers the wording: size must be given
    reading = read_page(1, row(300.0, (200.0, "GENERAL CONDITIONS OF CONTRACT", BOLD)))
    assert reading.clauses == [] and reading.text_column_x is None
    assert reading.unplaced == ["GENERAL CONDITIONS OF CONTRACT"]


def big(n: int = 6, x: float = 196.3, start: float = 500.0) -> List[Dict[str, Any]]:
    words: List[Dict[str, Any]] = []
    for i in range(n):
        words += row(start + 14.1 * i, (x, "ordinary wording line of the clause", REG))
    return words


def test_page_of_indented_lists_keeps_the_first_words_of_ordinary_lines():
    words = row(85.6, (62.2, "General", BOLD), (150.7, "4.1", BOLD), (196.3, "The Contractor shall:", REG))
    for i in range(8):
        words += row(100.0 + 14.1 * i, (198.0, "(a)", REG), (216.0, "an indented list line here", REG))
    words += row(230.0, (196.3, "The Contractor acknowledges", REG))
    words += row(244.1, (196.3, "securing all permits.", REG))
    reading = read_page(19, words)
    assert reading.unplaced == []
    assert "(a) an indented list line here" in reading.clauses[0].text
    assert reading.clauses[0].text.endswith("The Contractor acknowledges\nsecuring all permits.")


def test_first_line_hanging_left_of_the_column_still_starts_a_clause():
    words = row(85.6, (62.2, "Commenceme", BOLD), (150.7, "8.1", BOLD), (176.0, "The Contractor shall commence", REG))
    words += row(99.7, (62.2, "nt of Works", BOLD), (196.3, "the Works on the date.", REG))
    words += big()
    reading = read_page(53, words)
    assert [(c.number, c.margin_title) for c in reading.clauses] == [("8.1", "Commenceme nt of Works")]
    assert reading.clauses[0].text.startswith("The Contractor shall commence\nthe Works on the date.")
    assert reading.unplaced == []


def test_number_printed_with_a_space_and_number_over_its_title():
    words = row(85.6, (62.2, "Discoveries", BOLD), (150.7, "4.", BOLD), (162.0, "29", BOLD), (196.3, "All fossils found", REG))
    words += row(120.0, (62.2, "Application", BOLD), (120.0, "fo", BOLD), (148.0, "11.4", BOLD), (196.3, "The Contractor shall apply", REG))
    words += row(134.1, (62.2, "Interim Payme", BOLD), (196.3, "for payment monthly.", REG))
    words += big()
    reading = read_page(35, words)
    assert [(c.number, c.margin_title) for c in reading.clauses] == [
        ("4.29", "Discoveries"),
        ("11.4", "Application fo Interim Payme"),
    ]


def test_title_that_begins_just_above_its_number_and_bold_list_labels():
    words = row(85.6, (62.2, "Default of Employer", BOLD), (150.7, "13.3", BOLD))
    words += row(94.0, (62.2, "Notice by", BOLD))
    words += row(99.7, (150.7, "13.3.1", BOLD), (196.3, "In the event of the Employer:", REG))
    words += row(108.0, (62.2, "Contractor", BOLD))
    words += row(113.8, (170.0, "(i)", BOLD), (196.3, "failing to pay", REG))
    words += big()
    reading = read_page(77, words)
    assert [(c.number, c.margin_title) for c in reading.clauses] == [
        ("13.3", "Default of Employer"),
        ("13.3.1", "Notice by Contractor"),
    ]
    assert "(i) failing to pay" in reading.clauses[1].text


def test_a_number_inside_the_wording_is_not_a_clause():
    # Page with only list lines: the reference "4.5 to 4.6" starts a wrapped line.
    first = row(85.6, (62.2, "Breach", BOLD), (150.7, "4.7", BOLD), (196.3, "Any breach of Sub-clauses", REG)) + big()
    second: List[Dict[str, Any]] = []
    for i in range(6):
        second += row(100.0 + 14.1 * i, (225.0, "an indented list line here", REG))
    second += row(200.0, (196.3, "4.5 to 4.6 shall entitle the Employer", REG))
    second += row(214.1, (196.3, "2 copies shall be given", REG))
    clauses, readings = read_pages([(27, first), (28, second)])
    assert [c.number for c in clauses] == ["4.7"]
    assert "4.5 to 4.6 shall entitle the Employer" in clauses[0].text
    assert "2 copies shall be given" in clauses[0].text


def test_number_column_that_moves_with_the_wording_column_is_followed():
    first = row(85.6, (56.9, "Assignment", BOLD), (125.8, "4.5", BOLD), (163.1, "The Contractor shall not", REG)) + big(x=163.1)
    second = row(85.6, (62.2, "Breach", BOLD), (150.7, "4.7", BOLD), (196.3, "Any breach shall entitle", REG)) + big()
    third = row(85.6, (62.2, "Setting Out", BOLD), (150.7, "4.8", BOLD), (196.3, "The Contractor shall set out", REG)) + big()
    clauses, readings = read_pages([(26, first), (27, second), (28, third)])
    assert [c.number for c in clauses] == ["4.5", "4.7", "4.8"]
    assert [r.number_column_x for r in readings] == [125.8, 150.7, 150.7]


def test_number_printed_below_the_first_line_of_its_paragraph():
    # 16.9 on page 86: paragraph opens at 548.5, number stands at 552.4.
    words = row(500.0, (62.2, "Release", BOLD), (153.7, "16.8", BOLD), (196.2, "If under the law the parties", REG))
    words += row(514.1, (196.2, "are released from further performance,", REG))
    words += row(528.4, (196.2, "Sub-Clause.", REG))
    words += row(548.5, (196.2, "If the Contractor is prevented from performing", REG))
    words += row(552.4, (62.2, "Consequences", BOLD), (153.7, "16.9", BOLD))
    words += row(562.6, (196.2, "under the Contract by Force Majeure", REG))
    words += big(x=196.2, start=640.0)
    reading = read_page(86, words)
    last = reading.clauses[1]
    assert last.number == "16.9" and not last.starts_mid_paragraph
    assert last.lines_taken_from_above == 1 and last.start_needs_review
    assert not reading.clauses[0].start_needs_review
    assert last.text.startswith("If the Contractor is prevented from performing\nunder the Contract by Force Majeure")
    assert reading.clauses[0].text.endswith("Sub-Clause.")


def test_number_printed_beside_the_middle_of_a_paragraph_is_flagged_not_guessed():
    # 11.3.1 on page 64: the sentence runs on from the lines above the number.
    words = row(480.0, (153.7, "11.3", BOLD), (196.1, "Provisional payment may be made to the", REG))
    words += row(494.2, (196.1, "Contractor after these materials are brought", REG))
    words += row(508.3, (196.1, "to Site, against an Indemnity", REG))
    words += row(522.4, (196.1, "Bond duly executed. The payment", REG))
    words += row(534.1, (153.7, "11.3.1", BOLD))
    words += row(536.5, (196.1, "shall be limited to 80% of the value.", REG))
    words += big(x=196.1, start=600.0)
    reading = read_page(64, words)
    assert [(c.number, c.starts_mid_paragraph) for c in reading.clauses] == [("11.3", False), ("11.3.1", True)]
    assert reading.clauses[1].text.startswith("shall be limited")


def test_title_whose_first_line_stands_a_full_line_above_its_number():
    # 12.5 on page 73.
    words = row(80.0, (57.7, "Variation", BOLD), (153.7, "12.4", BOLD), (196.2, "The Engineer shall decide.", REG))
    words += row(94.1, (57.7, "Procedure", BOLD), (196.2, "to the", REG))
    words += row(119.8, (57.7, "Variation in the", BOLD))
    words += row(121.9, (196.2, "extent of work done will be paid.", REG))
    words += row(133.9, (57.7, "Bill of Quantities", BOLD))
    words += row(139.9, (153.7, "12.5", BOLD))
    words += row(142.0, (196.2, "i) The quantities are approximate,", REG))
    words += big(x=196.2, start=200.0)
    reading = read_page(73, words)
    assert [(c.number, c.margin_title) for c in reading.clauses] == [
        ("12.4", "Variation Procedure"),
        ("12.5", "Variation in the Bill of Quantities"),
    ]


def test_number_centred_on_a_three_line_paragraph_and_tight_definitions_untouched():
    words = row(60.0, (136.9, "1.1.1.1", REG), (190.9, "“A” means the first thing", REG))
    words += row(74.1, (190.9, "as stated here.", REG))
    words += row(88.2, (136.9, "1.1.1.2", REG), (190.9, "“B” means the second thing.", REG))
    words += row(120.0, (190.9, "(a) The recovery of Advances shall commence when", REG))
    words += row(134.1, (190.9, "the work has been paid and it will be completed by", REG))
    words += row(140.1, (136.9, "11.3.2", BOLD))
    words += row(148.2, (190.9, "the time of original Date of Completion.", REG))
    words += big(x=190.9, start=300.0)
    reading = read_page(65, words)
    by_number = {c.number: c for c in reading.clauses}
    assert by_number["1.1.1.1"].text.endswith("as stated here.")
    assert by_number["1.1.1.2"].text == "“B” means the second thing."
    assert by_number["11.3.2"].text.startswith("(a) The recovery of Advances shall commence when")
    assert not any(c.starts_mid_paragraph for c in reading.clauses)


def test_taking_a_line_back_never_empties_the_clause_before():
    # 13.2.4 / 13.2.5 on page 76: the only line of 13.2.4 stays with it.
    words = row(200.0, (153.7, "13.2.4", BOLD))
    words += row(236.5, (196.2, "The decision to terminate shall not prejudice any", REG))
    words += row(240.4, (153.7, "13.2.5", BOLD))
    words += row(250.6, (196.2, "other rights of the Employer under the Contract.", REG))
    words += big(x=196.2, start=320.0)
    reading = read_page(76, words)
    first, second = reading.clauses
    assert first.text == "The decision to terminate shall not prejudice any"
    assert second.starts_mid_paragraph and second.lines_taken_from_above == 0


def test_page_whose_columns_change_part_way_down():
    # Page 26: wording at 162.4 with number at 125.8, then wording at 196.4 with 4.6 at 150.7.
    words = row(226.3, (125.8, "4.5.4", BOLD), (163.1, "The Contractor shall resolve matters.", REG))
    for i in range(8):
        words += row(246.7 + 14.1 * i, (162.4, "wording of the earlier clause runs here.", REG))
    for i in range(6):
        words += row(411.7 + 14.1 * i, (196.4, "wording printed further to the right.", REG))
    words += row(665.2, (62.2, "Assignment", BOLD), (130.8, "of", BOLD), (150.7, "4.6", BOLD), (196.8, "The Contractor shall not assign", REG))
    words += row(679.3, (62.2, "Obligations", BOLD), (196.3, "without consent.", REG))
    reading = read_page(26, words)
    assert [(c.number, c.margin_title) for c in reading.clauses] == [
        ("4.5.4", ""),
        ("4.6", "Assignment of Obligations"),
    ]
    assert reading.clauses[1].text == "The Contractor shall not assign\nwithout consent."

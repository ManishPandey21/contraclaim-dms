"""Read clause wording from pages printed with a margin-title column.

Some conditions of contract print three columns: a short title in the left
margin (bold), the clause number, and the clause wording.  Reading such a page
line by line mixes the margin title into the wording ("Environment
environment (both on and off the Site)...").  This reader takes the words of
a page with their positions and font, as ``pdfplumber`` gives them
(``extract_words(extra_attrs=["size", "fontname"])``), finds the columns of
that page, and returns each clause with its number, its margin title and its
wording kept apart.

The column positions differ from page to page, so nothing here is a fixed
coordinate: the wording column is found on each page from the words
themselves.  The reader is pure (no file or database access) and invents
nothing: words it cannot place are returned in ``unplaced`` for a person to
look at.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

Word = Mapping[str, Any]

_NUMBER_RE = re.compile(r"^\d{1,2}(?:\.\d{1,3}){0,4}\.?$")
_LINE_TOLERANCE = 3.0
_COLUMN_SLACK = 4.0
_SMALL_PRINT = 0.6
_HEADING_EXTRA = 1.0
_NUMBER_CLEARANCE = 20.0
_SUSPECT_JUMP = 15.0
_LINE_PITCH_MAX = 17.0
_NUMBER_SAG = 32.0
_SENTENCE_ENDS = (".", ":", ";")
_TITLE_LEAD = 9.0
_SPLIT_HEAD_RE = re.compile(r"^\d{1,2}\.$")
_SPLIT_TAIL_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){0,3}\.?$")


@dataclass
class MarginClause:
    """One numbered provision as printed."""

    number: str
    margin_title: str = ""
    text: str = ""
    page_start: int = 0
    page_end: int = 0
    number_is_bold: bool = False
    # The number is printed beside the middle of a paragraph, so where this
    # clause's wording begins cannot be told from the page: a person decides.
    starts_mid_paragraph: bool = False
    # Lines above the number that were taken as the start of this clause
    # because the number is printed below the opening of its paragraph.  More
    # than none means a person should confirm the start against the page.
    lines_taken_from_above: int = 0

    @property
    def start_needs_review(self) -> bool:
        return self.starts_mid_paragraph or self.lines_taken_from_above > 0

    @property
    def level(self) -> int:
        return self.number.count(".") + 1


@dataclass
class PageReading:
    """What one page gave."""

    page: int
    clauses: List[MarginClause] = field(default_factory=list)
    # Wording at the top of the page that continues the previous page's clause.
    carried_text: str = ""
    carried_margin: str = ""
    headings: List[str] = field(default_factory=list)
    unplaced: List[str] = field(default_factory=list)
    text_column_x: Optional[float] = None
    number_column_x: Optional[float] = None
    text_column_suspect: bool = False
    has_margin_layout: bool = False


def _is_bold(word: Word) -> bool:
    return "bold" in str(word.get("fontname", "")).lower()


def _size(word: Word) -> float:
    try:
        return float(word.get("size", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def _body_size(words: Sequence[Word]) -> float:
    sizes = Counter(round(_size(w), 1) for w in words if str(w.get("text", "")).strip())
    if not sizes:
        return 0.0
    # The most common size; the larger one on a tie (wording, not small print).
    best = max(sizes.items(), key=lambda item: (item[1], item[0]))
    return best[0]


def _lines(words: Iterable[Word]) -> List[List[Word]]:
    ordered = sorted(words, key=lambda w: (float(w["top"]), float(w["x0"])))
    lines: List[List[Word]] = []
    for word in ordered:
        if lines and abs(float(word["top"]) - float(lines[-1][0]["top"])) <= _LINE_TOLERANCE:
            lines[-1].append(word)
        else:
            lines.append([word])
    for line in lines:
        line.sort(key=lambda w: float(w["x0"]))
    return lines


def _join(words: Iterable[Word]) -> str:
    return " ".join(str(w["text"]) for w in words).strip()


def _join_split_numbers(line: List[Word]) -> List[Word]:
    """"4." followed closely by "29" is the number 4.29 printed with a space."""
    out: List[Word] = []
    for word in line:
        if (
            out
            and _SPLIT_HEAD_RE.match(str(out[-1]["text"]))
            and _SPLIT_TAIL_RE.match(str(word["text"]))
            and float(word["x0"]) - float(out[-1]["x1"]) < 8.0
        ):
            head = out[-1]
            merged = dict(head)
            merged["text"] = f"{head['text']}{word['text']}"
            merged["x1"] = word["x1"]
            out[-1] = merged
        else:
            out.append(word)
    return out


def _number_candidate(line: Sequence[Word]) -> Optional[int]:
    """Index of the first word that reads as a clause number and has only
    bold words (a margin title) before it."""
    for index, word in enumerate(line):
        if _NUMBER_RE.match(str(word["text"])):
            return index
        if not _is_bold(word):
            return None
    return None


def _text_column(lines: Sequence[Sequence[Word]]) -> Optional[float]:
    """Left edge of the wording column: the leftmost place where a fair share
    of regular-weight lines begin.  Margin titles are bold and do not vote;
    neither does the first line of a clause, which may hang to the left.  The
    most common start is not used: on a page of indented lists that is the
    list indent."""
    starts: Counter = Counter()
    for line in lines:
        if _number_candidate(line) is not None:
            continue
        regular = [w for w in line if not _is_bold(w)]
        if regular:
            starts[round(float(regular[0]["x0"]) / 2.0) * 2.0] += 1
    total = sum(starts.values())
    if total < 2:
        return None
    need = max(2, -(-total // 10))
    fair = sorted(x for x, votes in starts.items() if votes >= need)
    if fair:
        edge = fair[0]
    else:
        # Too few lines for a share: the most common start, leftmost on a tie.
        edge = max(starts.items(), key=lambda item: (item[1], -item[0]))[0]
    exact = [
        float(w["x0"])
        for line in lines
        for w in line
        if not _is_bold(w) and abs(float(w["x0"]) - edge) <= 1.5
    ]
    return min(exact) if exact else edge


def read_page(
    page: int,
    words: Sequence[Word],
    body_size: Optional[float] = None,
    number_column_hint: Optional[float] = None,
    previous_text_column: Optional[float] = None,
) -> PageReading:
    """Separate one page into clauses, margin titles and wording.

    ``body_size`` is the font size of the wording.  Left out, it is the most
    common size on this page, which is wrong on a nearly empty page where the
    running header has more words than the wording: ``read_pages`` takes it
    from all the pages together.  ``number_column_hint`` is where the page
    before printed its clause numbers and ``previous_text_column`` where it
    began its wording; both are used only to doubt a page whose wording
    column seems to have jumped to the right.
    """
    reading = PageReading(page=page)
    live = [w for w in words if str(w.get("text", "")).strip()]
    body = body_size if body_size else _body_size(live)
    if not body:
        return reading

    kept: List[Word] = []
    for word in live:
        size = _size(word)
        if size and size < body - _SMALL_PRINT:
            continue  # running header, footer, page number
        kept.append(word)

    heading_words = [w for w in kept if _size(w) > body + _HEADING_EXTRA]
    for line in _lines(heading_words):
        reading.headings.append(_join(line))
    kept = [w for w in kept if _size(w) <= body + _HEADING_EXTRA]

    lines = [_join_split_numbers(line) for line in _lines(kept)]
    edge = _text_column(lines)
    reading.text_column_x = edge
    if edge is None:
        reading.unplaced = [_join(line) for line in lines]
        return reading

    # Clause numbers stand well clear of the wording column, to its left.
    # On a page where every line is indented the column found above is the
    # indent, not the true column; such a page shows as a jump to the right
    # from the page before.  The jump can also be real (the columns do move),
    # so only this is refused there: a regular-weight number standing exactly
    # where the page before began its wording, which is a reference at the
    # start of a wrapped line.
    suspect = previous_text_column is not None and edge > previous_text_column + _SUSPECT_JUMP
    found: Dict[int, int] = {}
    for line_no, line in enumerate(lines):
        index = _number_candidate(line)
        if index is None:
            continue
        word = line[index]
        x0 = float(word["x0"])
        if x0 > edge - _NUMBER_CLEARANCE:
            # A page can change its columns part-way down, so the page's
            # wording column is not the only measure: a bold number that
            # stands clear of the wording on its own line also counts.
            after = line[index + 1 :]
            clear_on_line = bool(after) and float(after[0]["x0"]) - x0 >= _NUMBER_CLEARANCE
            if not (_is_bold(word) and clear_on_line and x0 <= edge):
                continue
        if "." not in str(word["text"]).rstrip(".") and index > 0:
            # A bare whole number after title words: only when it stands clear.
            if x0 <= float(line[index - 1]["x1"]) + 3.0:
                continue
        found[line_no] = index
    numbers: Dict[int, int] = {}
    for line_no, index in found.items():
        word = lines[line_no][index]
        x0 = float(word["x0"])
        if (
            suspect
            and not _is_bold(word)
            and previous_text_column is not None
            and abs(x0 - previous_text_column) <= _COLUMN_SLACK
        ):
            continue
        numbers[line_no] = index
    number_xs = sorted(float(lines[n][i]["x0"]) for n, i in numbers.items())
    number_x: Optional[float] = number_xs[0] if number_xs else number_column_hint
    reading.number_column_x = number_x
    reading.text_column_suspect = suspect
    margin_limit = (number_x if number_x is not None else edge - 40.0) - 5.0

    current: Optional[MarginClause] = None
    # Wording lines in page order: [top, text, owner clause or None, on a number line].
    wording_lines: List[List[Any]] = []
    # Margin title lines as (top, text, clause open when the line was read).
    margin_lines: List[Tuple[float, str, Optional[MarginClause]]] = []
    starts: List[Tuple[float, MarginClause]] = []

    for line_no, line in enumerate(lines):
        top = float(line[0]["top"])
        index = numbers.get(line_no)
        on_number_line = index is not None
        if index is not None:
            before, number_word, wording = list(line[:index]), line[index], list(line[index + 1 :])
            number_top = float(number_word["top"])
            current = MarginClause(
                number=str(number_word["text"]).rstrip("."),
                page_start=page,
                page_end=page,
                number_is_bold=_is_bold(number_word),
            )
            reading.clauses.append(current)
            starts.append((number_top, current))
            if before:
                margin_lines.append((top, _join(before), current))
        else:
            title: List[Word] = []
            if line and _is_bold(line[0]) and float(line[0]["x0"]) < margin_limit:
                for word in line:
                    if not _is_bold(word) or float(word["x0"]) >= margin_limit:
                        break
                    title.append(word)
            wording = list(line[len(title) :])
            if title:
                margin_lines.append((top, _join(title), current))
            stray = [w for w in wording if float(w["x0"]) < margin_limit]
            if stray:
                reading.unplaced.append(_join(stray))
                wording = [w for w in wording if float(w["x0"]) >= margin_limit]

        if wording:
            text = _join(wording)
            wording_top = float(wording[0]["top"])
            wording_lines.append([wording_top, text, current, on_number_line])

    # The number is often printed lower than the first line of its paragraph
    # (it is centred on the paragraph).  When the line above a clause's first
    # line runs on into it, the clause is taken back to the opening of that
    # paragraph if the opening is close above the number; otherwise the start
    # cannot be told from the page and the clause is flagged for a person.
    for number_top, clause in starts:
        first = next((i for i, entry in enumerate(wording_lines) if entry[2] is clause), None)
        if first is None or first == 0:
            continue
        above = wording_lines[first - 1]
        runs_on = (
            0.0 < wording_lines[first][0] - above[0] <= _LINE_PITCH_MAX
            and not str(above[1]).rstrip().endswith(_SENTENCE_ENDS)
        )
        if not runs_on:
            continue
        opening = first - 1
        while (
            opening > 0
            and not wording_lines[opening][3]
            and wording_lines[opening][0] - wording_lines[opening - 1][0] <= _LINE_PITCH_MAX
        ):
            opening -= 1
        donor = wording_lines[opening][2]
        left_to_donor = sum(1 for entry in wording_lines[:opening] if entry[2] is donor)
        if (
            wording_lines[opening][3]
            or number_top - wording_lines[opening][0] > _NUMBER_SAG
            # Never leave the clause before with nothing on this page.
            or (donor is not None and left_to_donor == 0)
        ):
            clause.starts_mid_paragraph = True
            continue
        for entry in wording_lines[opening:first]:
            entry[2] = clause
        clause.lines_taken_from_above = first - opening

    carried = [str(text) for _, text, owner, _ in wording_lines if owner is None]
    for clause in reading.clauses:
        clause.text = "\n".join(str(text) for _, text, owner, _ in wording_lines if owner is clause)

    # A title line just above a number (up to half a line) is that clause's
    # title, and so are the title lines directly above it that do not stand
    # beside the clause before; any other goes to the clause that was open.
    owners: List[Optional[MarginClause]] = [open_clause for _, _, open_clause in margin_lines]
    number_tops = [number_top for number_top, _ in starts]
    for position, (top, _text, _open) in enumerate(margin_lines):
        for start_no, (number_top, clause) in enumerate(starts):
            if not 0.0 < number_top - top <= _TITLE_LEAD:
                continue
            owners[position] = clause
            floor = (number_tops[start_no - 1] + _LINE_PITCH_MAX) if start_no > 0 else float("-inf")
            back = position - 1
            while (
                back >= 0
                and margin_lines[back + 1][0] - margin_lines[back][0] <= _LINE_PITCH_MAX
                and margin_lines[back][0] > floor
                and not any(abs(margin_lines[back][0] - t) <= _LINE_TOLERANCE for t in number_tops)
            ):
                owners[back] = clause
                back -= 1
            break
    titles: Dict[int, List[str]] = {}
    carried_margin: List[str] = []
    for (_top, text, _open), owner in zip(margin_lines, owners):
        if owner is None:
            carried_margin.append(text)
        else:
            titles.setdefault(id(owner), []).append(text)
    for clause in reading.clauses:
        clause.margin_title = " ".join(titles.get(id(clause), [])).strip()
    reading.carried_text = "\n".join(carried)
    reading.carried_margin = " ".join(carried_margin).strip()
    reading.has_margin_layout = bool(margin_lines)
    return reading


def read_pages(pages: Sequence[Tuple[int, Sequence[Word]]]) -> Tuple[List[MarginClause], List[PageReading]]:
    """Read consecutive pages; wording at the top of a page continues the
    clause that was open at the foot of the page before."""
    clauses: List[MarginClause] = []
    readings: List[PageReading] = []
    body = _body_size([w for _, words in pages for w in words if str(w.get("text", "")).strip()])
    hint: Optional[float] = None
    column: Optional[float] = None
    for page, words in sorted(pages, key=lambda item: item[0]):
        reading = read_page(
            page, words, body_size=body or None, number_column_hint=hint, previous_text_column=column
        )
        if reading.clauses and reading.number_column_x is not None:
            hint = reading.number_column_x
        if reading.text_column_x is not None and (reading.clauses or not reading.text_column_suspect):
            column = reading.text_column_x
        readings.append(reading)
        if reading.carried_text or reading.carried_margin:
            if clauses and clauses[-1].page_end in (page - 1, page):
                last = clauses[-1]
                if reading.carried_text:
                    last.text = f"{last.text}\n{reading.carried_text}" if last.text else reading.carried_text
                    last.page_end = page
                if reading.carried_margin:
                    last.margin_title = f"{last.margin_title} {reading.carried_margin}".strip()
            else:
                reading.unplaced.extend(t for t in (reading.carried_margin, reading.carried_text) if t)
        clauses.extend(reading.clauses)
    return clauses, readings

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


@dataclass
class MarginClause:
    """One numbered provision as printed."""

    number: str
    margin_title: str = ""
    text: str = ""
    page_start: int = 0
    page_end: int = 0
    number_is_bold: bool = False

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


def _text_column(lines: Sequence[Sequence[Word]]) -> Optional[float]:
    """Left edge of the wording column: where regular-weight lines most often
    begin.  Margin titles are bold and so do not vote."""
    starts: Counter = Counter()
    for line in lines:
        regular = [w for w in line if not _is_bold(w) and not _NUMBER_RE.match(str(w["text"]))]
        if regular:
            starts[round(float(regular[0]["x0"]) / 2.0) * 2.0] += 1
    if not starts:
        return None
    edge, votes = max(starts.items(), key=lambda item: (item[1], -item[0]))
    if votes < 2:
        return None
    # The exact smallest x0 inside the winning two-point bucket.
    exact = [
        float(w["x0"])
        for line in lines
        for w in line
        if not _is_bold(w) and abs(float(w["x0"]) - edge) <= 1.5
    ]
    return min(exact) if exact else edge


def read_page(page: int, words: Sequence[Word], body_size: Optional[float] = None) -> PageReading:
    """Separate one page into clauses, margin titles and wording.

    ``body_size`` is the font size of the wording.  Left out, it is the most
    common size on this page, which is wrong on a nearly empty page where the
    running header has more words than the wording: ``read_pages`` takes it
    from all the pages together.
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

    lines = _lines(kept)
    edge = _text_column(lines)
    reading.text_column_x = edge
    if edge is None:
        reading.unplaced = [_join(line) for line in lines]
        return reading

    current: Optional[MarginClause] = None
    margin_parts: Dict[int, List[str]] = {}
    carried: List[str] = []
    carried_margin: List[str] = []
    saw_margin = False

    for line in lines:
        left = [w for w in line if float(w["x0"]) < edge - _COLUMN_SLACK]
        wording = [w for w in line if float(w["x0"]) >= edge - _COLUMN_SLACK]

        number_word: Optional[Word] = None
        if left and _NUMBER_RE.match(str(left[-1]["text"])):
            candidate = left[-1]
            others = left[:-1]
            # The number stands clear of the margin title, to its right.
            if not others or float(candidate["x0"]) > float(others[-1]["x1"]) + 3.0:
                number_word = candidate
                left = others

        if number_word is not None:
            current = MarginClause(
                number=str(number_word["text"]).rstrip("."),
                page_start=page,
                page_end=page,
                number_is_bold=_is_bold(number_word),
            )
            reading.clauses.append(current)
            margin_parts[id(current)] = []

        if left:
            title = _join(left)
            if all(_is_bold(w) for w in left):
                saw_margin = True
                if current is not None:
                    margin_parts[id(current)].append(title)
                else:
                    carried_margin.append(title)
            else:
                reading.unplaced.append(title)

        if wording:
            text = _join(wording)
            if current is not None:
                current.text = f"{current.text}\n{text}" if current.text else text
            else:
                carried.append(text)

    for clause in reading.clauses:
        clause.margin_title = " ".join(margin_parts.get(id(clause), [])).strip()
    reading.carried_text = "\n".join(carried)
    reading.carried_margin = " ".join(carried_margin).strip()
    reading.has_margin_layout = saw_margin
    return reading


def read_pages(pages: Sequence[Tuple[int, Sequence[Word]]]) -> Tuple[List[MarginClause], List[PageReading]]:
    """Read consecutive pages; wording at the top of a page continues the
    clause that was open at the foot of the page before."""
    clauses: List[MarginClause] = []
    readings: List[PageReading] = []
    body = _body_size([w for _, words in pages for w in words if str(w.get("text", "")).strip()])
    for page, words in sorted(pages, key=lambda item: item[0]):
        reading = read_page(page, words, body_size=body or None)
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

"""Passages the system notices in a verified decision, offered to a person.

``extract_candidates`` reads the pages of a decision document and picks out
paragraphs that read like a party's recited submission, an observation, the
authority's reasoning, a finding or an operative decision. It is a set of
written rules (``decision_passages.v1``), not a model, so the same pages
always give the same candidates and each candidate names the rule that
matched.

A candidate is nothing: it is not stored, has no standing and is not in the
graph. An authorised person reads it against the page, corrects its kind or
wording, and records it; the record keeps that it began as a system proposal.
A different authorised person then verifies it, as for any passage.

The rules lean one way on purpose. A paragraph that recites what a party
says is offered as that party's submission even when it also contains words
of decision ("the Claimant submits that the Tribunal should hold ..."), so
the system never proposes a party's case as a finding.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

__all__ = ["DETECTOR_VERSION", "MAX_CANDIDATES", "extract_candidates"]

DETECTOR_VERSION = "decision_passages.v1"
MAX_CANDIDATES = 60
_MIN, _MAX = 60, 4000

_PARTY = r"(?:claimants?|respondents?|contractors?|employers?|petitioners?|appellants?|applicants?|defendants?|plaintiffs?)"
_AUTHORITY = (
    r"(?:(?:the|this)\s+(?:arbitral\s+)?(?:tribunal|court|bench|engineer|arbitrator|adjudicator|board|dab|daab)|we|i)"
)

_SUBMISSION = re.compile(
    rf"\b(?:the\s+)?(?:learned\s+)?(?:counsel\s+for\s+(?:the\s+)?)?({_PARTY})(?:['’]s)?\s+"
    r"(?:has\s+|have\s+|had\s+|further\s+|also\s+|then\s+)*"
    r"(?:submit(?:s|ted)?|contend(?:s|ed)?|argue[sd]?|assert(?:s|ed)?|plead(?:s|ed)?|urge[sd]?|maintain(?:s|ed)?|"
    r"allege[sd]?|claim(?:s|ed)?\s+that|rel(?:y|ies|ied)\s+(?:up)?on|case\s+is|stand\s+is|position\s+is)\b"
    rf"|\b(?:according\s+to|it\s+(?:is|was)\s+(?:the\s+)?(?:case|contention|submission|argument)\s+of)\s+(?:the\s+)?({_PARTY})\b"
    rf"|\b(?:submissions?|contentions?|arguments?)\s+of\s+(?:the\s+)?({_PARTY})\b",
    re.I,
)

_RULES: Tuple[Tuple[str, str, "re.Pattern[str]"], ...] = (
    ("operative_decision", "awards_directs_or_orders", re.compile(
        rf"\b{_AUTHORITY}\s+(?:hereby\s+|accordingly\s+|therefore\s+)*(?:award|direct|order|declare|allow|dismiss|reject)s?\b"
        r"|\bit\s+is\s+(?:hereby\s+|accordingly\s+)?(?:ordered|directed|declared|awarded|decreed)\b"
        r"|\b(?:claim|counter-?claim|petition|appeal|application)\s+(?:no\.?\s*\w+\s+)?(?:is|are|stands?)\s+"
        r"(?:hereby\s+|accordingly\s+|partly\s+|partially\s+)*(?:allowed|dismissed|rejected|granted|refused|disposed\s+of)\b"
        rf"|\b(?:the\s+)?{_PARTY}\s+(?:shall|is\s+directed\s+to|is\s+ordered\s+to)\s+pay\b"
        r"|\bis\s+entitled\s+to\s+an?\s+(?:extension\s+of\s+time|sum|amount|award)\b"
        r"|\bis\s+hereby\s+determined\b", re.I)),
    ("finding", "finds_holds_or_concludes", re.compile(
        rf"\b{_AUTHORITY}\s+(?:accordingly\s+|therefore\s+|thus\s+|hereby\s+|also\s+|further\s+)*"
        r"(?:find|hold|conclude|determine|decide)s?\s+(?:that|as)\b"
        rf"|\b{_AUTHORITY}\s+(?:is|am|are)\s+(?:of\s+the\s+(?:considered\s+)?(?:view|opinion)|satisfied|unable\s+to\s+accept|"
        r"not\s+persuaded)\b"
        r"|\bit\s+is\s+(?:accordingly\s+|therefore\s+|hereby\s+)?(?:held|found|concluded)\s+that\b"
        r"|\b(?:issue|point)\s+(?:no\.?\s*)?\w+\s+is\s+(?:accordingly\s+|therefore\s+)?(?:answered|decided)\b", re.I)),
    ("reasoning", "gives_reasons", re.compile(
        r"\bfor\s+(?:the|these)\s+(?:foregoing\s+|above\s+|aforesaid\s+)?reasons\b"
        r"|\bin\s+(?:view|light)\s+of\s+the\s+(?:above|foregoing|aforesaid)\b"
        rf"|\b(?:the\s+)?reason(?:s|ing)?\s+(?:of|given\s+by)\s+{_AUTHORITY}\b", re.I)),
    ("observation", "notes_or_observes", re.compile(
        rf"\b{_AUTHORITY}\s+(?:also\s+|further\s+)?(?:note|observe|record)s?\s+that\b"
        r"|\bit\s+is\s+(?:noted|observed|recorded|not\s+in\s+dispute|common\s+ground|an?\s+admitted\s+position)\b", re.I)),
)

_NUMBERED = re.compile(r"^\s*(?:para(?:graph)?\.?\s*)?[\(\[]?(\d{1,4}(?:\.\d{1,3}){0,3})[\)\].:]?\s+(?=\S)", re.I)


def _paragraphs(text: str) -> Iterable[str]:
    """Paragraphs of one page: blank-line blocks, or numbered lines when the page has no blank lines."""
    blocks = [block for block in re.split(r"\n\s*\n", text) if block.strip()]
    if len(blocks) <= 1:
        current: List[str] = []
        blocks = []
        for line in text.splitlines():
            if _NUMBERED.match(line) and current:
                blocks.append("\n".join(current))
                current = []
            if line.strip():
                current.append(line)
        if current:
            blocks.append("\n".join(current))
    return blocks


def _classify(paragraph: str) -> Optional[Tuple[str, str, Optional[str]]]:
    """``(kind, rule, party)`` for a paragraph, or nothing. A recited submission is tested first."""
    said = _SUBMISSION.search(paragraph)
    if said:
        party = next((group for group in said.groups() if group), "") or ""
        return "party_submission", "recites_a_party", party.rstrip("sS").capitalize() or None
    for kind, rule, pattern in _RULES:
        if pattern.search(paragraph):
            return kind, rule, None
    return None


def extract_candidates(pages: Sequence[Tuple[int, Any]]) -> List[Dict[str, Any]]:
    """Candidate passages from ``(page_number, text)`` pairs, in page order. Stores nothing."""
    out: List[Dict[str, Any]] = []
    seen = set()
    for number, text in pages:
        for block in _paragraphs(str(text or "")):
            wording = " ".join(block.split())
            if not _MIN <= len(wording) <= _MAX:
                continue
            found = _classify(wording)
            if not found or wording in seen:
                continue
            seen.add(wording)
            kind, rule, party = found
            numbered = _NUMBERED.match(wording)
            out.append({
                "passage_kind": kind,
                "text": wording,
                "page_start": int(number),
                "paragraph": numbered.group(1) if numbered else None,
                "attributed_to": party,
                "proposal": {"detector": DETECTOR_VERSION, "rule": rule},
            })
            if len(out) >= MAX_CANDIDATES:
                return out
    return out

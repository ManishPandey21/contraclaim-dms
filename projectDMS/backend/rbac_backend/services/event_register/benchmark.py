"""Measures for the register's benchmark. Pure functions over a gold set and what the system produced.

The gold set says which statements belong to which event. The system's
placement is compared pair by pair, so no mapping between gold events and the
system's own Event IDs has to be assumed:

* ``matching_precision``: of the pairs of statements the system put in the
  same event, the share the gold set also puts together. A pair that is wrongly
  together is a false attachment, the error that matters most, because it
  makes one party's statement part of another matter's chronology;
* ``matching_recall``: of the pairs the gold set puts together, the share the
  system put together. A miss here costs a reviewer a merge, not an error;
* ``events``: gold events that the system reproduced exactly, split or mixed;
* ``missed_material_events``: gold events marked material for which the
  system holds no event that is mostly theirs;
* ``review_workload``: what a reviewer has to do, counted as possible
  duplicates to decide and extra events to merge.
"""

from __future__ import annotations

from itertools import combinations
from typing import Any, Dict, List, Mapping, Set, Tuple

__all__ = ["TARGETS", "matching_scorecard", "meets_targets"]

#: Approved by the owner on 11 October 2026 (matching precision, no false automatic merge);
#: the recall figure is proposed in the plan and confirmed or adjusted after the first pilot measurement.
TARGETS = {"matching_precision": 0.90, "false_attachments": 0, "missed_material_events": 0}


def _pairs(groups: Mapping[str, Set[str]]) -> Set[Tuple[str, str]]:
    found: Set[Tuple[str, str]] = set()
    for members in groups.values():
        found.update(combinations(sorted(members), 2))  # type: ignore[arg-type]
    return found


def matching_scorecard(gold: Mapping[str, str], placed: Mapping[str, str],
                       material: Mapping[str, bool], flagged: Mapping[str, List[str]]) -> Dict[str, Any]:
    """Score a placement.

    ``gold``: statement id -> gold event. ``placed``: statement id -> the
    system's event. ``material``: gold event -> whether it is material.
    ``flagged``: statement id -> review flags the system raised on its development.
    """
    gold_groups: Dict[str, Set[str]] = {}
    for statement, event in gold.items():
        gold_groups.setdefault(event, set()).add(statement)
    system_groups: Dict[str, Set[str]] = {}
    for statement, event in placed.items():
        system_groups.setdefault(event, set()).add(statement)
    gold_pairs, system_pairs = _pairs(gold_groups), _pairs(system_groups)
    wrong = sorted(system_pairs - gold_pairs)
    exact = split = mixed = 0
    missed: List[str] = []
    for event, members in gold_groups.items():
        holders = {placed[s] for s in members if s in placed}
        clean = all(system_groups[h] <= members for h in holders)
        if holders and len(holders) == 1 and clean and system_groups[next(iter(holders))] == members:
            exact += 1
        elif holders and clean:
            split += 1
        else:
            mixed += 1
        mostly_theirs = any(len(system_groups[h] & members) * 2 > len(system_groups[h]) for h in holders)
        if material.get(event) and not mostly_theirs:
            missed.append(event)
    extra_events = max(len(system_groups) - len(gold_groups), 0)
    duplicates = sum(1 for flags in flagged.values() if "possible_duplicate" in flags)
    return {
        "statements": len(gold), "statements_placed": len(placed),
        "gold_events": len(gold_groups), "system_events": len(system_groups),
        "matching_precision": round(len(system_pairs & gold_pairs) / len(system_pairs), 3) if system_pairs else 1.0,
        "matching_recall": round(len(system_pairs & gold_pairs) / len(gold_pairs), 3) if gold_pairs else 1.0,
        "false_attachments": len(wrong), "false_attachment_pairs": [list(pair) for pair in wrong],
        "events": {"exact": exact, "split": split, "mixed": mixed},
        "missed_material_events": len(missed), "missed_material_event_ids": sorted(missed),
        "review_workload": {"possible_duplicates_to_decide": duplicates, "extra_events_to_merge": extra_events},
    }


def meets_targets(scorecard: Mapping[str, Any]) -> Dict[str, bool]:
    return {
        "matching_precision": scorecard["matching_precision"] >= TARGETS["matching_precision"],
        "false_attachments": scorecard["false_attachments"] <= TARGETS["false_attachments"],
        "missed_material_events": scorecard["missed_material_events"] <= TARGETS["missed_material_events"],
    }

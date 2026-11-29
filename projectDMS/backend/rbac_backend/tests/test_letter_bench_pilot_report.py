"""The pilot report's safety invariants catch each breach they name."""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "letter_bench_pilot_report.py"
spec = importlib.util.spec_from_file_location("letter_bench_pilot_report", SCRIPT)
report_module = importlib.util.module_from_spec(spec)
assert spec.loader is not None
sys.modules[spec.name] = report_module
spec.loader.exec_module(report_module)

T0 = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)


def _board(letter: str = "L1", **extra):
    return {"letter_id": letter, "stage": "composed", "created_at": T0, "draft_run_id": "R1", **extra}


def _approvals(*actors: str):
    stages = ["drafter", "reviewer", "final"]
    return [
        {"stage": stage, "approved_by": actor, "approved_at": T0 + timedelta(hours=4 + i)}
        for i, (stage, actor) in enumerate(zip(stages, actors))
    ]


def _run(**extra):
    base = {
        "run_id": "R1",
        "letter_id": "L1",
        "board_version": 3,
        "created_at": T0 + timedelta(hours=1),
        "grounding": [{"status": "supported", "classification": "documentary_fact", "material": True}],
        "approvals": [],
    }
    base.update(extra)
    return base


def _invariants(boards, runs):
    return report_module.build_report(boards, runs, [])["safety_invariants_must_be_zero"]


def test_a_clean_pilot_reports_zero_breaches_and_its_volumes() -> None:
    report = report_module.build_report([_board()], [_run(approvals=_approvals("d", "r", "a"))], [])
    assert set(report["safety_invariants_must_be_zero"].values()) == {0}
    assert report["volume"]["drafts_finally_approved"] == 1
    assert report["grounding"]["by_status"] == {"supported": 1}
    assert report["timing_hours"]["median_open_to_final_approval"] == 6.0


def test_each_breach_is_counted() -> None:
    unresolved = _run(
        approvals=_approvals("d", "r", "a"),
        grounding=[{"status": "unsupported", "classification": "documentary_fact", "material": True}],
    )
    assert _invariants([_board()], [unresolved])["approved_with_unresolved_material_facts"] == 1

    outside = _run(run_id="R2", board_version=None, approvals=_approvals("d", "r", "a"))
    assert _invariants([_board()], [outside])["approved_drafts_made_outside_the_bench"] == 1

    board = _board(reply_paragraphs=[{"confirmed_by": "u1", "confirmation_basis": "  "}])
    assert _invariants([board], [_run()])["confirmations_without_basis"] == 1

    issued = _run(issued_document_id="D9", approvals=_approvals("d", "r"))
    assert _invariants([_board()], [issued])["issued_without_final_approval"] == 1

    same_actor = _run(approvals=_approvals("d", "d", "a"))
    assert _invariants([_board()], [same_actor])["approval_chain_with_repeated_actor"] == 1


def test_runs_for_letters_not_on_the_bench_are_ignored() -> None:
    stray = _run(letter_id="other", board_version=None, approvals=_approvals("d", "r", "a"))
    assert _invariants([_board()], [stray])["approved_drafts_made_outside_the_bench"] == 0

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


def test_model_usage_is_aggregated_per_letter_with_latency_percentiles() -> None:
    steps = [
        {"letter_id": "L1", "usage": {"calls": 1, "prompt_tokens": 1000, "cached_tokens": 200, "completion_tokens": 100,
                                      "latency_ms": 800, "outcome": "ok", "model": "gpt-4o", "estimated_cost_usd": 0.004}},
        {"letter_id": "L1", "usage": {"calls": 1, "prompt_tokens": 500, "cached_tokens": 0, "completion_tokens": 50,
                                      "latency_ms": 1200, "outcome": "ok", "model": "gpt-4o", "estimated_cost_usd": 0.002}},
        {"letter_id": "L2", "usage": {"calls": 0, "latency_ms": 3, "outcome": "degraded", "error_type": "TimeoutError",
                                      "estimated_cost_usd": 0.0}},
    ]
    usage = report_module.build_report([_board()], [], steps)["model_usage"]
    assert usage["model_calls"] == 2 and usage["prompt_tokens"] == 1500 and usage["cached_tokens"] == 200
    assert usage["estimated_cost_usd"] == 0.006 and usage["median_estimated_cost_per_letter_usd"] == 0.003
    assert usage["latency_ms_p50"] in {800, 1200} and usage["latency_ms_p95"] == 1200
    assert usage["outcomes"] == {"ok": 2, "degraded": 1} and usage["error_types"] == {"TimeoutError": 1}


def test_the_run_pipelines_own_usage_counts_toward_the_letter() -> None:
    steps = [{"letter_id": "L1", "usage": {"calls": 1, "prompt_tokens": 100, "completion_tokens": 10,
                                           "latency_ms": 5, "outcome": "ok", "model": "gpt-4o",
                                           "estimated_cost_usd": 0.004}}]
    runs = [
        _run(model_usage={"calls": 0, "embedding_calls": 2, "failed_calls": 1, "retries": 3,
                          "error_types": ["RateLimitError"], "models": ["text-embedding-3-small", "gpt-4o-mini"],
                          "estimated_cost_usd": 0.002}),
        _run(run_id="R2", model_usage={"calls": 1, "prompt_tokens": 50, "estimated_cost_usd": None,
                                       "models": ["unpriced"]}),
    ]
    usage = report_module.build_report([_board()], runs, steps)["model_usage"]
    assert usage["pipeline_runs_with_usage"] == 2 and usage["pipeline_embedding_calls"] == 2
    assert usage["pipeline_model_calls"] == 1 and usage["pipeline_prompt_tokens"] == 50
    assert usage["failed_calls"] == 1 and usage["retries"] == 3
    assert usage["estimated_cost_usd"] == 0.006 and usage["median_estimated_cost_per_letter_usd"] == 0.006
    assert usage["records_without_price"] == 1  # an unknown price is reported, not counted as zero silently
    assert usage["error_types"] == {"RateLimitError": 1}
    assert usage["models"]["text-embedding-3-small"] == 1 and usage["models"]["gpt-4o"] == 1

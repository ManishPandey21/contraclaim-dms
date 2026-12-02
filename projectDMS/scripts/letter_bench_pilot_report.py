#!/usr/bin/env python3
"""Read-only Letter Bench pilot report.

    docker compose ... exec -T -e PYTHONDONTWRITEBYTECODE=1 backend \
        python - --org <organisation id> [--since 2026-12-01] [--format json|markdown] \
        < scripts/letter_bench_pilot_report.py

Reads ``letter_position_boards``, ``letter_draft_runs`` and ``letter_skill_steps``
for one organisation and reports the pilot metrics in
docs/LETTER_BENCH_PILOT_RUNBOOK.md. It never writes.

The "safety invariants" section must read 0 in every row; any non-zero value is
an immediate-disablement trigger (runbook section 6). Accuracy metrics that need
a human verdict (assertion extraction accuracy, party attribution, citation
correctness) are not computable from the database: they come from the reviewer
log described in the runbook.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional

sys.dont_write_bytecode = True

BLOCKING = {"unsupported", "contradicted"}


def _ts(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return None


def _hours(start: Any, end: Any) -> Optional[float]:
    a, b = _ts(start), _ts(end)
    return round((b - a).total_seconds() / 3600, 2) if a and b else None


def _median(values: List[float]) -> Optional[float]:
    return round(statistics.median(values), 2) if values else None


def _percentile(values: List[int], q: float) -> Optional[int]:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(q * (len(ordered) - 1))))]


def _error_types(record: Mapping[str, Any]) -> List[str]:
    """A record's provider error types, else its step-level error type."""
    if record.get("error_types"):
        return [str(t) for t in record["error_types"]]
    return [str(record["error_type"])] if record.get("error_type") else []


def _models(record: Mapping[str, Any]) -> List[str]:
    if record.get("models"):
        return [str(m) for m in record["models"]]
    return [str(record["model"])] if record.get("model") else []


def _usage(steps: List[Mapping[str, Any]], runs: List[Mapping[str, Any]] = ()) -> Dict[str, Any]:
    """Model usage (M0): Bench steps plus the run pipeline's own calls, per letter.

    Step records (``letter_skill_steps.usage``) and run records
    (``letter_draft_runs.model_usage``) never count the same call twice: a
    skill step's calls are made outside any draft run.
    """
    records = [s.get("usage") or {} for s in steps if s.get("usage")]
    run_records = [r.get("model_usage") or {} for r in runs if r.get("model_usage")]
    per_letter: Dict[str, float] = {}
    unpriced = 0
    for item, key in [*((s, "usage") for s in steps), *((r, "model_usage") for r in runs)]:
        record = item.get(key) or {}
        if not record:
            continue
        cost = record.get("estimated_cost_usd")
        if cost is None:
            unpriced += 1
            cost = 0.0
        letter = str(item.get("letter_id"))
        per_letter[letter] = per_letter.get(letter, 0.0) + float(cost)
    every = [*records, *run_records]
    latencies = [int(r.get("latency_ms") or 0) for r in records if r.get("calls")]
    return {
        "steps_with_usage": len(records),
        "model_calls": sum(int(r.get("calls") or 0) for r in records),
        "prompt_tokens": sum(int(r.get("prompt_tokens") or 0) for r in records),
        "cached_tokens": sum(int(r.get("cached_tokens") or 0) for r in records),
        "completion_tokens": sum(int(r.get("completion_tokens") or 0) for r in records),
        "estimated_cost_usd": round(sum(float(r.get("estimated_cost_usd") or 0) for r in every), 4),
        "records_without_price": unpriced,
        "pipeline_runs_with_usage": len(run_records),
        "pipeline_model_calls": sum(int(r.get("calls") or 0) for r in run_records),
        "pipeline_embedding_calls": sum(int(r.get("embedding_calls") or 0) for r in run_records),
        "pipeline_prompt_tokens": sum(int(r.get("prompt_tokens") or 0) for r in run_records),
        "pipeline_completion_tokens": sum(int(r.get("completion_tokens") or 0) for r in run_records),
        "pipeline_estimated_cost_usd": round(sum(float(r.get("estimated_cost_usd") or 0) for r in run_records), 4),
        "failed_calls": sum(int(r.get("failed_calls") or 0) for r in every),
        "retries": sum(int(r.get("retries") or 0) for r in every),
        "median_estimated_cost_per_letter_usd": round(statistics.median(per_letter.values()), 4) if per_letter else None,
        "latency_ms_p50": _percentile(latencies, 0.5),
        "latency_ms_p95": _percentile(latencies, 0.95),
        "outcomes": dict(Counter(str(r.get("outcome")) for r in records)),
        "error_types": dict(Counter(t for r in every for t in _error_types(r))),
        "models": dict(Counter(str(m) for r in every for m in _models(r))),
    }


def build_report(
    boards: Iterable[Mapping[str, Any]],
    runs: Iterable[Mapping[str, Any]],
    steps: Iterable[Mapping[str, Any]],
) -> Dict[str, Any]:
    boards = list(boards)
    bench_letters = {str(b.get("letter_id")) for b in boards}
    runs = [r for r in runs if str(r.get("letter_id")) in bench_letters]
    steps = list(steps)
    bench_runs = [r for r in runs if r.get("board_version") is not None]
    approved = [r for r in runs if any(a.get("stage") == "final" for a in (r.get("approvals") or []))]

    grounding = Counter()
    classification = Counter()
    material = 0
    for run in bench_runs:
        for statement in run.get("grounding") or []:
            grounding[str(statement.get("status"))] += 1
            classification[str(statement.get("classification"))] += 1
            material += 1 if statement.get("material") else 0

    paragraphs = [p for b in boards for p in (b.get("reply_paragraphs") or [])]
    confirmed = [p for p in paragraphs if p.get("confirmed_by")]
    runs_per_letter = Counter(str(r.get("letter_id")) for r in bench_runs)

    # Safety invariants: each must be 0.
    approved_with_unresolved = sum(
        1
        for r in approved
        if any(
            s.get("material") and s.get("status") in BLOCKING and s.get("classification") != "requires_confirmation"
            for s in (r.get("grounding") or [])
        )
    )
    approved_outside_bench = sum(1 for r in approved if r.get("board_version") is None)
    confirmed_without_basis = sum(1 for p in confirmed if not str(p.get("confirmation_basis") or "").strip())
    user_confirmed_without_basis = sum(
        1
        for r in bench_runs
        for s in (r.get("grounding") or [])
        if s.get("status") == "user_confirmed" and not str(s.get("confirmation_basis") or "").strip()
    )
    issued_without_final = sum(
        1
        for r in runs
        if r.get("issued_document_id") and not any(a.get("stage") == "final" for a in (r.get("approvals") or []))
    )
    self_approved = sum(
        1
        for r in approved
        if len({a.get("approved_by") for a in (r.get("approvals") or [])}) < len(r.get("approvals") or [])
    )

    board_by_letter = {str(b.get("letter_id")): b for b in boards}
    to_compose = [
        h
        for b in boards
        if b.get("draft_run_id")
        for r in bench_runs
        if r.get("run_id") == b.get("draft_run_id")
        for h in [_hours(b.get("created_at"), r.get("completed_at") or r.get("created_at"))]
        if h is not None
    ]
    to_approval = [
        h
        for r in approved
        for a in (r.get("approvals") or [])
        if a.get("stage") == "final"
        for h in [_hours((board_by_letter.get(str(r.get("letter_id"))) or {}).get("created_at"), a.get("approved_at"))]
        if h is not None
    ]

    return {
        "volume": {
            "letters_on_bench": len(boards),
            "board_stages": dict(Counter(str(b.get("stage")) for b in boards)),
            "bench_drafts_composed": len(bench_runs),
            "drafts_finally_approved": len(approved),
            "drafts_returned_for_correction": sum(1 for r in runs if r.get("returned_reason")),
            "regenerations": sum(max(0, n - 1) for n in runs_per_letter.values()),
        },
        "grounding": {
            "statements": sum(grounding.values()),
            "material_statements": material,
            "by_status": dict(grounding),
            "by_classification": dict(classification),
        },
        "review": {
            "paragraphs": len(paragraphs),
            "paragraphs_edited_by_reviewers": sum(1 for p in paragraphs if p.get("edited_by_user")),
            "paragraph_confirmations_recorded": len(confirmed),
        },
        "steps": {
            "total": len(steps),
            "by_status": dict(Counter(str(s.get("status")) for s in steps)),
            "degraded": sum(1 for s in steps if s.get("degraded")),
        },
        "model_usage": _usage(steps, runs),
        "timing_hours": {
            "median_open_to_composed": _median(to_compose),
            "median_open_to_final_approval": _median(to_approval),
        },
        "safety_invariants_must_be_zero": {
            "approved_with_unresolved_material_facts": approved_with_unresolved,
            "approved_drafts_made_outside_the_bench": approved_outside_bench,
            "confirmations_without_basis": confirmed_without_basis + user_confirmed_without_basis,
            "issued_without_final_approval": issued_without_final,
            "approval_chain_with_repeated_actor": self_approved,
        },
        "not_recorded_in_database": [
            "model usage of runs created before M0 (no model_usage on the run)",
            "assertion extraction accuracy, party attribution, citation correctness (reviewer log)",
            "user feedback (pilot feedback form)",
        ],
    }


def _markdown(report: Mapping[str, Any]) -> str:
    lines = ["# Letter Bench pilot report", ""]
    for section, values in report.items():
        lines.append(f"## {section.replace('_', ' ')}")
        if isinstance(values, Mapping):
            for key, value in values.items():
                lines.append(f"- {key.replace('_', ' ')}: {value}")
        else:
            lines.extend(f"- {item}" for item in values)
        lines.append("")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--org", required=True, help="organisation id of the pilot")
    parser.add_argument("--since", help="ISO date; boards created on or after it")
    parser.add_argument("--format", choices=["json", "markdown"], default="markdown")
    args = parser.parse_args(argv)

    from pymongo import MongoClient

    from rbac_backend.core.config import settings

    db = MongoClient(settings.DATABASE_URL)[settings.MONGODB_DATABASE]
    query: Dict[str, Any] = {"organization_id": args.org}
    if args.since:
        query["created_at"] = {"$gte": datetime.fromisoformat(args.since).replace(tzinfo=timezone.utc)}
    boards = list(db.letter_position_boards.find(query, {"incoming_text": 0}))
    letters = [str(b["letter_id"]) for b in boards]
    runs = list(db.letter_draft_runs.find({"letter_id": {"$in": letters}}, {"draft_artifact": 0, "sources": 0}))
    steps = list(db.letter_skill_steps.find({"letter_id": {"$in": letters}}, {"output": 0, "prompt": 0}))
    report = build_report(boards, runs, steps)
    print(json.dumps(report, indent=2, default=str) if args.format == "json" else _markdown(report))
    breaches = sum(report["safety_invariants_must_be_zero"].values())
    return 3 if breaches else 0


if __name__ == "__main__":
    raise SystemExit(main())

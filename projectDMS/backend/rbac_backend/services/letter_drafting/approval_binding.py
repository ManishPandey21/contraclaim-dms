"""Revision binding and separation of duties for the draft approval chain.

An approval step approves one revision of one run: the draft text, the plan,
the Bench board version and the grounding and sources it was checked against.
``revision_fingerprint`` names that revision. A step whose fingerprint no
longer matches the run approves nothing, so any material change after an
approval (an edit, a recompose, a grounding change) voids it.

Separation of duties has no exemption: the drafter, the reviewer and the final
approver of a revision are three different people. No permission, including
``drafting.admin`` or Super Admin, stands in for a missing independent actor.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any, Dict, List, Optional

from ...models.letter_drafting import ApprovalStage, ApprovalStep, DraftRun

#: The chain every approved draft must carry, in order.
APPROVAL_CHAIN: tuple[ApprovalStage, ...] = ("drafter", "reviewer", "final")


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def draft_hash(run: DraftRun) -> str:
    """SHA-256 of the draft text, the hash clients already exchange."""
    return _sha256((run.draft_artifact.draft_letter if run.draft_artifact else "") or "")


def revision_fingerprint(run: DraftRun) -> str:
    """Name the material content of a run, so an approval can be bound to it."""
    payload: Dict[str, Any] = {
        "run_id": run.run_id,
        "draft_hash": draft_hash(run),
        "plan_hash": _sha256(run.plan or ""),
        "board_version": run.board_version,
        "grounding": [statement.model_dump(mode="json") for statement in run.grounding or []],
        "sources": sorted(
            f"{source.source_id}|{source.document_id or ''}|{source.source_hash or ''}"
            for source in run.sources or []
        ),
        "incoming_document_id": (run.inputs or {}).get("incoming_document_id"),
    }
    return _sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str))


def bound_step(
    run: DraftRun,
    stage: ApprovalStage,
    actor: Optional[str],
    approved_at: datetime,
    comment: Optional[str],
) -> ApprovalStep:
    return ApprovalStep(
        stage=stage,
        approved_by=actor,
        approved_at=approved_at,
        comment=comment,
        run_id=run.run_id,
        board_version=run.board_version,
        draft_hash=draft_hash(run),
        revision_fingerprint=revision_fingerprint(run),
    )


def stale_approvals(run: DraftRun) -> List[str]:
    """Why the approvals already on ``run`` no longer approve its current revision."""
    current = revision_fingerprint(run)
    problems: List[str] = []
    for step in run.approvals or []:
        if not step.revision_fingerprint:
            problems.append(
                f"The {step.stage} approval was recorded before approvals were bound to a draft "
                "revision. Create a new revision and approve it."
            )
        elif step.run_id != run.run_id or step.revision_fingerprint != current:
            problems.append(
                f"The draft changed after the {step.stage} approval, so that approval no longer "
                "applies. Create a new revision and approve it."
            )
    return problems


def with_contributors(*people: Any) -> List[str]:
    """The distinct, non-empty ids among ``people`` (ids or lists of ids), in order."""
    flat = [p for item in people for p in (item if isinstance(item, (list, tuple, set)) else [item])]
    return list(dict.fromkeys(str(p) for p in flat if p))


def separation_problem(run: DraftRun, stage: ApprovalStage, actor: Optional[str]) -> Optional[str]:
    """Why ``actor`` may not give the ``stage`` approval of ``run``, if anything."""
    who = str(actor or "")
    if not who:
        return "The approver could not be identified"
    drafter = str(run.created_by or "")
    if stage == "drafter":
        if drafter and who != drafter:
            return "Drafter approval must come from the draft's creator"
        return None
    prior = {step.stage: str(step.approved_by or "") for step in run.approvals or []}
    excluded = {drafter, prior.get("drafter", "")}
    roles = "drafter"
    if stage == "final":
        excluded.add(prior.get("reviewer", ""))
        roles = "drafter or reviewer"
    if who in {value for value in excluded if value}:
        return f"{stage.capitalize()} approval must come from someone other than the {roles} of this draft"
    if who in set(run.contributors or []):
        return f"{stage.capitalize()} approval must come from someone who did not help write this draft"
    return None


def chain_problems(run: DraftRun) -> List[str]:
    """Why ``run`` is not a fully, independently approved revision.

    Checked again at export and issue: the chain must be complete, bound to the
    current revision, and given by three different people.
    """
    stages = [step.stage for step in run.approvals or []]
    if stages != list(APPROVAL_CHAIN):
        return ["The draft has not completed the drafter, reviewer and final approval chain."]
    problems = stale_approvals(run)
    actors = [str(step.approved_by or "") for step in run.approvals]
    if not all(actors) or len(set(actors)) != len(actors):
        problems.append("The approval chain was not given by three different people.")
    elif run.created_by and actors[0] != str(run.created_by):
        problems.append("The drafter approval did not come from the draft's creator.")
    elif run.created_by and str(run.created_by) in actors[1:]:
        problems.append("The draft's creator approved it as reviewer or final approver.")
    elif set(actors[1:]) & set(run.contributors or []):
        problems.append("Someone who helped write the draft approved it as reviewer or final approver.")
    return problems


__all__ = [
    "APPROVAL_CHAIN",
    "bound_step",
    "chain_problems",
    "draft_hash",
    "revision_fingerprint",
    "separation_problem",
    "stale_approvals",
    "with_contributors",
]

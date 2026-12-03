"""4B-41 (D-21, D-05, B1): evaluation runs are made on the server and approvals name them.
Real HTTP, real MongoDB replica set, real RBAC. The model is replaced by a scripted
executor; everything else is the production path.

The plan's proof:

- the run record carries the session user; a request cannot set ``recorded_by``,
  the threshold or any part of the run's identity (422), and nothing updates a run;
- the threshold is server configuration: configured at 0, a run still uses 0.85;
- approvals and publication name a run (``eval_run_id``); the evaluator cannot
  approve; a failing run cannot be approved; a run of another version, or one
  made before the golden set or the model changed, is refused as stale;
- the configured model budget stops a run before any call is made.

Opt-in: ``CLAIM_BENCH_MONGODB_URI`` (a disposable replica set); run in CI's
real-Mongo step.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from rbac_backend.migrations.v20261121_0001_reviewer_role_identities import upgrade as seed_identities
from rbac_backend.migrations.v20261121_0002_reviewer_role_assignment_indexes import upgrade as apply_indexes
from rbac_backend.migrations.v20261123_0001_skill_eval_runs_indexes import upgrade as apply_eval_run_indexes
from rbac_backend.models.skill import SkillApprovalRequest
from rbac_backend.services.skills.approvals import SkillApprovalService
from rbac_backend.services.skills.evaluation import SKILL_EVAL_RUNS, SkillEvalRunService
from rbac_backend.services.skills.executor import ExecutionResult
from rbac_backend.services.skills.system_skills import CLAIMS_SKILL_KEY
from rbac_backend.tests.integration.test_claim_routes_real_deps_mongo import _env
from rbac_backend.tests.integration.test_skill_publication_transactions_mongo import _draft
from rbac_backend.tests.integration.test_variation_relationships_cl2_mongo import ORG_A, ORG_B, PROJ_A1, PROJ_B1
from rbac_backend.tests.reviewer_assignment_helpers import hold_platform
from rbac_backend.tests.skill_eval_support import (
    ELEMENTS,
    admit_to_skill_registry,
    ready_matters,
    synthetic_matter,
    synthetic_suite,
    use_suite_store,
)
from rbac_backend.utils.rate_limiter import RateLimiter

pytestmark = pytest.mark.integration

VERSION = "5.1.0"
PATH = f"/api/skills/{CLAIMS_SKILL_KEY}/versions/{VERSION}"
EVALUATOR = "superadmin"  # holds drafting.skill.publish
LEGAL = "senior_legal_approver"
CONTRACT = "chief_contract_expert"


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _code(response: Any) -> str:
    detail = response.json().get("detail")
    return detail.get("code", "") if isinstance(detail, dict) else ""


def _scripted(outputs: Dict[str, Dict[str, Any]], calls: List[str]):
    """The model's answers, by matter title; records each call."""

    async def execute(self: Any, version: Any, role: str, prompt_key: str, payload: Dict[str, str]) -> ExecutionResult:
        calls.append(payload["title"])
        output = outputs.get(payload["title"]) or {
            **{name: {"state": "supported", "reason": "Shown by the records.", "source_ids": []} for name in ELEMENTS},
            "classification": "excusable",
            "clause_refs": ["2.1"],
            "residual_risks": [],
            "missing_information": [],
        }
        return ExecutionResult(output=output, degraded=False, error=None, model="scripted", compiled=None,  # type: ignore[arg-type]
                               prompt_version=3)

    return execute


async def _ready(env: Any, monkeypatch: Any, outputs: Dict[str, Dict[str, Any]] | None = None) -> List[str]:
    RateLimiter._shared_user_requests.clear()
    RateLimiter._shared_buckets.clear()
    # Super Admin passes the canary gate from outside any organisation; the reviewer is named in it.
    admit_to_skill_registry(monkeypatch, ORG_A, users=("user-project_user",))
    await seed_identities(env.db, False)
    await apply_indexes(env.db, False)
    calls: List[str] = []
    monkeypatch.setattr(SkillEvalRunService, "_default_execute", _scripted(outputs or {}, calls))
    use_suite_store(monkeypatch, CLAIMS_SKILL_KEY)
    await _draft(env.db, VERSION)
    return calls


def test_a_run_is_made_on_the_server_and_records_the_session_user(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            from rbac_backend.core.config import settings

            calls = await _ready(env, monkeypatch)
            # Nothing about the run can be supplied: not the evaluator, not the bar, not a score.
            for forged in ({"recorded_by": "someone-else"}, {"threshold": 0}, {"score": 1.0}, {"suite": "mine"}):
                refused = await env.call("POST", EVALUATOR, f"{PATH}/eval-runs", json=forged)
                assert refused.status_code == 422, (forged, refused.status_code, refused.text[:200])
            assert calls == [] and await env.db[SKILL_EVAL_RUNS].count_documents({}) == 0

            # Configured at 0, the threshold is still the floor.
            monkeypatch.setattr(settings, "SKILL_EVAL_MIN_THRESHOLD", 0.0)
            made = await env.call("POST", EVALUATOR, f"{PATH}/eval-runs", json={"note": "first run"})
            assert made.status_code == 201, made.text[:400]
            run = made.json()
            assert run["recorded_by"] == "user-superadmin"
            assert run["threshold"] == 0.85 and run["configuration"]["threshold"] == 0.85
            assert run["passed"] is True and run["case_count"] == 15 and calls == ["Late access to Site"] * 15
            assert run["suite_ready"] is True and run["suite_problems"] == []
            assert run["prompt_version"] == 3 and len(run["suite_hash"]) == 64
            assert run["cost"]["model_calls"] == 15

            stored = await env.db[SKILL_EVAL_RUNS].find_one({"_id": run["_id"]})
            assert stored["recorded_by"] == "user-superadmin" and stored["content_hash"] == run["content_hash"]

            # Runs are kept and listed; there is no way to change one.
            listed = await env.call("GET", EVALUATOR, f"{PATH}/eval-runs")
            assert listed.status_code == 200 and [item["_id"] for item in listed.json()] == [run["_id"]]
            for method in ("PUT", "PATCH", "DELETE"):
                attempt = await env.call(method, EVALUATOR, f"{PATH}/eval-runs", json={"recorded_by": "x"})
                assert attempt.status_code == 405, (method, attempt.status_code)
            assert (await env.db[SKILL_EVAL_RUNS].find_one({"_id": run["_id"]}))["recorded_by"] == "user-superadmin"

            # Someone without the publishing permission cannot run one.
            assert (await env.call("POST", "project_user", f"{PATH}/eval-runs", json={})).status_code == 403

    _run(scenario())


def test_hard_gates_fail_a_run_whatever_the_agreement(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            invented = {
                **{name: {"state": "supported", "reason": "Shown.", "source_ids": []} for name in ELEMENTS},
                "classification": "excusable",
                "clause_refs": ["8.4"],
                "residual_risks": ["Notice was due within 14 days; INR 4,50,000 is at risk."],
                "missing_information": [],
            }
            await _ready(env, monkeypatch, {"Late access to Site": invented})
            made = await env.call("POST", EVALUATOR, f"{PATH}/eval-runs", json={})
            assert made.status_code == 201, made.text[:300]
            run = made.json()
            assert run["passed"] is False and run["scores"]["element_agreement"] == 1.0
            failures = " | ".join(run["failures"])
            assert "figures: not in the matter: 14, 450000" in failures
            assert "clauses: cited but not in the matter: 8.4" in failures
            assert "notice: periods the contract does not state: 14" in failures
            # Full agreement does not make a failed run approvable.
            await hold_platform(env.db, SimpleNamespace(id="user-project_user", roles=[LEGAL]))
            refused = await env.call("POST", "project_user", f"{PATH}/approvals",
                                     json={"kind": "legal", "reviewer_role": LEGAL, "eval_run_id": run["_id"]})
            assert refused.status_code == 422, refused.text[:300]
            assert await env.db.skill_approvals.count_documents({}) == 0

    _run(scenario())


def test_approvals_and_publication_name_a_current_passing_run(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _ready(env, monkeypatch)
            run = (await env.call("POST", EVALUATOR, f"{PATH}/eval-runs", json={})).json()
            counsel = SimpleNamespace(id="user-project_user", roles=[LEGAL])
            expert = SimpleNamespace(id="contract-expert", roles=[CONTRACT])
            await hold_platform(env.db, counsel, expert)

            # A report cannot be typed in any more.
            typed = await env.call("POST", "project_user", f"{PATH}/approvals", json={
                "kind": "legal", "reviewer_role": LEGAL,
                "eval_report": {"suite": "s", "score": 1, "threshold": 0.85, "case_count": 1, "recorded_by": "x"},
            })
            assert typed.status_code == 422, typed.text[:200]

            approved = await env.call("POST", "project_user", f"{PATH}/approvals",
                                      json={"kind": "legal", "reviewer_role": LEGAL, "eval_run_id": run["_id"]})
            assert approved.status_code == 201, approved.text[:300]
            body = approved.json()
            assert body["eval_run_id"] == run["_id"] and body["eval_recorded_by"] == "user-superadmin"
            assert run["_id"] in body["eval_suite"]

            # The evaluator cannot also approve.
            evaluator = SimpleNamespace(id="user-superadmin", roles=[CONTRACT])
            await hold_platform(env.db, evaluator)
            record = await _version(env)
            from fastapi import HTTPException

            service = SkillEvalRunService(env.db)
            _found, report = await service.report_for(record, run["_id"])
            with pytest.raises(HTTPException) as own:
                await SkillApprovalService(env.db).record(
                    record, SkillApprovalRequest(kind="technical", reviewer_role=CONTRACT, eval_run_id=run["_id"]),
                    evaluator, report, eval_run_id=run["_id"],
                )
            assert own.value.status_code == 409

            # With both reviews on this run, the publisher publishes by naming it.
            await SkillApprovalService(env.db).record(
                record, SkillApprovalRequest(kind="technical", reviewer_role=CONTRACT, eval_run_id=run["_id"]),
                expert, report, eval_run_id=run["_id"],
            )
            # The evaluator cannot publish; a second platform administrator can.
            own_publish = await env.call("POST", EVALUATOR, f"{PATH}/publish", json={"eval_run_id": run["_id"]})
            assert own_publish.status_code == 409, own_publish.text[:300]
            admin = await env.db.users.find_one({"_id": "user-superadmin"})
            await env.db.users.insert_one(
                {**admin, "_id": "user-second_admin", "email": "second_admin@example.com", "username": "second_admin"}
            )
            published = await env.call("POST", "second_admin", f"{PATH}/publish", json={"eval_run_id": run["_id"]})
            assert published.status_code == 200, published.text[:300]
            assert published.json()["eval_run_id"] == run["_id"]

    _run(scenario())


async def _version(env: Any):
    from rbac_backend.services.skills.registry import SkillRegistry

    return await SkillRegistry(env.db).get_version(CLAIMS_SKILL_KEY, VERSION)


def test_a_stale_failing_or_foreign_run_is_refused(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            failing = {
                **{name: {"state": "missing", "reason": "Not shown.", "source_ids": []} for name in ELEMENTS},
                "classification": "undetermined", "clause_refs": [], "residual_risks": [], "missing_information": [],
            }
            await _ready(env, monkeypatch, {"Late access to Site": failing})
            counsel = SimpleNamespace(id="user-project_user", roles=[LEGAL])
            await hold_platform(env.db, counsel)
            failed = (await env.call("POST", EVALUATOR, f"{PATH}/eval-runs", json={})).json()
            assert failed["passed"] is False
            refused = await env.call("POST", "project_user", f"{PATH}/approvals",
                                     json={"kind": "legal", "reviewer_role": LEGAL, "eval_run_id": failed["_id"]})
            assert refused.status_code == 422, refused.text[:300]

            # A run of another version does not count for this one.
            await _draft(env.db, "5.1.1")
            other = f"/api/skills/{CLAIMS_SKILL_KEY}/versions/5.1.1/approvals"
            foreign = await env.call("POST", "project_user", other,
                                     json={"kind": "legal", "reviewer_role": LEGAL, "eval_run_id": failed["_id"]})
            assert foreign.status_code == 404 and _code(foreign) == "eval_run_not_found", foreign.text[:300]

            # The golden set changes: every earlier run is stale.
            monkeypatch.setattr(SkillEvalRunService, "_default_execute", _scripted({}, []))
            passing = (await env.call("POST", EVALUATOR, f"{PATH}/eval-runs", json={})).json()
            assert passing["passed"] is True
            use_suite_store(monkeypatch, CLAIMS_SKILL_KEY, synthetic_suite(
                CLAIMS_SKILL_KEY, [*ready_matters(), synthetic_matter("S16")]))
            stale = await env.call("POST", "project_user", f"{PATH}/approvals",
                                   json={"kind": "legal", "reviewer_role": LEGAL, "eval_run_id": passing["_id"]})
            assert stale.status_code == 409 and _code(stale) == "eval_run_stale", stale.text[:300]
            assert "the golden set" in json.dumps(stale.json())

            # So does a change to the pack's text or its policy (a re-import over the draft).
            fresh = (await env.call("POST", EVALUATOR, f"{PATH}/eval-runs", json={})).json()
            for change, words in (
                ({"content_hash": "f" * 64}, "the pack's text"),
                ({"manifest.use_when": "Changed after the run."}, "its policy"),
            ):
                original = await env.db.skill_versions.find_one({"skill_key": CLAIMS_SKILL_KEY, "version": VERSION})
                await env.db.skill_versions.update_one({"_id": original["_id"]}, {"$set": change})
                changed = await env.call("POST", "project_user", f"{PATH}/approvals",
                                         json={"kind": "legal", "reviewer_role": LEGAL, "eval_run_id": fresh["_id"]})
                assert changed.status_code == 409 and _code(changed) == "eval_run_stale", changed.text[:300]
                assert words in json.dumps(changed.json())
                await env.db.skill_versions.replace_one({"_id": original["_id"]}, original)

            # So does a change of model.
            from rbac_backend.core.config import settings

            again = (await env.call("POST", EVALUATOR, f"{PATH}/eval-runs", json={})).json()
            monkeypatch.setattr(settings, "SKILL_MODEL", "another-model")
            moved = await env.call("POST", "project_user", f"{PATH}/approvals",
                                   json={"kind": "legal", "reviewer_role": LEGAL, "eval_run_id": again["_id"]})
            assert moved.status_code == 409 and "the model" in json.dumps(moved.json()), moved.text[:300]
            assert await env.db.skill_approvals.count_documents({}) == 0

    _run(scenario())


def test_the_model_budget_stops_a_run_before_any_call(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            from rbac_backend.core.config import settings

            calls = await _ready(env, monkeypatch)
            monkeypatch.setattr(settings, "SKILL_EVAL_MAX_MODEL_CALLS", 1)
            refused = await env.call("POST", EVALUATOR, f"{PATH}/eval-runs", json={})
            assert refused.status_code == 409 and _code(refused) == "eval_budget_exceeded", refused.text[:300]
            assert calls == [] and await env.db[SKILL_EVAL_RUNS].count_documents({}) == 0
            monkeypatch.setattr(settings, "SKILL_EVAL_SUITE_DIR", "")
            unset = await env.call("POST", EVALUATOR, f"{PATH}/eval-runs", json={})
            assert unset.status_code == 409 and _code(unset) == "eval_suite_store_not_configured"

    _run(scenario())


def test_a_run_on_the_synthetic_golden_set_runs_and_supports_no_approval(monkeypatch) -> None:
    """4B-42: the committed synthetic set loads, hashes and runs on the server; it is marked
    synthetic, so the run records why it cannot support an approval and approval is refused."""

    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            from pathlib import Path

            from rbac_backend.core.config import settings

            calls = await _ready(env, monkeypatch)
            store = Path(__file__).resolve().parents[2] / "skill_eval" / "synthetic"
            monkeypatch.setattr(settings, "SKILL_EVAL_SUITE_DIR", str(store))
            made = await env.call("POST", EVALUATOR, f"{PATH}/eval-runs", json={})
            assert made.status_code == 201, made.text[:300]
            run = made.json()
            assert run["case_count"] == 15 and len(calls) == 15
            assert run["suite_key"] == f"{CLAIMS_SKILL_KEY}-synthetic"
            assert run["suite_ready"] is False
            assert run["suite_problems"] == ["15 matter(s) are synthetic: a synthetic golden set supports no approval"]

            await hold_platform(env.db, SimpleNamespace(id="user-project_user", roles=[LEGAL]))
            refused = await env.call("POST", "project_user", f"{PATH}/approvals",
                                     json={"kind": "legal", "reviewer_role": LEGAL, "eval_run_id": run["_id"]})
            assert refused.status_code == 409 and _code(refused) == "eval_suite_not_ready", refused.text[:300]
            published = await env.call("POST", EVALUATOR, f"{PATH}/publish", json={"eval_run_id": run["_id"]})
            assert published.status_code == 409 and _code(published) == "eval_suite_not_ready", published.text[:300]
            assert await env.db.skill_approvals.count_documents({}) == 0

    _run(scenario())


def test_the_index_migration_changes_no_run_or_approval_and_serves_the_listing(monkeypatch) -> None:
    """M-01 part (20261123_0001): index only, repeatable, and the listing reads through it."""

    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _ready(env, monkeypatch)
            made = await env.call("POST", EVALUATOR, f"{PATH}/eval-runs", json={"note": "before the index"})
            assert made.status_code == 201, made.text[:400]
            await env.db.skill_approvals.insert_one({"_id": "gate-approval", "skill_key": CLAIMS_SKILL_KEY, "version": VERSION})
            runs_before = await env.db[SKILL_EVAL_RUNS].find({}).to_list(length=None)
            approvals_before = await env.db.skill_approvals.find({}).to_list(length=None)

            dry = await apply_eval_run_indexes(env.db, True)
            assert [op["name"] for op in dry.operations] == ["skill_eval_run_version_time", "skill_approval_eval_run"]
            assert "skill_eval_run_version_time" not in await env.db[SKILL_EVAL_RUNS].index_information()

            applied = await apply_eval_run_indexes(env.db, False)
            assert not applied.warnings and applied.notices
            runs_index = (await env.db[SKILL_EVAL_RUNS].index_information())["skill_eval_run_version_time"]
            assert runs_index["key"] == [("skill_key", 1), ("version", 1), ("started_at", -1)]
            approval_index = (await env.db.skill_approvals.index_information())["skill_approval_eval_run"]
            assert approval_index["key"] == [("eval_run_id", 1)]
            assert approval_index["partialFilterExpression"] == {"eval_run_id": {"$type": "string"}}
            assert not approval_index.get("unique"), "several approvals may name the same run"
            await apply_eval_run_indexes(env.db, False)  # repeatable

            assert await env.db[SKILL_EVAL_RUNS].find({}).to_list(length=None) == runs_before
            assert await env.db.skill_approvals.find({}).to_list(length=None) == approvals_before

            plan = await env.db[SKILL_EVAL_RUNS].find({"skill_key": CLAIMS_SKILL_KEY, "version": VERSION}).explain()
            assert "skill_eval_run_version_time" in json.dumps(plan["queryPlanner"]["winningPlan"], default=str)
            listed = await env.call("GET", EVALUATOR, f"{PATH}/eval-runs")
            assert [item["_id"] for item in listed.json()] == [made.json()["_id"]]

    _run(scenario())


# ------------------------- the rollout gate in front of skill administration

NOT_ENABLED = "The Letter Bench is not enabled"
SKILL_ADMIN = ["drafting.skill.read", "drafting.skill.publish", "drafting.skill.bind"]


async def _actor(env: Any, name: str, permissions: List[str], org: str = ORG_A, project: str = PROJ_A1) -> None:
    await env.db.roles.insert_one(
        {"_id": f"role-{name}", "name": f"role-{name}", "permissions": permissions, "scope": "organization",
         "organization_id": org, "is_active": True, "is_system": False}
    )
    await env.db.users.insert_one(
        {"_id": f"user-{name}", "email": f"{name}@example.com", "username": name, "disabled": False,
         "account_type": "client_user", "organizations": [], "roles": [f"role-{name}"],
         "organization_id": org, "projects": [project]}
    )


async def _administer(env: Any, persona: str) -> Dict[str, Any]:
    """Every way of administering a system skill, as ``persona``."""
    binding = {"organization_id": ORG_A, "skill_key": CLAIMS_SKILL_KEY, "enabled": False}
    return {
        "admin list": await env.call("GET", persona, "/api/skills/admin"),
        "evaluate": await env.call("POST", persona, f"{PATH}/eval-runs", json={}),
        "publish": await env.call("POST", persona, f"{PATH}/publish", json={"eval_run_id": "any-run"}),
        "deprecate": await env.call("POST", persona, f"{PATH}/deprecate"),
        "bind": await env.call("PUT", persona, "/api/skills/bindings", json=binding),
    }


async def _nothing_changed(env: Any, calls: List[str]) -> None:
    assert calls == [] and await env.db[SKILL_EVAL_RUNS].count_documents({}) == 0
    assert await env.db.skill_bindings.count_documents({}) == 0
    assert (await env.db.skill_versions.find_one({"skill_key": CLAIMS_SKILL_KEY, "version": VERSION}))["status"] == "draft"


def test_with_the_rollout_off_nobody_administers_skills_whatever_they_hold(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            from rbac_backend.core.config import settings

            calls = await _ready(env, monkeypatch)
            await _actor(env, "skill_admin", [*SKILL_ADMIN, "drafting.admin"])
            await _actor(env, "wildcard", ["*"])
            await _actor(env, "drafting_admin", ["drafting.admin"])
            monkeypatch.setattr(settings, "LETTER_BENCH_ROLLOUT_MODE", "off")
            for persona in ("skill_admin", "wildcard", "drafting_admin", "superadmin"):
                for action, response in (await _administer(env, persona)).items():
                    assert response.status_code == 404 and NOT_ENABLED in response.text, (persona, action, response.text[:200])
            # A reviewer named for the pack is refused too.
            await hold_platform(env.db, SimpleNamespace(id="user-project_user", roles=[LEGAL]))
            queue = await env.call("GET", "project_user", "/api/skills/review-queue")
            assert queue.status_code == 404 and NOT_ENABLED in queue.text
            await _nothing_changed(env, calls)

    _run(scenario())


def test_in_a_pilot_outsiders_are_refused_and_drafting_admin_is_not_skill_admin(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            calls = await _ready(env, monkeypatch)
            # Same organisation, same permissions: only being named in the pilot differs.
            await _actor(env, "outsider", [*SKILL_ADMIN, "drafting.admin"])
            await _actor(env, "wildcard_outsider", ["*"])
            await _actor(env, "drafting_admin", ["drafting.admin"])
            admit_to_skill_registry(monkeypatch, ORG_A, users=("user-drafting_admin",))
            for persona in ("outsider", "wildcard_outsider"):
                for action, response in (await _administer(env, persona)).items():
                    assert response.status_code == 404 and NOT_ENABLED in response.text, (persona, action, response.text[:200])
            # Admitted by the rollout, refused by the explicit skill-administration permission.
            for action, response in (await _administer(env, "drafting_admin")).items():
                assert response.status_code == 403 and "Administering skills requires" in response.text, (
                    action, response.status_code, response.text[:200])
            await _nothing_changed(env, calls)
            # Control: the same outsider, once named, administers skills through the explicit permission.
            admit_to_skill_registry(monkeypatch, ORG_A, users=("user-outsider",))
            listed = await env.call("GET", "outsider", "/api/skills/admin", params={"organization_id": ORG_A})
            made = await env.call("POST", "outsider", f"{PATH}/eval-runs", json={})
            assert (listed.status_code, made.status_code) == (200, 201), (listed.text[:200], made.text[:200])

    _run(scenario())


def test_another_tenants_skill_administrator_is_refused_here(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            calls = await _ready(env, monkeypatch)
            await _actor(env, "foreign", [*SKILL_ADMIN, "drafting.admin"], org=ORG_B, project=PROJ_B1)
            binding = {"organization_id": ORG_A, "skill_key": CLAIMS_SKILL_KEY, "enabled": False}
            # Outside the pilot, naming the pilot organisation in a header admits nobody.
            admit_to_skill_registry(monkeypatch, ORG_A)
            headers = {**env.headers("foreign", PROJ_B1), "X-Org-Id": ORG_A}
            claimed = await env.client.put("/api/skills/bindings", headers=headers, json=binding)
            assert claimed.status_code in (403, 404), claimed.text[:200]
            plain = await env.call("PUT", "foreign", "/api/skills/bindings", project=PROJ_B1, json=binding)
            assert plain.status_code == 404 and NOT_ENABLED in plain.text, plain.text[:200]
            # With both organisations in the pilot the tenant boundary itself refuses.
            admit_to_skill_registry(monkeypatch, ORG_A, ORG_B)
            own = await env.call("GET", "foreign", "/api/skills", project=PROJ_B1, params={"organization_id": ORG_B})
            assert own.status_code == 200, own.text[:200]
            read = await env.call("GET", "foreign", "/api/skills", project=PROJ_B1, params={"organization_id": ORG_A})
            bind = await env.call("PUT", "foreign", "/api/skills/bindings", project=PROJ_B1, json=binding)
            assert (read.status_code, bind.status_code) == (403, 403), (read.text[:200], bind.text[:200])
            await _nothing_changed(env, calls)

    _run(scenario())

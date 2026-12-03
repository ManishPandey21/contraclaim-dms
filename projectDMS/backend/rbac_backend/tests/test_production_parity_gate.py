"""Production parity gate v2: adversarial cases from the PR #132 review (PG-01..PG-10).

Each test builds a throwaway git repository: a release branch with a security
control, an annotated production tag, a protected ``main`` (the trusted
baseline) that carries the registry and the production pointer, and a candidate
branch that tries to lose or weaken something. The same scenarios were run
against the advisory v1 gate in the PR evidence to show it passed them.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional

import pytest
import yaml

GATE_PATH = Path(__file__).resolve().parents[3] / "scripts" / "production_parity_gate.py"
_spec = importlib.util.spec_from_file_location("production_parity_gate", GATE_PATH)
assert _spec is not None and _spec.loader is not None
gate = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = gate  # dataclasses look the module up by name
_spec.loader.exec_module(gate)

CONTROL_FILE = "projectDMS/security.py"
TEST_PATH = "backend/rbac_backend/tests/test_pilot.py"
TEST_NODE = f"{TEST_PATH}::test_outsider_is_refused"
SUITE = "backend/rbac_backend/tests/integration/test_pilot_mongo.py"
SUITE_NODE = f"{SUITE}::test_pilot_isolation"
WORKFLOW = ".github/workflows/ci.yml"
MANIFEST = "a" * 64
TODAY = dt.date(2026, 12, 2)

STRONG_TEST = (
    "from security import ALLOW_LIST\n\n"
    "def test_outsider_is_refused():\n"
    "    assert ALLOW_LIST is True\n"
    "    assert 'outsider' not in ['insider']\n"
)
SUITE_TEST = "def test_pilot_isolation():\n    assert True\n"
WORKFLOW_OK = f"jobs:\n  backend:\n    steps:\n      - run: |\n          pytest {SUITE}\n"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _write(repo: Path, path: str, text: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _tag(repo: Path, name: str, sha: str, manifest: str = MANIFEST, annotated: bool = True) -> None:
    if annotated:
        _git(repo, "tag", "-a", name, sha, "-m", f"Release SHA: {sha}\nrelease manifest  {manifest}\n")
    else:
        _git(repo, "tag", name, sha)


def _registry(**overrides) -> Dict:
    data = {
        "production_tag_pattern": "prod-*",
        "required_tests": [{
            "id": "pilot",
            "protected_paths": [CONTROL_FILE],
            "tests": [TEST_NODE, SUITE_NODE],
            "ci_must_run": [SUITE],
        }],
        "governance": {"approvers": ["owner"]},
        "approvals": [],
        "backport_ledger": [],
    }
    data.update(overrides)
    return data


def _pointer(tag: str, sha: str, manifest: str = MANIFEST) -> Dict:
    return {"current": {"release_tag": tag, "release_sha": sha, "manifest_sha256": manifest}}


class Repo:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.prod = ""

    def baseline(self, registry: Optional[Dict] = None, pointer: Optional[Dict] = None) -> str:
        """Commit the trusted records on main; leave a candidate branch checked out."""
        _git(self.path, "checkout", "-q", "main")
        reg = registry if registry is not None else _registry()
        if not reg.get("backport_ledger"):
            reg["backport_ledger"] = [{"release_tag": "prod-1", "production_sha": self.prod, "owner": "owner",
                                       "status": "proposed", "backport_pr": "#1"}]
        _write(self.path, "projectDMS/release/production_parity.yml", yaml.safe_dump(reg))
        _write(self.path, "projectDMS/release/production_pointer.yml",
               yaml.safe_dump(pointer if pointer is not None else _pointer("prod-1", self.prod)))
        sha = _commit(self.path, "trusted records")
        _git(self.path, "checkout", "-q", "-B", "candidate", "main")
        return sha


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    work = tmp_path / "repo"
    work.mkdir()
    r = Repo(work)
    _git(work, "init", "-q", "-b", "main")
    _git(work, "config", "user.email", "t@example.test")
    _git(work, "config", "user.name", "t")
    _write(work, "projectDMS/app.py", "VALUE = 1\n")
    _write(work, f"projectDMS/{SUITE}", SUITE_TEST)
    _write(work, WORKFLOW, WORKFLOW_OK)
    _commit(work, "base")
    _git(work, "checkout", "-q", "-b", "release")
    _write(work, CONTROL_FILE, "ALLOW_LIST = True\n")
    _write(work, f"projectDMS/{TEST_PATH}", STRONG_TEST)
    r.prod = _commit(work, "security control shipped from the release branch")
    _tag(work, "prod-1", r.prod)
    _git(work, "checkout", "-q", "main")
    _git(work, "merge", "-q", "--no-ff", "-m", "backport production", "prod-1")
    return r


def _junit(tmp: Path, outcomes: Dict[str, str]) -> str:
    """outcomes: node -> passed | failed | skipped | xfail."""
    cases = []
    for node, outcome in outcomes.items():
        path, _, name = node.partition("::")
        classname = ".".join(Path(path).with_suffix("").parts)
        inner = {"passed": "", "failed": "<failure message='x'/>", "skipped": "<skipped message='x'/>",
                 "xfail": "<skipped type='pytest.xfail' message='xfail'/>"}[outcome]
        cases.append(f'<testcase classname="{classname}" name="{name}">{inner}</testcase>')
    out = tmp / f"junit-{len(list(tmp.glob('junit-*.xml')))}.xml"
    out.write_text(f"<testsuites><testsuite>{''.join(cases)}</testsuite></testsuites>", encoding="utf-8")
    return str(out)


def _run(r: Repo, *, mode: str = "main", junit: Optional[List[str]] = None, evidence: str = "HEAD",
         production: Optional[str] = None):
    ev = _git(r.path, "rev-parse", evidence) if junit else None
    return gate.evaluate(r.path, candidate="HEAD", baseline="main", mode=mode, junit=junit or [],
                         evidence_sha=ev, production=production, today=TODAY)


def _green(tmp: Path) -> List[str]:
    return [_junit(tmp, {TEST_NODE: "passed", SUITE_NODE: "passed"})]


# --------------------------------------------------------------------------- #
# Baseline behaviour
# --------------------------------------------------------------------------- #
def test_an_unchanged_candidate_passes_in_release_mode_with_evidence(repo: Repo, tmp_path: Path) -> None:
    repo.baseline()
    report = _run(repo, mode="release", junit=_green(tmp_path))
    assert report.status == "pass", report.blockers


# --------------------------------------------------------------------------- #
# PG-01 / H1: ancestry is not a shortcut
# --------------------------------------------------------------------------- #
def test_a_descendant_that_deletes_the_control_is_blocked(repo: Repo, tmp_path: Path) -> None:
    repo.baseline()
    (repo.path / CONTROL_FILE).unlink()
    _commit(repo.path, "delete the control")
    report = _run(repo, junit=_green(tmp_path))
    assert report.production_is_ancestor and report.status == "blocked"
    assert any("deleted without an approved replacement" in b for b in report.blockers)


def test_a_descendant_that_reverts_the_fix_is_blocked_by_its_failing_tests(repo: Repo, tmp_path: Path) -> None:
    repo.baseline()
    _write(repo.path, CONTROL_FILE, "ALLOW_LIST = False\n")
    _commit(repo.path, "revert the fix, keep the test")
    report = _run(repo, junit=[_junit(tmp_path, {TEST_NODE: "failed", SUITE_NODE: "passed"})])
    assert report.production_is_ancestor and report.status == "blocked"
    assert any("did not pass" in b for b in report.blockers)


def test_a_changed_control_without_execution_evidence_is_blocked(repo: Repo) -> None:
    repo.baseline()
    _write(repo.path, CONTROL_FILE, "ALLOW_LIST = True  # refactored\n")
    _commit(repo.path, "refactor")
    assert any("no execution evidence" in b for b in _run(repo).blockers)


def test_an_equivalent_replacement_proven_by_its_tests_passes(repo: Repo, tmp_path: Path) -> None:
    repo.baseline()
    _write(repo.path, CONTROL_FILE, "def _allow():\n    return True\n\nALLOW_LIST = _allow()\n")
    _commit(repo.path, "equivalent implementation")
    report = _run(repo, junit=_green(tmp_path))
    assert report.status == "pass", report.blockers
    assert any("all 2 control tests passed" in w for w in report.warnings)


# --------------------------------------------------------------------------- #
# PG-03 / H3: weakened tests
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("body", [
    "def test_outsider_is_refused():\n    assert True\n",
    "def test_outsider_is_refused():\n    pass\n",
    "import pytest\n\n@pytest.mark.skip(reason='later')\ndef test_outsider_is_refused():\n    assert 1\n    assert 2\n",
    "import pytest\n\n@pytest.mark.xfail\ndef test_outsider_is_refused():\n    assert 1\n    assert 2\n",
    "import pytest\n\ndef test_outsider_is_refused():\n    pytest.skip('later')\n    assert 1\n    assert 2\n",
], ids=["fewer-asserts", "empty", "skip-marker", "xfail-marker", "skip-call"])
def test_a_weakened_test_with_the_same_name_is_blocked(repo: Repo, tmp_path: Path, body: str) -> None:
    repo.baseline()
    _write(repo.path, f"projectDMS/{TEST_PATH}", body)
    _commit(repo.path, "weaken the test")
    report = _run(repo, junit=_green(tmp_path))
    assert report.status == "blocked" and any(TEST_NODE in b for b in report.blockers)


# --------------------------------------------------------------------------- #
# PG-02 / H2: the registry comes from the trusted baseline
# --------------------------------------------------------------------------- #
def test_removing_required_tests_from_the_candidate_registry_cannot_pass(repo: Repo, tmp_path: Path) -> None:
    repo.baseline()
    _write(repo.path, "projectDMS/release/production_parity.yml", yaml.safe_dump(_registry(required_tests=[])))
    (repo.path / f"projectDMS/{TEST_PATH}").unlink()
    _commit(repo.path, "drop the requirement and the test")
    report = _run(repo, junit=[_junit(tmp_path, {SUITE_NODE: "passed"})])
    assert report.status == "blocked"
    assert any("control pilot removed from the registry" in b for b in report.blockers)
    assert any(f"{TEST_NODE} missing" in b for b in report.blockers)


def test_adding_requirements_in_the_candidate_is_allowed(repo: Repo, tmp_path: Path) -> None:
    repo.baseline()
    reg = _registry()
    reg["required_tests"][0]["tests"].append(f"{TEST_PATH}::test_new")
    _write(repo.path, "projectDMS/release/production_parity.yml", yaml.safe_dump(reg))
    _commit(repo.path, "stricter registry")
    report = _run(repo, junit=_green(tmp_path))
    assert report.status == "pass", report.blockers


# --------------------------------------------------------------------------- #
# PG-04 / H4, H5, H10: execution evidence and CI wiring
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("outcome", ["skipped", "xfail", "failed"])
def test_a_required_test_that_did_not_pass_is_blocked(repo: Repo, tmp_path: Path, outcome: str) -> None:
    repo.baseline()
    report = _run(repo, junit=[_junit(tmp_path, {TEST_NODE: outcome, SUITE_NODE: "passed"})])
    assert report.status == "blocked" and any(TEST_NODE in b for b in report.blockers)


def test_a_required_test_missing_from_the_evidence_is_blocked(repo: Repo, tmp_path: Path) -> None:
    repo.baseline()
    report = _run(repo, junit=[_junit(tmp_path, {SUITE_NODE: "passed"})])
    assert any("not run" in b for b in report.blockers)


def test_a_skip_in_one_report_and_a_pass_in_another_counts_as_executed(repo: Repo, tmp_path: Path) -> None:
    repo.baseline()
    main_run = _junit(tmp_path, {TEST_NODE: "passed", SUITE_NODE: "skipped"})
    mongo_run = _junit(tmp_path, {SUITE_NODE: "passed"})
    report = _run(repo, junit=[main_run, mongo_run])
    assert report.status == "pass", report.blockers


def test_evidence_from_another_commit_is_not_accepted(repo: Repo, tmp_path: Path) -> None:
    repo.baseline()
    report = _run(repo, junit=_green(tmp_path), evidence="main~1")
    assert any("not for this candidate SHA" in b for b in report.blockers)


def test_release_mode_without_evidence_is_blocked(repo: Repo) -> None:
    repo.baseline()
    assert any("no execution evidence" in b for b in _run(repo, mode="release").blockers)


@pytest.mark.parametrize("workflow", [
    f"jobs:\n  backend:\n    steps:\n      - run: |\n          # pytest {SUITE}\n          echo hi\n",
    f"jobs:\n  backend:\n    steps:\n      - if: false\n        run: pytest {SUITE}\n",
    f"jobs:\n  backend:\n    steps:\n      - continue-on-error: true\n        run: pytest {SUITE}\n",
    f"jobs:\n  backend:\n    if: false\n    steps:\n      - run: pytest {SUITE}\n",
], ids=["comment-only", "step-if-false", "step-continue-on-error", "job-if-false"])
def test_a_suite_named_only_in_a_comment_or_a_disabled_step_is_blocked(repo: Repo, tmp_path: Path, workflow: str) -> None:
    repo.baseline()
    _write(repo.path, WORKFLOW, workflow)
    _commit(repo.path, "unwire the suite")
    report = _run(repo, junit=_green(tmp_path))
    assert any("not in an active, blocking workflow step" in b for b in report.blockers)


# --------------------------------------------------------------------------- #
# PG-05 / H6: approvals
# --------------------------------------------------------------------------- #
def _approval(prod: str, **overrides) -> Dict:
    item = {"id": "A1", "kind": "replacement", "scope": {"paths": [CONTROL_FILE]}, "reason": "moved to policy engine",
            "baseline_sha": prod, "reviewed_change": "#9", "approved_by": "owner", "approved_on": "2026-12-01",
            "expires_on": "2027-03-01", "evidence": ["ci run 1"]}
    item.update(overrides)
    return item


def _delete_control(repo: Repo, approval: Optional[Dict], tmp_path: Path):
    repo.baseline(registry=_registry(approvals=[approval] if approval else []))
    (repo.path / CONTROL_FILE).unlink()
    _commit(repo.path, "replace the control")
    return _run(repo, junit=_green(tmp_path))


def test_a_valid_baseline_approval_permits_an_approved_replacement(repo: Repo, tmp_path: Path) -> None:
    report = _delete_control(repo, _approval(repo.prod), tmp_path)
    assert report.status == "pass", report.blockers
    assert report.approvals_used == [f"replacement of {CONTROL_FILE}"]


@pytest.mark.parametrize("change,finding", [
    ({"approved_by": ""}, "missing approved_by"),
    ({"approved_by": "someone-else"}, "not a governance approver"),
    ({"expires_on": "2026-12-01", "approved_on": "2026-11-01"}, "expired"),
    ({"expires_on": "2027-12-01"}, "exceeds"),
    ({"baseline_sha": "0" * 40}, "different production release"),
    ({"kind": "anything"}, "unknown kind"),
], ids=["missing-field", "foreign-approver", "expired", "too-long", "other-release", "bad-kind"])
def test_an_invalid_approval_counts_as_none(repo: Repo, tmp_path: Path, change: Dict, finding: str) -> None:
    report = _delete_control(repo, _approval(repo.prod, **change), tmp_path)
    assert report.status == "blocked" and any(finding in w for w in report.warnings)


def test_an_approval_for_another_path_does_not_cover_this_one(repo: Repo, tmp_path: Path) -> None:
    report = _delete_control(repo, _approval(repo.prod, scope={"paths": ["projectDMS/other.py"]}), tmp_path)
    assert report.status == "blocked"


def test_an_approval_added_by_the_candidate_itself_is_not_honoured(repo: Repo, tmp_path: Path) -> None:
    repo.baseline()
    _write(repo.path, "projectDMS/release/production_parity.yml",
           yaml.safe_dump(_registry(approvals=[_approval(repo.prod)])))
    (repo.path / CONTROL_FILE).unlink()
    _commit(repo.path, "self-approve and delete")
    assert _run(repo, junit=_green(tmp_path)).status == "blocked"


# --------------------------------------------------------------------------- #
# PG-06 / H8: authoritative production pointer
# --------------------------------------------------------------------------- #
def test_after_a_rollback_the_pointer_not_the_newest_tag_is_production(repo: Repo) -> None:
    _git(repo.path, "checkout", "-q", "release")
    _write(repo.path, "projectDMS/hotfix.py", "X = 2\n")
    newer = _commit(repo.path, "release 2")
    _tag(repo.path, "prod-2", newer)
    repo.baseline(registry=_registry(backport_ledger=[
        {"release_tag": "prod-1", "production_sha": repo.prod, "owner": "o", "status": "proposed", "backport_pr": "#1"},
        {"release_tag": "prod-2", "production_sha": newer, "owner": "o", "status": "open"}]))
    report = _run(repo)
    assert report.production == repo.prod and report.production_tag == "prod-1"


def test_an_older_release_tagged_later_does_not_move_production(repo: Repo) -> None:
    repo.baseline()
    first = _git(repo.path, "rev-list", "--max-parents=0", "HEAD")
    _tag(repo.path, "prod-0-late", first)
    report = _run(repo)
    assert report.production_tag == "prod-1"
    assert any("prod-0-late: no ledger entry" in b for b in report.blockers)


def test_diverged_release_tags_do_not_change_the_pointer(repo: Repo) -> None:
    _git(repo.path, "checkout", "-q", "-b", "other", "main")
    _write(repo.path, "projectDMS/other.py", "X = 1\n")
    other = _commit(repo.path, "unrelated line")
    _tag(repo.path, "prod-x", other)
    repo.baseline(registry=_registry(backport_ledger=[
        {"release_tag": "prod-1", "production_sha": repo.prod, "owner": "o", "status": "proposed", "backport_pr": "#1"},
        {"release_tag": "prod-x", "production_sha": other, "owner": "o", "status": "open"}]))
    assert _run(repo).production_tag == "prod-1"


@pytest.mark.parametrize("pointer,error", [
    ({"current": {}}, "no current release_tag"),
    ({"current": {"release_tag": "prod-1", "release_sha": "0" * 40, "manifest_sha256": MANIFEST}}, "does not match tag"),
    ({"current": {"release_tag": "prod-1", "release_sha": "SELF", "manifest_sha256": "b" * 64}}, "manifest_sha256"),
    ({"current": {"release_tag": "release-1", "release_sha": "SELF", "manifest_sha256": MANIFEST}}, "does not match 'prod-\\*'"),
    ({"current": {"release_tag": "prod-missing", "release_sha": "SELF", "manifest_sha256": MANIFEST}}, "not present"),
], ids=["empty", "wrong-sha", "wrong-manifest", "wrong-pattern", "missing-tag"])
def test_an_untrustworthy_pointer_fails_closed(repo: Repo, pointer: Dict, error: str) -> None:
    cur = pointer.get("current", {})
    if cur.get("release_sha") == "SELF":
        cur["release_sha"] = repo.prod
    repo.baseline(pointer=pointer)
    with pytest.raises(gate.BaselineError, match=error):
        _run(repo)


def test_a_candidate_cannot_point_production_at_something_that_was_not_released(repo: Repo) -> None:
    repo.baseline()
    pointer = "projectDMS/release/production_pointer.yml"
    for text in (yaml.safe_dump(_pointer("prod-1", "b" * 40)), "- not a pointer", None):
        if text is None:
            (repo.path / pointer).unlink()
        else:
            _write(repo.path, pointer, text)
        _commit(repo.path, "quiet change of the production reference")
        assert any("candidate production pointer" in b for b in _run(repo).blockers)


def test_moving_the_production_reference_to_a_real_release_is_announced(repo: Repo) -> None:
    repo.baseline()
    _tag(repo.path, "prod-2", repo.prod)
    _write(repo.path, "projectDMS/release/production_pointer.yml", yaml.safe_dump(_pointer("prod-2", repo.prod)))
    _commit(repo.path, "promotion")
    report = _run(repo)
    assert any("moves the production reference: prod-1 -> prod-2" in w for w in report.warnings)
    assert not any("pointer" in b for b in report.blockers)


def test_a_missing_pointer_fails_closed(repo: Repo) -> None:
    repo.baseline()
    _git(repo.path, "checkout", "-q", "main")
    (repo.path / "projectDMS/release/production_pointer.yml").unlink()
    _commit(repo.path, "pointer removed on the baseline")
    _git(repo.path, "checkout", "-q", "-B", "candidate", "main")
    with pytest.raises(gate.BaselineError, match="no registry or production pointer"):
        _run(repo)


def test_a_lightweight_production_tag_fails_closed(repo: Repo) -> None:
    _tag(repo.path, "prod-light", repo.prod, annotated=False)
    repo.baseline(pointer=_pointer("prod-light", repo.prod))
    with pytest.raises(gate.BaselineError, match="lightweight"):
        _run(repo)


def test_production_override_is_refused_in_release_mode(repo: Repo, tmp_path: Path) -> None:
    repo.baseline()
    first = _git(repo.path, "rev-list", "--max-parents=0", "HEAD")
    with pytest.raises(gate.BaselineError, match="not allowed in release mode"):
        _run(repo, mode="release", junit=_green(tmp_path), production=first)
    assert any("overrides the pointer" in w for w in _run(repo, production=first).warnings)


# --------------------------------------------------------------------------- #
# PG-07 / H7: ledger
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("ledger,finding", [
    ([{"release_tag": "prod-other", "production_sha": "", "owner": "o", "status": "open"}], "prod-1: no ledger entry"),
    ([{"release_tag": "prod-1", "production_sha": "0" * 40, "owner": "o", "status": "open"}], "does not match the tag"),
    ([{"release_tag": "prod-1", "production_sha": "SELF", "owner": "o", "status": "done"}], "invalid status"),
    ([{"release_tag": "prod-1", "production_sha": "SELF", "owner": "", "status": "open"}], "no owner"),
    ([{"release_tag": "prod-1", "production_sha": "SELF", "owner": "o", "status": "proposed"}], "without backport_pr"),
    ([{"release_tag": "prod-1", "production_sha": "SELF", "owner": "o", "status": "open"}] * 2, "duplicates"),
    ([{"release_tag": "prod-1", "production_sha": "SELF", "owner": "o", "status": "complete", "backport_pr": "#1",
       "completed_by": "0" * 40}], "completed_by is not a merge"),
    ([{"release_tag": "prod-1", "production_sha": "SELF", "owner": "o", "status": "open"},
      {"release_tag": "prod-9", "production_sha": "SELF", "owner": "o", "status": "open"}], "unknown tag prod-9"),
], ids=["missing", "wrong-sha", "bad-status", "no-owner", "proposed-no-pr", "duplicate", "complete-no-merge", "unknown-tag"])
def test_an_invalid_ledger_is_blocked(repo: Repo, ledger: List[Dict], finding: str) -> None:
    rows = [dict(r, production_sha=repo.prod if r.get("production_sha") == "SELF" else r.get("production_sha"))
            for r in ledger]
    repo.baseline(registry=_registry(backport_ledger=rows))
    assert any(finding in b for b in _run(repo).blockers)


def test_a_complete_entry_with_a_real_merge_on_the_baseline_is_accepted(repo: Repo) -> None:
    merge = _git(repo.path, "rev-parse", "main")
    repo.baseline(registry=_registry(backport_ledger=[{"release_tag": "prod-1", "production_sha": repo.prod,
                                                       "owner": "o", "status": "complete", "backport_pr": "#1",
                                                       "completed_by": merge}]))
    assert not _run(repo).ledger_findings


# --------------------------------------------------------------------------- #
# PG-08 / H9: the gate cannot weaken itself
# --------------------------------------------------------------------------- #
def test_the_baseline_decides_even_if_the_candidate_guts_the_gate(repo: Repo, tmp_path: Path) -> None:
    repo.baseline()
    _write(repo.path, "projectDMS/scripts/production_parity_gate.py", "def evaluate(*a, **k):\n    return 'pass'\n")
    _write(repo.path, "projectDMS/release/production_parity.yml", "required_tests: []\n")
    (repo.path / CONTROL_FILE).unlink()
    _commit(repo.path, "gut the gate and delete the control")
    report = _run(repo, junit=_green(tmp_path))
    assert report.status == "blocked"
    assert "projectDMS/scripts/production_parity_gate.py" in report.governance_changes


def test_governance_changes_block_a_release_without_approval(repo: Repo, tmp_path: Path) -> None:
    repo.baseline()
    _write(repo.path, WORKFLOW, WORKFLOW_OK + "# touched\n")
    _commit(repo.path, "edit the workflow")
    assert any("governance files changed" in b for b in _run(repo, mode="release", junit=_green(tmp_path)).blockers)
    assert any("governance files changed" in w for w in _run(repo, mode="main", junit=_green(tmp_path)).warnings)


def test_reports_are_written_and_exit_codes_distinguish_fail_closed(repo: Repo, tmp_path: Path) -> None:
    repo.baseline()
    out = tmp_path / "r.md"
    code = gate.main(["--repo", str(repo.path), "--baseline-ref", "main", "--mode", "release", "--md-out", str(out)])
    assert code == 1 and "BLOCKED" in out.read_text(encoding="utf-8")
    _git(repo.path, "tag", "-d", "prod-1")
    assert gate.main(["--repo", str(repo.path), "--baseline-ref", "main", "--mode", "main"]) == 2

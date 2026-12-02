"""The production parity gate blocks a candidate that would lose production work.

Each test builds a small throwaway git repository with production tags and a
candidate branch, then runs scripts/production_parity_gate.py on it.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

GATE_PATH = Path(__file__).resolve().parents[3] / "scripts" / "production_parity_gate.py"
_spec = importlib.util.spec_from_file_location("production_parity_gate", GATE_PATH)
assert _spec is not None and _spec.loader is not None
gate = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = gate  # dataclasses look the module up by name
_spec.loader.exec_module(gate)

TEST_FILE = "backend/rbac_backend/tests/test_pilot.py"
SUITE = "backend/rbac_backend/tests/integration/test_pilot_mongo.py"
WORKFLOW = ".github/workflows/ci.yml"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _write(repo: Path, path: str, text: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _registry(**overrides) -> str:
    data = {
        "production_tag_pattern": "prod-*",
        "required_tests": [{
            "id": "pilot",
            "tests": [f"{TEST_FILE}::test_outsider_is_refused"],
            "ci_must_run": [SUITE],
        }],
        "intentional_differences": [],
        "backport_ledger": [{"release_tag": "prod-1", "owner": "owner", "status": "open", "backport_pr": "#1"}],
    }
    data.update(overrides)
    return yaml.safe_dump(data)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.test")
    _git(tmp_path, "config", "user.name", "t")
    _write(tmp_path, "projectDMS/app.py", "VALUE = 1\n")
    _write(tmp_path, "projectDMS/release/production_parity.yml", _registry())
    _write(tmp_path, f"projectDMS/{TEST_FILE}", "def test_outsider_is_refused():\n    pass\n")
    _write(tmp_path, WORKFLOW, f"suites:\n  - {SUITE}\n")
    _commit(tmp_path, "base")
    # production: a release branch with a security fix, tagged at promotion
    _git(tmp_path, "checkout", "-q", "-b", "release")
    _write(tmp_path, "projectDMS/security.py", "ALLOW_LIST = True\n")
    _commit(tmp_path, "security fix shipped from the release branch")
    _git(tmp_path, "tag", "-a", "prod-1", "-m", "release 1")
    _git(tmp_path, "checkout", "-q", "main")
    return tmp_path


def _run(repo: Path, mode: str = "release", candidate: str = "HEAD"):
    return gate.evaluate(repo, candidate=candidate, production=None,
                         registry_path="projectDMS/release/production_parity.yml", mode=mode)


def test_a_candidate_that_descends_from_production_passes(repo: Path) -> None:
    _git(repo, "merge", "-q", "--no-ff", "-m", "backport", "prod-1")
    report = _run(repo)
    assert report.status == "pass" and report.production_is_ancestor and not report.missing_commits


def test_a_candidate_missing_a_production_fix_is_blocked_for_release(repo: Path) -> None:
    report = _run(repo)
    assert report.status == "blocked"
    assert [c["subject"] for c in report.missing_commits] == ["security fix shipped from the release branch"]
    assert any(d["path"] == "projectDMS/security.py" and d["kind"] == "deleted in candidate"
               for d in report.file_differences)


def test_on_main_an_open_backport_is_a_warning_not_a_block(repo: Path) -> None:
    report = _run(repo, mode="main")
    assert report.status == "pass" and report.warnings and "backport in progress" in report.warnings[0]


def test_a_complete_ledger_entry_cannot_hide_missing_work(repo: Path) -> None:
    _write(repo, "projectDMS/release/production_parity.yml", _registry(
        backport_ledger=[{"release_tag": "prod-1", "owner": "owner", "status": "complete"}]))
    _commit(repo, "claims the backport is done")
    assert _run(repo, mode="main").status == "blocked"


def test_a_cherry_picked_fix_with_the_same_content_is_not_missing(repo: Path) -> None:
    _write(repo, "projectDMS/security.py", "ALLOW_LIST = True\n")
    _commit(repo, "same fix, different commit")
    report = _run(repo)
    assert report.status == "pass" and not report.missing_commits and not report.production_is_ancestor


def test_a_deleted_regression_test_is_blocked_even_when_history_is_complete(repo: Path) -> None:
    _git(repo, "merge", "-q", "--no-ff", "-m", "backport", "prod-1")
    _write(repo, f"projectDMS/{TEST_FILE}", "def test_something_else():\n    pass\n")
    _commit(repo, "renames the security test")
    report = _run(repo)
    assert report.status == "blocked" and report.missing_tests == [f"pilot: {TEST_FILE}::test_outsider_is_refused"]


def test_a_real_mongo_suite_dropped_from_ci_is_blocked(repo: Path) -> None:
    _git(repo, "merge", "-q", "--no-ff", "-m", "backport", "prod-1")
    _write(repo, WORKFLOW, "suites: []\n")
    _commit(repo, "drops the suite from CI")
    report = _run(repo)
    assert report.status == "blocked" and report.unwired_suites == [f"pilot: {SUITE}"]


def test_a_release_without_a_ledger_entry_is_blocked(repo: Path) -> None:
    _git(repo, "merge", "-q", "--no-ff", "-m", "backport", "prod-1")
    _write(repo, "projectDMS/release/production_parity.yml", _registry(backport_ledger=[]))
    _commit(repo, "no ledger")
    assert any("no backport ledger entry" in b for b in _run(repo).blockers)


def test_an_approved_intentional_difference_is_not_counted(repo: Path) -> None:
    _write(repo, "projectDMS/release/production_parity.yml", _registry(intentional_differences=[
        {"path": "projectDMS/security.py", "reason": "replaced by policy engine", "approved_by": "owner"}]))
    _commit(repo, "records the approved difference")
    report = _run(repo)
    assert not report.missing_commits
    assert any(d["classification"].startswith("approved") for d in report.file_differences)


def test_the_current_release_is_the_tip_of_the_production_line_not_the_newest_tag(repo: Path) -> None:
    _git(repo, "checkout", "-q", "release")
    _write(repo, "projectDMS/hotfix.py", "FIX = 2\n")
    _commit(repo, "hotfix")
    _git(repo, "tag", "-a", "prod-2", "-m", "release 2")
    first = _git(repo, "rev-list", "-n1", "prod-1")
    _git(repo, "tag", "-a", "prod-0-late", first, "-m", "older release tagged later")
    _git(repo, "checkout", "-q", "main")
    assert gate.latest_production_tag(repo, "prod-*") == "prod-2"


def test_diverged_production_tags_are_refused(repo: Path) -> None:
    _git(repo, "checkout", "-q", "-b", "other", "main")
    _write(repo, "projectDMS/other.py", "X = 1\n")
    _commit(repo, "unrelated line")
    _git(repo, "tag", "-a", "prod-x", "-m", "diverged")
    _git(repo, "checkout", "-q", "main")
    with pytest.raises(RuntimeError, match="do not form one line"):
        gate.latest_production_tag(repo, "prod-*")


def test_reports_are_written(repo: Path, tmp_path_factory) -> None:
    out = tmp_path_factory.mktemp("out")
    code = gate.main(["--repo", str(repo), "--json-out", str(out / "r.json"), "--md-out", str(out / "r.md")])
    assert code == 1
    assert '"status": "blocked"' in (out / "r.json").read_text(encoding="utf-8")
    assert "# Production parity: BLOCKED" in (out / "r.md").read_text(encoding="utf-8")


def test_a_proposed_backport_is_still_reported_and_still_blocks_a_release(repo: Path) -> None:
    _write(repo, "projectDMS/release/production_parity.yml", _registry(
        backport_ledger=[{"release_tag": "prod-1", "owner": "owner", "status": "proposed", "backport_pr": "#2"}]))
    _commit(repo, "backport proposed, not merged")
    assert _run(repo, mode="main").warnings
    assert _run(repo, mode="release").status == "blocked"

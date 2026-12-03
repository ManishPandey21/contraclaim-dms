#!/usr/bin/env python3
"""Production parity gate (v2): a candidate must not lose what production runs.

What it trusts, and what it does not
------------------------------------
Everything that decides the verdict is read from a TRUSTED BASELINE ref (the
protected branch a pull request targets), never from the candidate:

* the production pointer (``release/production_pointer.yml``), the
  authoritative record of the release that is running now, rollbacks included;
* the registry (``release/production_parity.yml``): protected controls, their
  required tests and CI suites, governance approvals and the backport ledger;
* in CI, this script itself (the workflow runs the baseline's copy).

The candidate's own registry is only compared with the baseline's: it may add
requirements, never drop them without a baseline approval.

Checks
------
1. Production record. The pointer names an annotated ``prod-*`` tag whose
   commit and message match the pointer (release SHA, manifest hash). Anything
   missing, lightweight or inconsistent fails closed (exit 2).
2. History (informational). Ancestry, and production commits that are not
   patch-equivalent in the candidate. Ancestry never ends the evaluation: a
   descendant can still revert a control.
3. Protected controls. For every file that implements a protected control, the
   candidate's content is compared with production's. A changed file passes
   only with execution evidence that every test of that control passed on this
   exact candidate; a deleted file needs a baseline ``replacement`` approval.
4. Required tests. Each must exist in the candidate, must not be weaker than
   the baseline's version (fewer assertions, an empty body, a skip or xfail
   marker), and, given execution evidence, must have run and passed (not
   skipped, xfailed or missing).
5. CI wiring. Each required real-Mongo suite must be named in an active,
   blocking workflow step (not a comment, not ``if: false``, not
   ``continue-on-error``).
6. Registry. The candidate registry keeps every baseline control, test, suite
   and protected path, unless a baseline ``registry_change`` approval covers it.
7. Ledger. Every production tag has exactly one valid entry whose SHA matches
   the tag; ``complete`` needs a merge that is on the baseline and contains
   the release.
8. Governance. Candidate changes to the gate, its registry, the pointer, the
   workflows or the gate's tests are reported. They need code-owner review;
   in release mode they block without a baseline ``governance_change``
   approval.

Approvals live only in the baseline registry and carry: id, kind, scope
(paths / tests / controls), reason, baseline_sha (the production release they
were granted against), reviewed_change, approved_by (one of
``governance.approvers``), approved_on, expires_on (at most 180 days later) and
evidence. A malformed, expired, out-of-scope or foreign approval counts as no
approval.

This script is one control among several. It cannot stop someone with write
access from changing the protected branch itself; that needs branch protection
or rulesets (see PRODUCTION_READINESS_RELEASE_GATE.md, "Production parity").

Exit 0 pass, 1 blocked, 2 could not establish a trusted baseline.
"""

from __future__ import annotations

import argparse
import ast
import datetime as dt
import json
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Optional, Tuple

import yaml

GATE_VERSION = 2
PROJECT_PREFIX = "projectDMS/"
REGISTRY_PATH = "projectDMS/release/production_parity.yml"
POINTER_PATH = "projectDMS/release/production_pointer.yml"
WORKFLOW_DIR = ".github/workflows"
GOVERNANCE_PATHS = (
    "projectDMS/scripts/production_parity_gate.py",
    REGISTRY_PATH,
    POINTER_PATH,
    "projectDMS/backend/rbac_backend/tests/test_production_parity_gate.py",
    ".github/CODEOWNERS",
    WORKFLOW_DIR + "/",
)
LEDGER_STATUSES = ("open", "proposed", "complete")
APPROVAL_KINDS = ("replacement", "test_change", "registry_change", "intentional_difference", "governance_change")
APPROVAL_FIELDS = ("id", "kind", "scope", "reason", "baseline_sha", "reviewed_change", "approved_by",
                   "approved_on", "expires_on", "evidence")
MAX_APPROVAL_DAYS = 180


class BaselineError(RuntimeError):
    """The trusted baseline cannot be established; the gate fails closed."""


# ---------------------------------------------------------------------- #
# git helpers
# ---------------------------------------------------------------------- #
def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    if proc.returncode != 0:
        raise BaselineError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def git_ok(repo: Path, *args: str) -> bool:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True).returncode == 0


def blob(repo: Path, rev: str, path: str) -> Optional[str]:
    proc = subprocess.run(["git", "rev-parse", f"{rev}:{path}"], cwd=repo, capture_output=True, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else None


def show(repo: Path, rev: str, path: str) -> Optional[str]:
    proc = subprocess.run(["git", "show", f"{rev}:{path}"], cwd=repo, capture_output=True, text=True)
    return proc.stdout if proc.returncode == 0 else None


def list_tree(repo: Path, rev: str, prefix: str) -> List[str]:
    out = subprocess.run(["git", "ls-tree", "-r", "--name-only", rev, prefix], cwd=repo, capture_output=True, text=True)
    return [line for line in out.stdout.splitlines() if line]


# ---------------------------------------------------------------------- #
# report
# ---------------------------------------------------------------------- #
@dataclass
class Report:
    mode: str
    candidate: str
    baseline: str
    production: str = ""
    production_tag: str = ""
    production_is_ancestor: bool = False
    missing_commits: List[Dict[str, Any]] = field(default_factory=list)
    protected_changes: List[Dict[str, Any]] = field(default_factory=list)
    test_findings: List[str] = field(default_factory=list)
    wiring_findings: List[str] = field(default_factory=list)
    registry_findings: List[str] = field(default_factory=list)
    ledger_findings: List[str] = field(default_factory=list)
    governance_changes: List[str] = field(default_factory=list)
    approvals_used: List[str] = field(default_factory=list)
    approval_findings: List[str] = field(default_factory=list)
    evidence: Dict[str, Any] = field(default_factory=dict)
    blockers: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        return "blocked" if self.blockers else "pass"


# ---------------------------------------------------------------------- #
# production pointer (authoritative current release)
# ---------------------------------------------------------------------- #
def resolve_production(repo: Path, pointer: Dict[str, Any], pattern: str) -> Tuple[str, str]:
    current = (pointer or {}).get("current") or {}
    tag, sha = current.get("release_tag"), current.get("release_sha")
    if not tag or not sha:
        raise BaselineError("production pointer has no current release_tag / release_sha")
    if not PurePosixPath(tag).match(pattern):
        raise BaselineError(f"production pointer tag {tag!r} does not match {pattern!r}")
    if not git_ok(repo, "rev-parse", "--verify", "-q", f"refs/tags/{tag}"):
        raise BaselineError(f"production tag {tag} is not present (fetch tags)")
    if git(repo, "cat-file", "-t", f"refs/tags/{tag}") != "tag":
        raise BaselineError(f"production tag {tag} is lightweight; release tags must be annotated")
    tagged = git(repo, "rev-parse", f"refs/tags/{tag}^{{commit}}")
    if tagged != sha:
        raise BaselineError(f"production pointer SHA {sha[:12]} does not match tag {tag} ({tagged[:12]})")
    message = git(repo, "cat-file", "-p", f"refs/tags/{tag}")
    for key in ("release_sha", "manifest_sha256"):
        value = current.get(key)
        if not value or value not in message:
            raise BaselineError(f"production tag {tag} does not record the pointer's {key}")
    return tag, sha


# ---------------------------------------------------------------------- #
# approvals (baseline only)
# ---------------------------------------------------------------------- #
def _date(value: Any) -> Optional[dt.date]:
    if isinstance(value, dt.date):
        return value
    try:
        return dt.date.fromisoformat(str(value))
    except ValueError:
        return None


def valid_approvals(registry: Dict[str, Any], production: str, today: dt.date, report: Report) -> List[Dict[str, Any]]:
    approvers = set(((registry.get("governance") or {}).get("approvers")) or [])
    ok: List[Dict[str, Any]] = []
    for item in registry.get("approvals") or []:
        ident = str(item.get("id") or "<no id>")
        missing = [f for f in APPROVAL_FIELDS if not item.get(f)]
        problem = None
        if missing:
            problem = f"missing {', '.join(missing)}"
        elif item["kind"] not in APPROVAL_KINDS:
            problem = f"unknown kind {item['kind']!r}"
        elif item["approved_by"] not in approvers:
            problem = f"approved_by {item['approved_by']!r} is not a governance approver"
        elif item["baseline_sha"] != production:
            problem = "granted against a different production release"
        else:
            on, until = _date(item["approved_on"]), _date(item["expires_on"])
            if on is None or until is None:
                problem = "invalid dates"
            elif (until - on).days > MAX_APPROVAL_DAYS:
                problem = f"validity exceeds {MAX_APPROVAL_DAYS} days"
            elif today > until:
                problem = f"expired on {until.isoformat()}"
            elif on > today:
                problem = "approved_on is in the future"
        if problem:
            report.approval_findings.append(f"approval {ident} ignored: {problem}")
        else:
            ok.append(item)
    return ok


def covering(approvals: List[Dict[str, Any]], kind: str, *, path: str = "", test: str = "",
             control: str = "") -> Optional[Dict[str, Any]]:
    for item in approvals:
        if item["kind"] != kind:
            continue
        scope = item.get("scope") or {}
        if path and path in (scope.get("paths") or []):
            return item
        if test and test in (scope.get("tests") or []):
            return item
        if control and control in (scope.get("controls") or []):
            return item
    return None


# ---------------------------------------------------------------------- #
# execution evidence (JUnit)
# ---------------------------------------------------------------------- #
def load_junit(paths: Iterable[str]) -> Dict[str, List[str]]:
    """Map ``module.dotted::test_name`` to the outcome of every case of it."""
    outcomes: Dict[str, List[str]] = {}
    for path in paths:
        root = ET.parse(path).getroot()
        for case in root.iter("testcase"):
            parts = (case.get("classname") or "").split(".")
            while parts and parts[-1][:1].isupper():
                parts.pop()
            name = (case.get("name") or "").split("[")[0]
            skipped = case.find("skipped")
            if skipped is not None:
                text = (skipped.get("type") or "") + (skipped.get("message") or "")
                outcome = "xfail" if "xfail" in text else "skipped"
            elif case.find("failure") is not None or case.find("error") is not None:
                outcome = "failed"
            else:
                outcome = "passed"
            outcomes.setdefault(f"{'.'.join(parts)}::{name}", []).append(outcome)
    return outcomes


def node_key(node: str) -> str:
    path, _, name = node.partition("::")
    return ".".join(PurePosixPath(path).with_suffix("").parts) + "::" + name.split("[")[0]


def evidence_state(outcomes: Dict[str, List[str]], node: str) -> str:
    # Several reports are combined: a real-Mongo test skips in the main run (no
    # database) and runs in the real-Mongo step. It counts as executed when it
    # passed somewhere and failed nowhere; skipped or xfail everywhere is not.
    seen = outcomes.get(node_key(node))
    if not seen:
        return "not run"
    if "failed" in seen:
        return "failed"
    if "passed" in seen:
        return "passed"
    return "not executed (" + ", ".join(sorted(set(seen))) + ")"


# ---------------------------------------------------------------------- #
# test strength (static)
# ---------------------------------------------------------------------- #
def _function(source: Optional[str], name: str) -> Optional[ast.AST]:
    if source is None:
        return None
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    return None


def _strength(fn: ast.AST) -> int:
    count = 0
    for node in ast.walk(fn):
        if isinstance(node, ast.Assert):
            count += 1
        elif isinstance(node, ast.Call):
            target = node.func
            name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")
            if name in ("raises", "assert_called_once_with", "assert_called_with", "assert_awaited",
                        "assert_not_called", "assert_any_call"):
                count += 1
    return count


def _disabled(fn: ast.AST) -> bool:
    for deco in getattr(fn, "decorator_list", []):
        text = ast.unparse(deco)
        if any(mark in text for mark in ("mark.skip", "mark.xfail", "skipif")):
            return True
    body = [n for n in getattr(fn, "body", []) if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]
    if not body or all(isinstance(n, ast.Pass) for n in body):
        return True
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and ast.unparse(node.func) in ("pytest.skip", "pytest.xfail"):
            return True
    return False


# ---------------------------------------------------------------------- #
# workflow wiring
# ---------------------------------------------------------------------- #
def _false(value: Any) -> bool:
    return str(value).strip().lower() in ("false", "${{ false }}")


def active_step_text(repo: Path, rev: str) -> str:
    """The run text of every workflow step that runs and can fail its job."""
    texts: List[str] = []
    for path in list_tree(repo, rev, WORKFLOW_DIR):
        if not path.endswith((".yml", ".yaml")):
            continue
        try:
            doc = yaml.safe_load(show(repo, rev, path) or "") or {}
        except yaml.YAMLError:
            continue
        for job in (doc.get("jobs") or {}).values():
            if not isinstance(job, dict) or _false(job.get("if", "")) or job.get("continue-on-error") is True:
                continue
            for step in job.get("steps") or []:
                if not isinstance(step, dict) or "run" not in step:
                    continue
                if _false(step.get("if", "")) or step.get("continue-on-error") is True:
                    continue
                lines = [ln.split(" #")[0] for ln in str(step["run"]).splitlines() if not ln.strip().startswith("#")]
                texts.append("\n".join(lines))
    return "\n".join(texts)


# ---------------------------------------------------------------------- #
# evaluation
# ---------------------------------------------------------------------- #
def _controls(registry: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {str(c["id"]): c for c in registry.get("required_tests") or [] if c.get("id")}


def check_registry(base: Dict[str, Any], cand: Dict[str, Any], approvals: List[Dict[str, Any]],
                   report: Report) -> None:
    base_c, cand_c = _controls(base), _controls(cand)
    for cid, control in base_c.items():
        if cid not in cand_c:
            if covering(approvals, "registry_change", control=cid):
                report.approvals_used.append(f"registry_change for control {cid}")
            else:
                report.registry_findings.append(f"control {cid} removed from the registry")
            continue
        for key in ("tests", "ci_must_run", "protected_paths"):
            dropped = set(control.get(key) or []) - set(cand_c[cid].get(key) or [])
            for item in sorted(dropped):
                if covering(approvals, "registry_change", test=item, path=item):
                    report.approvals_used.append(f"registry_change for {item}")
                else:
                    report.registry_findings.append(f"{cid}: {key} entry {item} removed")


def check_ledger(repo: Path, registry: Dict[str, Any], baseline: str, pattern: str, report: Report) -> None:
    by_tag: Dict[str, List[Dict[str, Any]]] = {}
    for entry in registry.get("backport_ledger") or []:
        by_tag.setdefault(str(entry.get("release_tag")), []).append(entry)
    tags = [t for t in git(repo, "for-each-ref", "--format=%(refname:short)", f"refs/tags/{pattern}").splitlines() if t]
    for tag in tags:
        rows = by_tag.get(tag, [])
        if not rows:
            report.ledger_findings.append(f"{tag}: no ledger entry")
            continue
        if len(rows) > 1:
            report.ledger_findings.append(f"{tag}: {len(rows)} ledger entries (duplicates)")
        entry = rows[0]
        sha = git(repo, "rev-parse", f"refs/tags/{tag}^{{commit}}")
        if entry.get("production_sha") != sha:
            report.ledger_findings.append(f"{tag}: production_sha does not match the tag ({sha[:12]})")
        if not entry.get("owner"):
            report.ledger_findings.append(f"{tag}: no owner")
        status = entry.get("status")
        if status not in LEDGER_STATUSES:
            report.ledger_findings.append(f"{tag}: invalid status {status!r}")
        if status in ("proposed", "complete") and not entry.get("backport_pr"):
            report.ledger_findings.append(f"{tag}: {status} without backport_pr")
        if status == "complete":
            merge = entry.get("completed_by")
            if (not merge or not git_ok(repo, "merge-base", "--is-ancestor", str(merge), baseline)
                    or not git_ok(repo, "merge-base", "--is-ancestor", sha, str(merge))):
                report.ledger_findings.append(
                    f"{tag}: complete, but completed_by is not a merge on the baseline that contains the release")
    for tag in by_tag:
        if tag not in tags:
            report.ledger_findings.append(f"ledger entry for unknown tag {tag}")


def evaluate(
    repo: Path,
    *,
    candidate: str,
    baseline: str,
    mode: str,
    junit: Iterable[str] = (),
    evidence_sha: Optional[str] = None,
    production: Optional[str] = None,
    today: Optional[dt.date] = None,
) -> Report:
    today = today or dt.date.today()
    base_sha = git(repo, "rev-parse", f"{baseline}^{{commit}}")
    cand_sha = git(repo, "rev-parse", f"{candidate}^{{commit}}")
    report = Report(mode=mode, candidate=cand_sha, baseline=base_sha)

    registry_text = show(repo, base_sha, REGISTRY_PATH)
    pointer_text = show(repo, base_sha, POINTER_PATH)
    if registry_text is None or pointer_text is None:
        raise BaselineError("the baseline has no registry or production pointer; the gate cannot be trusted")
    registry = yaml.safe_load(registry_text) or {}
    pattern = registry.get("production_tag_pattern", "prod-*")
    tag, prod_sha = resolve_production(repo, yaml.safe_load(pointer_text) or {}, pattern)
    if production and git(repo, "rev-parse", f"{production}^{{commit}}") != prod_sha:
        if mode == "release":
            raise BaselineError("--production differs from the authoritative pointer; not allowed in release mode")
        report.warnings.append(f"--production overrides the pointer ({tag}); main mode only")
        prod_sha = git(repo, "rev-parse", f"{production}^{{commit}}")
    report.production, report.production_tag = prod_sha, tag
    approvals = valid_approvals(registry, prod_sha, today, report)

    # The candidate may move the production reference only to another real
    # release, and never unannounced.
    cand_pointer = show(repo, cand_sha, POINTER_PATH)
    if cand_pointer != pointer_text:
        try:
            new_tag, new_sha = resolve_production(repo, yaml.safe_load(cand_pointer or "") or {}, pattern)
            report.warnings.append(f"this change moves the production reference: {tag} -> {new_tag} ({new_sha[:12]})")
        except (BaselineError, yaml.YAMLError, AttributeError) as exc:
            report.blockers.append(f"candidate production pointer is not valid: {exc}")

    # history: informational, never a shortcut
    report.production_is_ancestor = git_ok(repo, "merge-base", "--is-ancestor", prod_sha, cand_sha)
    if not report.production_is_ancestor:
        for line in git(repo, "cherry", cand_sha, prod_sha).splitlines():
            if not line.startswith("+ "):
                continue
            sha = line[2:].strip()
            files = git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "-m", "--first-parent", sha).splitlines()
            differing = [f for f in files if f and blob(repo, prod_sha, f) != blob(repo, cand_sha, f)
                         and not covering(approvals, "intentional_difference", path=f)]
            if differing:
                report.missing_commits.append({"commit": sha[:12], "subject": git(repo, "log", "-1", "--format=%s", sha),
                                               "files_differing": differing})

    # execution evidence
    outcomes: Dict[str, List[str]] = {}
    junit = list(junit)
    if junit:
        outcomes = load_junit(junit)
        report.evidence = {"junit": junit, "sha": evidence_sha, "cases": sum(len(v) for v in outcomes.values())}
        if evidence_sha != cand_sha:
            report.blockers.append("execution evidence is not for this candidate SHA")
            outcomes = {}
    have_evidence = bool(outcomes)

    controls = _controls(registry)
    cand_registry = yaml.safe_load(show(repo, cand_sha, REGISTRY_PATH) or "") or {}
    check_registry(registry, cand_registry, approvals, report)

    for cid, control in controls.items():
        tests = list(control.get("tests") or [])
        # protected control implementation
        for path in control.get("protected_paths") or []:
            if blob(repo, prod_sha, path) == blob(repo, cand_sha, path):
                continue
            if blob(repo, cand_sha, path) is None:
                if covering(approvals, "replacement", path=path):
                    report.approvals_used.append(f"replacement of {path}")
                else:
                    report.protected_changes.append({"control": cid, "path": path,
                                                     "finding": "deleted without an approved replacement"})
                continue
            if not have_evidence:
                report.protected_changes.append({"control": cid, "path": path,
                                                 "finding": "changed; no execution evidence for its tests"})
                continue
            failing = [t for t in tests if evidence_state(outcomes, t) != "passed"]
            if failing:
                report.protected_changes.append({"control": cid, "path": path,
                                                 "finding": f"changed and {len(failing)} control test(s) did not pass"})
            else:
                report.warnings.append(f"{cid}: {path} differs from production; all {len(tests)} control tests passed")
        # required tests: presence, strength, execution
        for node in tests:
            path, _, name = node.partition("::")
            name = name.split("[")[0]
            cand_fn = _function(show(repo, cand_sha, PROJECT_PREFIX + path), name)
            base_fn = _function(show(repo, base_sha, PROJECT_PREFIX + path), name)
            approved = covering(approvals, "test_change", test=node)
            if approved:
                report.approvals_used.append(f"test_change for {node}")
            if cand_fn is None:
                if not approved:
                    report.test_findings.append(f"{cid}: {node} missing")
                continue
            if not approved:
                if _disabled(cand_fn):
                    report.test_findings.append(f"{cid}: {node} is empty, skipped or xfail")
                elif base_fn is not None and _strength(cand_fn) < _strength(base_fn):
                    report.test_findings.append(
                        f"{cid}: {node} has {_strength(cand_fn)} assertion(s); the baseline has {_strength(base_fn)}")
                if have_evidence and evidence_state(outcomes, node) != "passed":
                    report.test_findings.append(f"{cid}: {node} {evidence_state(outcomes, node)}")

    steps = active_step_text(repo, cand_sha)
    for cid, control in controls.items():
        for suite in control.get("ci_must_run") or []:
            if suite not in steps:
                report.wiring_findings.append(f"{cid}: {suite} is not in an active, blocking workflow step")

    check_ledger(repo, registry, base_sha, pattern, report)
    changed = git(repo, "diff", "--name-only", base_sha, cand_sha).splitlines()
    report.governance_changes = sorted({f for f in changed
                                        if any(f == g or (g.endswith("/") and f.startswith(g)) for g in GOVERNANCE_PATHS)})
    decide(report, approvals)
    return report


def decide(report: Report, approvals: List[Dict[str, Any]]) -> None:
    if report.missing_commits:
        report.blockers.append(f"{len(report.missing_commits)} production commit(s) missing from the candidate")
    for item in report.protected_changes:
        report.blockers.append(f"protected control {item['control']}: {item['path']} {item['finding']}")
    report.blockers.extend(report.test_findings)
    report.blockers.extend(report.wiring_findings)
    report.blockers.extend(report.registry_findings)
    report.blockers.extend(report.ledger_findings)
    if report.mode == "release" and not report.evidence:
        report.blockers.append("no execution evidence (release mode requires --junit for this candidate)")
    if report.governance_changes:
        message = "governance files changed (code-owner review required): " + ", ".join(report.governance_changes)
        if report.mode == "release" and not any(a["kind"] == "governance_change" for a in approvals):
            report.blockers.append(message)
        else:
            report.warnings.append(message)
    report.warnings.extend(report.approval_findings)


def to_markdown(report: Report) -> str:
    lines = [
        f"# Production parity (gate v{GATE_VERSION}): {report.status.upper()}", "",
        f"- Mode: `{report.mode}`",
        f"- Candidate: `{report.candidate[:12]}`; trusted baseline: `{report.baseline[:12]}`",
        f"- Production (authoritative pointer): `{report.production[:12]}` ({report.production_tag})",
        f"- Production is an ancestor of the candidate: {'yes' if report.production_is_ancestor else 'no'} (informational)",
        f"- Execution evidence: {json.dumps(report.evidence) if report.evidence else 'none'}", "",
    ]
    for title, items in (("Blockers", report.blockers), ("Warnings", report.warnings),
                         ("Approvals used", report.approvals_used), ("Governance changes", report.governance_changes)):
        lines.append(f"## {title}")
        lines.extend([f"- {i}" for i in items] or ["- none"])
        lines.append("")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--candidate", default="HEAD")
    parser.add_argument("--baseline-ref", required=True, help="trusted protected ref (e.g. origin/main)")
    parser.add_argument("--mode", choices=["main", "release"], default="release")
    parser.add_argument("--junit", action="append", default=[], help="JUnit report from this candidate's CI run")
    parser.add_argument("--evidence-sha", help="the commit the JUnit reports were produced from")
    parser.add_argument("--production", help="main mode only: override the pointer for an investigation")
    parser.add_argument("--json-out")
    parser.add_argument("--md-out")
    args = parser.parse_args(argv)
    repo = Path(args.repo)
    try:
        evidence_sha = git(repo, "rev-parse", f"{args.evidence_sha}^{{commit}}") if args.evidence_sha else None
        report = evaluate(repo, candidate=args.candidate, baseline=args.baseline_ref, mode=args.mode,
                          junit=args.junit, evidence_sha=evidence_sha, production=args.production)
    except BaselineError as exc:
        print(f"production parity: FAIL CLOSED: {exc}", file=sys.stderr)
        return 2
    payload = {**report.__dict__, "status": report.status, "gate_version": GATE_VERSION}
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(payload, indent=2), encoding="utf-8")
    markdown = to_markdown(report)
    if args.md_out:
        Path(args.md_out).write_text(markdown, encoding="utf-8")
    print(markdown)
    return 1 if report.blockers else 0


if __name__ == "__main__":
    raise SystemExit(main())

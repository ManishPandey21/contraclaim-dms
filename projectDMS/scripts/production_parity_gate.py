#!/usr/bin/env python3
"""Production parity gate: a candidate must not lose what production runs.

ADVISORY (2026-12-02). This version is a structural check, not a prevention
mechanism. Known gaps, fixed in the separate hardening change: ancestry
short-circuits the file and control checks; the registry and its approvals are
read from the candidate itself; test presence is checked by name, not by
execution evidence; the current release is inferred from tags rather than an
authoritative production record. CI runs it as a non-blocking job.

Why: the Letter Bench maintenance release (prod 2026-11-29) shipped pilot
controls and export/issue revalidation from PRs that targeted release
branches. Main never received them, so a release cut from main would have
silently dropped two security fixes. Git ancestry alone does not catch this
(cherry-picks break it), and file hashes alone give false alarms (legitimate
later changes). This gate combines four checks:

1. Production record. Production tags (``prod-*``) are created only after a
   release is promoted (docs/PRODUCTION_READINESS_RELEASE_GATE.md). The
   current production commit is the tag that descends from all the others,
   or ``--production``.
2. Commits. If production is an ancestor of the candidate, nothing can be
   missing. Otherwise every production commit that is not patch-equivalent in
   the candidate (``git cherry``) is checked file by file: a commit is missing
   when a file it touched differs from production and the difference is not
   an approved intentional difference.
3. Required behaviour. ``release/production_parity.yml`` lists the security
   and functional regression tests production depends on. Each must exist in
   the candidate (checked by AST), and each real-Mongo module must be in the
   CI must-run step. Tests prove behaviour, so refactoring that keeps them
   green is not flagged; deleting or renaming one is.
4. Backport ledger. Every production release tag needs a ledger entry with an
   owner. On ``--mode main`` an open entry (backport in progress) turns missing
   production commits into a warning; on ``--mode release`` anything missing
   blocks.

Exit 0 = pass, 1 = blocked, 2 = could not evaluate. Writes a JSON and a
Markdown report when asked.
"""

from __future__ import annotations

import argparse
import ast
import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

PROJECT_PREFIX = "projectDMS/"
DEFAULT_REGISTRY = "projectDMS/release/production_parity.yml"
CI_WORKFLOW = ".github/workflows/ci.yml"


def git(repo: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def git_ok(repo: Path, *args: str) -> bool:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True).returncode == 0


def blob(repo: Path, rev: str, path: str) -> Optional[str]:
    proc = subprocess.run(["git", "rev-parse", f"{rev}:{path}"], cwd=repo, capture_output=True, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else None


def show(repo: Path, rev: str, path: str) -> Optional[str]:
    proc = subprocess.run(["git", "show", f"{rev}:{path}"], cwd=repo, capture_output=True, text=True)
    return proc.stdout if proc.returncode == 0 else None


@dataclass
class Report:
    mode: str
    candidate: str
    production: str
    production_tag: Optional[str]
    production_is_ancestor: bool = False
    missing_commits: List[Dict[str, Any]] = field(default_factory=list)
    file_differences: List[Dict[str, str]] = field(default_factory=list)
    missing_tests: List[str] = field(default_factory=list)
    unwired_suites: List[str] = field(default_factory=list)
    ledger: Optional[Dict[str, Any]] = None
    blockers: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        return "blocked" if self.blockers else "pass"


def latest_production_tag(repo: Path, pattern: str) -> Optional[str]:
    """The production tag whose commit descends from every other production tag.

    Production releases form one line of history (each release is built from
    the one before), so the current release is the tip of that line. Tag
    creation time is not used: a tag for an older release can be created
    later. Tags that do not form one line are an error, not a guess.
    """
    tags = [t for t in git(repo, "for-each-ref", "--format=%(refname:short)", f"refs/tags/{pattern}").splitlines() if t]
    if not tags:
        return None
    commits = {t: git(repo, "rev-parse", f"{t}^{{commit}}") for t in tags}
    tips = [t for t in tags
            if all(commits[o] == commits[t] or git_ok(repo, "merge-base", "--is-ancestor", commits[o], commits[t])
                   for o in tags)]
    if not tips:
        raise RuntimeError(f"production tags {sorted(tags)} do not form one line of history; pass --production")
    return sorted(tips)[-1]


def _approved(path: str, intentional: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    for entry in intentional:
        if entry.get("path") == path:
            return entry
    return None


def check_commits(repo: Path, report: Report, intentional: List[Dict[str, Any]]) -> None:
    cand, prod = report.candidate, report.production
    report.production_is_ancestor = git_ok(repo, "merge-base", "--is-ancestor", prod, cand)
    for path in git(repo, "diff", "--name-only", prod, cand).splitlines():
        if not path:
            continue
        kind = "deleted in candidate" if blob(repo, cand, path) is None else (
            "added in candidate" if blob(repo, prod, path) is None else "modified")
        entry = _approved(path, intentional)
        report.file_differences.append({"path": path, "kind": kind,
                                        "classification": "approved: " + entry["reason"] if entry else "unreviewed"})
    if report.production_is_ancestor:
        return
    for line in git(repo, "cherry", cand, prod).splitlines():
        if not line.startswith("+ "):
            continue
        sha = line[2:].strip()
        files = git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "-m", "--first-parent", sha).splitlines()
        differing = [f for f in files if f and blob(repo, prod, f) != blob(repo, cand, f) and not _approved(f, intentional)]
        if differing:
            report.missing_commits.append({
                "commit": sha[:12],
                "subject": git(repo, "log", "-1", "--format=%s", sha),
                "files_differing": differing,
            })


def _test_functions(source: str) -> set:
    names = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            names.add(node.name)
    return names


def check_required_tests(repo: Path, report: Report, required: List[Dict[str, Any]]) -> None:
    workflow = show(repo, report.candidate, CI_WORKFLOW) or ""
    for group in required:
        for node in group.get("tests", []):
            path, _, name = node.partition("::")
            source = show(repo, report.candidate, PROJECT_PREFIX + path)
            if source is None or (name and name.split("[")[0] not in _test_functions(source)):
                report.missing_tests.append(f"{group['id']}: {node}")
        for suite in group.get("ci_must_run", []):
            if suite not in workflow:
                report.unwired_suites.append(f"{group['id']}: {suite}")


def check_ledger(report: Report, ledger: List[Dict[str, Any]]) -> None:
    if not report.production_tag:
        return
    entry = next((e for e in ledger if e.get("release_tag") == report.production_tag), None)
    report.ledger = entry
    if entry is None:
        report.blockers.append(f"no backport ledger entry for {report.production_tag}")
    elif not entry.get("owner"):
        report.blockers.append(f"backport ledger entry for {report.production_tag} has no owner")


def decide(report: Report) -> None:
    if report.missing_tests:
        report.blockers.append(f"{len(report.missing_tests)} required regression test(s) missing")
    if report.unwired_suites:
        report.blockers.append(f"{len(report.unwired_suites)} required real-Mongo suite(s) not in the CI must-run step")
    if report.missing_commits:
        msg = f"{len(report.missing_commits)} production commit(s) not present in the candidate"
        in_progress = report.ledger and report.ledger.get("status") in ("open", "proposed")
        if report.mode == "main" and in_progress:
            report.warnings.append(f"{msg}; backport in progress ({report.ledger.get('backport_pr')}, owner {report.ledger.get('owner')})")
        else:
            report.blockers.append(msg)
    unreviewed_deletions = [d["path"] for d in report.file_differences
                            if d["kind"] == "deleted in candidate" and d["classification"] == "unreviewed"]
    if unreviewed_deletions and not report.production_is_ancestor:
        report.warnings.append(f"{len(unreviewed_deletions)} production file(s) absent from the candidate")


def to_markdown(report: Report) -> str:
    lines = [
        f"# Production parity: {report.status.upper()}",
        "",
        f"- Mode: `{report.mode}`",
        f"- Candidate: `{report.candidate[:12]}`",
        f"- Production: `{report.production[:12]}` ({report.production_tag or 'given explicitly'})",
        f"- Production is an ancestor of the candidate: {'yes' if report.production_is_ancestor else 'no'}",
        f"- Backport ledger: {json.dumps(report.ledger) if report.ledger else 'none'}",
        "",
    ]
    for title, items in (("Blockers", report.blockers), ("Warnings", report.warnings)):
        lines.append(f"## {title}")
        lines.extend([f"- {i}" for i in items] or ["- none"])
        lines.append("")
    lines.append("## Production commits not present in the candidate")
    for c in report.missing_commits or []:
        lines.append(f"- `{c['commit']}` {c['subject']} ({', '.join(c['files_differing'])})")
    if not report.missing_commits:
        lines.append("- none")
    lines += ["", "## Required regression tests missing"]
    lines.extend([f"- {t}" for t in report.missing_tests] or ["- none"])
    lines += ["", "## Real-Mongo suites missing from the CI must-run step"]
    lines.extend([f"- {t}" for t in report.unwired_suites] or ["- none"])
    lines += ["", "## File differences from production", ""]
    if report.file_differences:
        lines += ["| Path | Kind | Classification |", "|---|---|---|"]
        lines += [f"| `{d['path']}` | {d['kind']} | {d['classification']} |" for d in report.file_differences]
    else:
        lines.append("None: the candidate tree equals production.")
    return "\n".join(lines) + "\n"


def evaluate(
    repo: Path,
    *,
    candidate: str,
    production: Optional[str],
    registry_path: str,
    mode: str,
    registry_file: Optional[str] = None,
) -> Report:
    # The registry is read from the candidate itself, so a candidate cannot pass
    # by carrying a weaker registry than the one it is compared against; use
    # --registry-file only to evaluate commits that predate the registry.
    registry_text = Path(registry_file).read_text(encoding="utf-8") if registry_file else show(repo, candidate, registry_path)
    if registry_text is None:
        raise RuntimeError(f"{registry_path} is missing from the candidate")
    registry = yaml.safe_load(registry_text) or {}
    tag = None
    if production is None:
        tag = latest_production_tag(repo, registry.get("production_tag_pattern", "prod-*"))
        if tag is None:
            raise RuntimeError("no production tag found; fetch tags (git fetch --tags) or pass --production")
        production = tag
    report = Report(
        mode=mode,
        candidate=git(repo, "rev-parse", f"{candidate}^{{commit}}"),
        production=git(repo, "rev-parse", f"{production}^{{commit}}"),
        production_tag=tag,
    )
    check_commits(repo, report, registry.get("intentional_differences") or [])
    check_required_tests(repo, report, registry.get("required_tests") or [])
    check_ledger(report, registry.get("backport_ledger") or [])
    decide(report)
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--candidate", default="HEAD")
    parser.add_argument("--production", help="override the production commit (default: newest prod-* tag)")
    parser.add_argument("--registry", default=DEFAULT_REGISTRY)
    parser.add_argument("--registry-file", help="read the registry from this file instead of the candidate")
    parser.add_argument("--mode", choices=["main", "release"], default="release")
    parser.add_argument("--json-out")
    parser.add_argument("--md-out")
    args = parser.parse_args(argv)
    try:
        report = evaluate(Path(args.repo), candidate=args.candidate, production=args.production,
                          registry_path=args.registry, mode=args.mode, registry_file=args.registry_file)
    except RuntimeError as exc:
        print(f"production parity: could not evaluate: {exc}", file=sys.stderr)
        return 2
    payload = {**report.__dict__, "status": report.status}
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(payload, indent=2), encoding="utf-8")
    markdown = to_markdown(report)
    if args.md_out:
        Path(args.md_out).write_text(markdown, encoding="utf-8")
    print(markdown)
    return 1 if report.blockers else 0


if __name__ == "__main__":
    raise SystemExit(main())

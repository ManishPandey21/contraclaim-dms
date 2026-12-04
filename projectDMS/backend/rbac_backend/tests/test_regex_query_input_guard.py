"""Every MongoDB ``$regex`` built from a variable must be escaped first.

User text reaching ``$regex`` unescaped is a pattern, not a search term: ``.*``
matches every row in scope, an unbalanced ``(`` is a server error, and nested
quantifiers can tie up the primary. This test walks every production module
and accepts a non-constant ``$regex`` value only when it is provably escaped:

* a call to ``literal_pattern`` / ``exact_pattern`` (utils/search_patterns.py)
  or ``re.escape``;
* an f-string, concatenation or ``str.join`` whose variable parts are such calls;
* a local name every assignment of which is one of the above.

A new search that builds ``{"$regex": user_text}`` fails here, by file and line.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Dict, List, Set

import pytest

from rbac_backend.utils.search_patterns import MAX_SEARCH_CHARS, exact_pattern, literal_pattern

ROOT = Path(__file__).resolve().parents[1]
SAFE_CALLS = {"literal_pattern", "exact_pattern", "escape", "term_pattern"}


def _call_name(node: ast.AST) -> str:
    func = node.func if isinstance(node, ast.Call) else None
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _assignments(fn: ast.AST) -> Dict[str, List[ast.AST]]:
    found: Dict[str, List[ast.AST]] = {}
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    found.setdefault(target.id, []).append(node.value)
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and isinstance(node.target, ast.Name) and node.value:
            found.setdefault(node.target.id, []).append(node.value)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "append"
            and isinstance(node.func.value, ast.Name)
            and node.args
        ):
            # A list built by appending: each appended element is one of its values.
            found.setdefault(f"{node.func.value.id}[]", []).append(node.args[0])
    return found


def _safe(node: ast.AST, names: Dict[str, List[ast.AST]], seen: Set[str]) -> bool:
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.Call):
        name = _call_name(node)
        if name in SAFE_CALLS:
            return True
        if name == "join" and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Constant):
            arg = node.args[0] if node.args else None
            if isinstance(arg, ast.Name):
                # "|".join(parts): every element appended to the list, and any
                # literal it started as, must be safe.
                elements = names.get(f"{arg.id}[]", [])
                starts = [v for v in names.get(arg.id, []) if not (isinstance(v, ast.List) and not v.elts)]
                return bool(elements) and all(_safe(v, names, seen) for v in elements + starts)
            inner = getattr(arg, "elt", arg)
            return inner is not None and _safe(inner, names, seen)
        return False
    if isinstance(node, ast.JoinedStr):
        return all(_safe(part.value, names, seen) for part in node.values if isinstance(part, ast.FormattedValue))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _safe(node.left, names, seen) and _safe(node.right, names, seen)
    if isinstance(node, ast.IfExp):
        return _safe(node.body, names, seen) and _safe(node.orelse, names, seen)
    if isinstance(node, ast.Name):
        if node.id in seen or node.id not in names:
            return False
        seen = seen | {node.id}
        return all(_safe(value, names, seen) for value in names[node.id])
    return False


def _violations() -> List[str]:
    problems: List[str] = []
    for path in sorted(ROOT.rglob("*.py")):
        if "tests" in path.relative_to(ROOT).parts:
            continue
        source = path.read_text(encoding="utf-8-sig", errors="ignore")
        if '"$regex"' not in source and "'$regex'" not in source:
            continue
        tree = ast.parse(source)
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            names = _assignments(fn)
            for node in ast.walk(fn):
                if not isinstance(node, ast.Dict):
                    continue
                for key, value in zip(node.keys, node.values):
                    if isinstance(key, ast.Constant) and key.value == "$regex" and not _safe(value, names, set()):
                        problems.append(f"{path.relative_to(ROOT)}:{node.lineno} {fn.name}: {ast.unparse(value)}")
    return sorted(set(problems))


def test_every_regex_query_escapes_its_input() -> None:
    assert _violations() == []


def test_the_guard_finds_regex_sites_at_all() -> None:
    # Guards the guard: if the walker stops finding sites, the test above checks nothing.
    count = sum(
        path.read_text(encoding="utf-8-sig", errors="ignore").count('"$regex"')
        for path in ROOT.rglob("*.py")
        if "tests" not in path.relative_to(ROOT).parts
    )
    assert count > 50


@pytest.mark.parametrize(
    "text",
    [".*", "(", "a{1,1000}{1,1000}", "(a+)+$", "^CTR/118$", "[", "\\", "Rs. 4,50,000 (approx.)"],
)
def test_metacharacters_are_matched_literally(text: str) -> None:
    pattern = literal_pattern(text)
    assert re.fullmatch(pattern, text)
    assert not re.fullmatch(pattern, "something else entirely")
    assert re.fullmatch(exact_pattern(text), text) and not re.search(exact_pattern(text), "x" + text)


def test_match_all_input_no_longer_matches_everything() -> None:
    assert re.search(literal_pattern(".*"), "CTR/2026/118") is None


def test_search_text_is_capped() -> None:
    assert len(literal_pattern("a" * 10_000)) == MAX_SEARCH_CHARS
    assert literal_pattern(None) == ""

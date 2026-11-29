"""Nothing the host does may put bytecode into a certified image.

The 2026-11-29 Letter Bench deploy found Python 3.13 ``.pyc`` files inside the
backend images. The host's nightly backup job runs ``scripts/backup_status.py``,
which imports ``rbac_backend`` straight from the release checkout, so the host
interpreter wrote ``__pycache__`` under ``backend/rbac_backend/``. The backend
``.dockerignore`` excluded ``__pycache__/`` and ``*.pyc`` only at the context
root, so those files were copied into every image, and release certification
correctly refused them. Then ``post_deploy_verify.sh`` wrote them again while
verifying.

Three independent guards, each tested here:
1. the backend build context excludes bytecode at any depth;
2. every host script that imports the app from the checkout disables bytecode
   before the import;
3. the release shell scripts export PYTHONDONTWRITEBYTECODE for every Python
   process they start.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[3]
SCRIPTS = PROJECT / "scripts"
RELEASE_SHELL_SCRIPTS = ["release_preflight.sh", "post_deploy_verify.sh", "pre_deploy_readiness.sh"]
IMPORTS_BACKEND = re.compile(r"^sys\.path\.insert\(0, .*backend.*\)$", re.MULTILINE)


def _release_manifest():
    spec = importlib.util.spec_from_file_location("release_manifest_hygiene", SCRIPTS / "release_manifest.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "path",
    [
        "rbac_backend/__pycache__/main.cpython-313.pyc",
        "rbac_backend/services/letter_drafting/__pycache__/bench.cpython-313.pyc",
        "rbac_backend/scripts/stray.pyc",
        "__pycache__/x.cpython-312.pyc",
        "rbac_backend/deep/a/b/c.pyo",
    ],
)
def test_the_backend_build_context_excludes_bytecode_at_any_depth(path: str) -> None:
    rm = _release_manifest()
    patterns = rm._dockerignore_patterns(PROJECT, "backend")
    assert patterns is not None, "backend/.dockerignore uses a negation the certification check cannot model"
    assert rm._excluded(path, patterns), f"{path} would be copied into the image"


def test_the_backend_build_context_still_ships_source() -> None:
    rm = _release_manifest()
    patterns = rm._dockerignore_patterns(PROJECT, "backend")
    assert not rm._excluded("rbac_backend/services/letter_drafting/bench.py", patterns)


def _scripts_importing_backend():
    return sorted(p for p in SCRIPTS.glob("*.py") if IMPORTS_BACKEND.search(p.read_text(encoding="utf-8")))


def test_there_are_host_scripts_that_import_the_backend() -> None:
    # Guards the guard: if the pattern stops matching, the next test checks nothing.
    assert len(_scripts_importing_backend()) >= 5


@pytest.mark.parametrize("script", _scripts_importing_backend(), ids=lambda p: p.name)
def test_host_scripts_disable_bytecode_before_importing_the_backend(script: Path) -> None:
    text = script.read_text(encoding="utf-8")
    insert = IMPORTS_BACKEND.search(text)
    guard = text.find("sys.dont_write_bytecode = True")
    assert guard != -1 and guard < insert.start(), (
        f"{script.name} imports rbac_backend from the checkout without sys.dont_write_bytecode = True first"
    )


@pytest.mark.parametrize("name", RELEASE_SHELL_SCRIPTS)
def test_release_scripts_never_write_bytecode(name: str) -> None:
    code = [line for line in (SCRIPTS / name).read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#")]
    guard = next((i for i, line in enumerate(code) if line.strip() == "export PYTHONDONTWRITEBYTECODE=1"), None)
    first_python = next(
        (
            i
            for i, line in enumerate(code)
            if "PYTHONDONTWRITEBYTECODE" not in line and re.search(r"python", line, re.IGNORECASE)
        ),
        len(code),
    )
    assert guard is not None and guard < first_python, (
        f"{name} must export PYTHONDONTWRITEBYTECODE=1 before it starts any Python"
    )

"""The daily antivirus freshness monitor and the reader of its record.

Found on 2026-12-19: production's freshness gate ran only inside a deployment,
and no scheduled job would have reported a signature updater that had stopped.
`scripts/clamav_daily_freshness.sh` runs the gate's own checker once a day and
leaves a record; `scripts/clamav_monitor_status.py` reads it. These tests prove

* the monitor records OK, WARN and FAIL as the checker's exit code says, and
  records a checker that could not run as a failure, never as nothing;
* it runs exactly the deployed checker, inside the backend container, with no
  compose verb that could change a service;
* a missing, unreadable or old record is a FAIL: a monitor that stopped must
  not read as "nothing to report".
"""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
MONITOR = REPO_ROOT / "scripts" / "clamav_daily_freshness.sh"
READER = REPO_ROOT / "scripts" / "clamav_monitor_status.py"
CHECKER = REPO_ROOT / "scripts" / "check_clamav_signature_freshness.py"
READINESS = REPO_ROOT / "scripts" / "pre_deploy_readiness.sh"
NOW = datetime(2026, 12, 19, 9, 0, 0, tzinfo=timezone.utc)


def _working_bash() -> str | None:
    for candidate in (shutil.which("bash"), r"C:\Program Files\Git\bin\bash.exe"):
        if not candidate:
            continue
        try:
            if subprocess.run([candidate, "-c", "exit 0"], capture_output=True, timeout=30).returncode == 0:
                return candidate
        except (OSError, subprocess.TimeoutExpired):
            continue
    return None


BASH = _working_bash()
needs_bash = pytest.mark.skipif(BASH is None, reason="no working bash")


def _posix(path: Path | str) -> str:
    return str(path).replace("\\", "/")


@pytest.fixture(scope="module")
def reader():
    spec = importlib.util.spec_from_file_location("clamav_monitor_status", READER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_monitor(tmp_path: Path, stub_body: str, monitor_dir: Path | None = None) -> subprocess.CompletedProcess:
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir(exist_ok=True)
    stub = stub_dir / "docker"
    stub.write_bytes(("#!/usr/bin/env bash\n" + stub_body).encode())
    stub.chmod(0o755)
    logger = stub_dir / "logger"
    logger.write_bytes(f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{_posix(tmp_path / "syslog.txt")}"\n'.encode())
    logger.chmod(0o755)
    script = f"""
STUB_DIR='{_posix(stub_dir)}'
if command -v cygpath >/dev/null 2>&1; then STUB_DIR=$(cygpath -u "$STUB_DIR"); fi
export PATH="$STUB_DIR:$PATH"
export ROOT_DIR="{_posix(REPO_ROOT)}" ENV_FILE="{_posix(tmp_path / '.env')}"
export COMPOSE_FILES="-f docker-compose.prod.yml -f docker-compose.mongo-replicaset.yml"
export CLAMAV_MONITOR_DIR="{_posix(monitor_dir or tmp_path / 'state')}"
bash "{_posix(MONITOR)}"
"""
    return subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=120, cwd=tmp_path)


def _record(tmp_path: Path) -> dict[str, str]:
    lines = (tmp_path / "state" / "clamav-freshness.record").read_text().splitlines()
    return dict(line.split("=", 1) for line in lines)


@needs_bash
@pytest.mark.parametrize("rc,status", [(0, "OK"), (3, "WARN"), (1, "FAIL"), (2, "FAIL"), (126, "FAIL"), (127, "FAIL")])
def test_the_record_says_what_the_checker_said(tmp_path: Path, rc: int, status: str) -> None:
    marker = tmp_path / "stub-ran"
    result = _run_monitor(
        tmp_path, f"touch '{_posix(marker)}'\ncat >/dev/null\necho 'CLAMAV_READINESS={status} scope=full age_hours=2.50'\nexit {rc}\n"
    )
    assert marker.exists(), result.stdout + result.stderr
    assert result.returncode == rc, result.stdout + result.stderr
    record = _record(tmp_path)
    assert record["status"] == status and record["exit_code"] == str(rc)
    assert record["summary"] == f"CLAMAV_READINESS={status} scope=full age_hours=2.50"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", record["checked_at"])
    assert f"CLAMAV_MONITOR={status} exit={rc}" in result.stdout
    syslog = tmp_path / "syslog.txt"
    if status == "OK":
        assert not syslog.exists(), "an OK run must not write to syslog"
    else:
        assert f"antivirus freshness {status}" in syslog.read_text()


@needs_bash
def test_a_checker_that_could_not_run_is_recorded_as_a_failure(tmp_path: Path) -> None:
    result = _run_monitor(tmp_path, "cat >/dev/null\necho 'service \"backend\" is not running' >&2\nexit 1\n")
    assert result.returncode == 1
    record = _record(tmp_path)
    assert record["status"] == "FAIL"
    assert record["summary"].startswith("no verdict:") and "is not running" in record["summary"]


@needs_bash
def test_it_runs_the_deployed_checker_in_the_backend_and_changes_no_service(tmp_path: Path) -> None:
    args_file, stdin_file = tmp_path / "args.txt", tmp_path / "stdin.py"
    stub = f'printf "%s\\n" "$@" > "{_posix(args_file)}"\ncat > "{_posix(stdin_file)}"\necho CLAMAV_READINESS=OK\nexit 0\n'
    result = _run_monitor(tmp_path, stub)
    assert result.returncode == 0, result.stdout + result.stderr
    args = args_file.read_text().split()
    joined = " ".join(args)
    assert re.search(
        r"^compose --env-file \S+ -f docker-compose\.prod\.yml -f docker-compose\.mongo-replicaset\.yml exec -T backend python -$",
        joined,
    ), joined
    for verb in ("up", "restart", "down", "build", "run", "stop", "rm"):
        assert verb not in args
    # The full check, never a partial one that cannot claim readiness.
    for partial in ("--no-scan", "--version-text", "--now", "--allow-simulated-clock"):
        assert partial not in args
    assert stdin_file.read_bytes() == CHECKER.read_bytes()


@needs_bash
def test_an_ok_that_left_no_record_is_not_a_success(tmp_path: Path) -> None:
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("a file where the record directory should be")
    result = _run_monitor(tmp_path, "cat >/dev/null\necho CLAMAV_READINESS=OK\nexit 0\n", monitor_dir=blocked)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "CLAMAV_MONITOR=FAIL could not write" in result.stdout


# --------------------------------------------------------------------------- #
# The reader
# --------------------------------------------------------------------------- #


def _write(path: Path, *, checked_at: datetime, exit_code: int, status: str, summary: str = "CLAMAV_READINESS=X") -> Path:
    path.write_text(
        f"checked_at={checked_at.strftime('%Y-%m-%dT%H:%M:%SZ')}\nexit_code={exit_code}\nstatus={status}\nsummary={summary}\n"
    )
    return path


@pytest.mark.parametrize(
    "hours_ago,exit_code,status,expected",
    [
        (0.5, 0, "OK", 0),
        (25.9, 0, "OK", 0),
        (26.1, 0, "OK", 1),  # the monitor itself has stopped
        (200.0, 0, "OK", 1),
        (0.5, 3, "WARN", 3),
        (0.5, 1, "FAIL", 1),
        (0.5, 127, "FAIL", 1),
        (0.5, 0, "FAIL", 1),  # a record that disagrees with itself is not a pass
        (0.5, 1, "OK", 1),
        (-2.0, 0, "OK", 1),  # dated in the future: a clock fault, not freshness
    ],
)
def test_the_reader_verdicts(reader, tmp_path: Path, hours_ago: float, exit_code: int, status: str, expected: int) -> None:
    record = _write(tmp_path / "r", checked_at=NOW - timedelta(hours=hours_ago), exit_code=exit_code, status=status)
    code, message = reader.evaluate(record, now=NOW, max_age_hours=26)
    assert code == expected, message
    assert message.split()[0] == {0: "OK", 3: "WARN", 1: "FAIL"}[expected]


def test_no_record_is_a_failure_that_says_the_monitor_never_ran(reader, tmp_path: Path) -> None:
    code, message = reader.evaluate(tmp_path / "absent", now=NOW, max_age_hours=26)
    assert code == 1 and "never run" in message


@pytest.mark.parametrize(
    "content",
    ["", "garbage", "checked_at=2026-12-19T08:30:00Z\nstatus=OK\n", "checked_at=yesterday\nexit_code=0\nstatus=OK\nsummary=x\n",
     "checked_at=2026-12-19T08:30:00Z\nexit_code=zero\nstatus=OK\nsummary=x\n"],
)
def test_an_unreadable_record_is_a_failure(reader, tmp_path: Path, content: str) -> None:
    record = tmp_path / "r"
    record.write_text(content)
    code, message = reader.evaluate(record, now=NOW, max_age_hours=26)
    assert code == 1 and "unreadable record" in message


def test_the_reader_cli_prints_one_verdict_line_and_refuses_a_bad_age(tmp_path: Path) -> None:
    import sys

    missing = subprocess.run(
        [sys.executable, str(READER), "--record", str(tmp_path / "absent")], capture_output=True, text=True, timeout=60
    )
    assert missing.returncode == 1 and missing.stdout.startswith("CLAMAV_MONITOR=FAIL")
    bad = subprocess.run(
        [sys.executable, str(READER), "--record", str(tmp_path / "absent"), "--max-age-hours", "0"],
        capture_output=True, text=True, timeout=60,
    )
    assert bad.returncode == 2


def test_pre_deploy_readiness_reports_the_monitor_and_never_passes_it_unread() -> None:
    source = READINESS.read_text()
    assert "scripts/clamav_monitor_status.py" in source
    start = source.index("# The daily antivirus freshness monitor")
    block = source[start : source.index('if [[ -f "$ROOT_DIR/docs/OPERATIONS.md"', start)]
    calls = [line.strip().split()[0] for line in block.splitlines() if line.strip().startswith(("pass ", "warn ", "fail "))]
    # Only exit 0 is a pass; no interpreter and every other exit code are said.
    assert 'if [[ "$clamav_monitor_rc" -eq 0 ]]; then' in block
    assert calls == ["warn", "pass", "warn"], calls

"""The email health wrapper: when it alerts, when it stays quiet, when it pings.

Runs the real script with docker, curl and logger replaced by stubs on PATH.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "ops" / "monitoring" / "contraclaim-email-health.sh"
pytestmark = pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="needs a POSIX host")


class Host:
    def __init__(self, root: Path) -> None:
        self.state, self.sent, bin_dir = root / "state", root / "sent", root / "bin"
        self.state.mkdir()
        bin_dir.mkdir()
        stubs = {
            "docker": 'case "$1" in logs) exit 0 ;; esac\n[ -n "$REPORT" ] && echo "$REPORT"\nexit "$RC"',
            "curl": f'[ -n "$CURL_FAILS" ] && exit 22\necho "${{@: -1}} $*" >> {self.sent}',
            "logger": "exit 0",
        }
        for name, body in stubs.items():
            (bin_dir / name).write_text(f"#!/usr/bin/env bash\n{body}\n")
            (bin_dir / name).chmod(0o755)
        self.env = {
            **os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "STATE_DIRECTORY": str(self.state),
            "ALERT_WEBHOOK_URL": "http://alert.test", "HEARTBEAT_URL": "http://beat.test", "CURL_FAILS": "",
        }

    def run(self, rc: int, report: str = "{}", **env: str) -> list[str]:
        """What this run sent: the alert text's kind, and ``beat`` for a heartbeat."""
        self.sent.write_text("")
        subprocess.run(["bash", str(SCRIPT)], env={**self.env, "RC": str(rc), "REPORT": report, **env}, check=True)
        text = self.sent.read_text()
        found = [word for word in ("recovered", ": failing", ": attention", ": check_error") if word in text]
        return [word.strip(": ") for word in found] + (["beat"] if "http://beat.test" in text else [])

    def an_hour_passes(self) -> None:
        old = time.time() - 3700
        os.utime(self.state / "last_alert", (old, old))


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


def test_it_alerts_once_then_hourly_then_recovers_once(host: Host) -> None:
    assert host.run(0) == ["beat"]
    assert host.run(1) == ["failing", "beat"]
    assert host.run(1) == ["beat"]
    host.an_hour_passes()
    assert host.run(1) == ["failing", "beat"]
    assert host.run(0) == ["recovered", "beat"]
    assert host.run(0) == ["beat"]


def test_a_state_that_flips_does_not_alert_on_every_run(host: Host) -> None:
    runs = [host.run(rc) for rc in (2, 1, 2, 1, 0, 1, 0, 2)]
    assert runs == [["attention", "beat"], ["failing", "beat"], ["beat"], ["beat"], ["recovered", "beat"],
                    ["beat"], ["beat"], ["beat"]]


def test_an_undelivered_alert_or_recovery_is_sent_again(host: Host) -> None:
    assert host.run(1, CURL_FAILS="1") == []
    assert host.run(1) == ["failing", "beat"]
    assert host.run(0, CURL_FAILS="1") == []
    assert host.run(0) == ["recovered", "beat"]


@pytest.mark.parametrize("rc", [1, 124])
def test_a_check_that_did_not_run_is_reported_as_such_and_sends_no_heartbeat(host: Host, rc: int) -> None:
    assert host.run(rc, report="") == ["check_error"]


def test_systemd_can_execute_it() -> None:
    assert os.access(SCRIPT, os.X_OK)

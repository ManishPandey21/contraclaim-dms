#!/usr/bin/env python3
"""Read the record left by scripts/clamav_daily_freshness.sh.

The daily monitor exists so that a stopped signature updater is noticed
between deployments. A monitor that has itself stopped must not read as
"nothing to report", so the record's age is part of the verdict: no record, an
unreadable one, or one older than the allowed age is a FAIL, whatever it says.

Stdlib only. Exit codes follow check_clamav_signature_freshness.py:
    0  OK    the monitor ran within the allowed age and recorded OK
    3  WARN  it ran in time and recorded a warning (signatures past the
             warning threshold, within the maximum)
    1  FAIL  no record, unreadable record, record too old, a record from the
             future, or a recorded failure
    2        invalid invocation
"""

from __future__ import annotations

import argparse
import math
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_WARN = 0, 1, 2, 3
DEFAULT_RECORD = "/var/log/contraclaim/clamav-freshness.record"
#: The monitor runs daily; two hours of slack for a late cron.
DEFAULT_MAX_AGE_HOURS = 26.0
FUTURE_SKEW_HOURS = 1.0
_REQUIRED = ("checked_at", "exit_code", "status", "summary")


def read_record(path: Path) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            fields[key.strip()] = value.strip()
    missing = [key for key in _REQUIRED if key not in fields]
    if missing:
        raise ValueError(f"record lacks {', '.join(missing)}")
    return fields


def evaluate(path: Path, *, now: datetime, max_age_hours: float) -> tuple[int, str]:
    if not path.is_file():
        return EXIT_FAIL, f"FAIL no record at {path}: the daily monitor has never run here"
    try:
        fields = read_record(path)
        checked_at = datetime.strptime(fields["checked_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        recorded_exit = int(fields["exit_code"])
    except (OSError, ValueError) as exc:
        return EXIT_FAIL, f"FAIL unreadable record at {path}: {exc}"
    age_hours = (now - checked_at).total_seconds() / 3600
    told = f"last run {fields['checked_at']} ({age_hours:.1f} h ago): {fields['summary']}"
    if age_hours < -FUTURE_SKEW_HOURS:
        return EXIT_FAIL, f"FAIL record is dated in the future; {told}"
    if age_hours > max_age_hours:
        return EXIT_FAIL, f"FAIL the daily monitor has not run for more than {max_age_hours:g} h; {told}"
    if recorded_exit == EXIT_OK and fields["status"] == "OK":
        return EXIT_OK, f"OK {told}"
    if recorded_exit == EXIT_WARN and fields["status"] == "WARN":
        return EXIT_WARN, f"WARN {told}"
    return EXIT_FAIL, f"FAIL recorded exit {recorded_exit}; {told}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--record", default=os.environ.get("CLAMAV_MONITOR_RECORD") or DEFAULT_RECORD)
    parser.add_argument("--max-age-hours", type=float, default=DEFAULT_MAX_AGE_HOURS)
    args = parser.parse_args(argv)
    if not math.isfinite(args.max_age_hours) or args.max_age_hours <= 0:
        print("CLAMAV_MONITOR=FAIL invalid --max-age-hours")
        return EXIT_USAGE
    code, message = evaluate(Path(args.record), now=datetime.now(timezone.utc), max_age_hours=args.max_age_hours)
    print(f"CLAMAV_MONITOR={message}")
    return code


if __name__ == "__main__":
    sys.exit(main())

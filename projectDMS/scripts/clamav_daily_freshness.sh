#!/usr/bin/env bash
# Daily antivirus freshness monitor, for host cron.
#
# post_deploy_verify.sh asks what clamd scans with, but only when someone
# deploys. Between deployments nothing asked: on 2026-12-19 production had no
# scheduled job that would have reported a freshclam that had stopped, and the
# container healthcheck covers clamd answering, not the updater. This runs the
# same checker (scripts/check_clamav_signature_freshness.py, full run, inside
# the backend container - the network path uploads take) once a day and leaves
# a record that scripts/clamav_monitor_status.py and pre_deploy_readiness.sh
# read, so the monitor's own silence is visible too.
#
# Read-only towards the application: VERSION and two INSTREAM scans of
# in-memory bytes. It writes only its record, its log line and, on a result
# other than OK, one syslog line (tag contraclaim-clamav).
#
# Exit code is the checker's: 0 OK, 3 WARN, anything else FAIL - including
# "compose could not exec". A check that could not run is recorded as a
# failure, never as a pass and never as nothing.
#
# Cron (after the day's set normally arrives, 07:57 UTC):
#   30 8 * * * cd /opt/contraclaim-dms/projectDMS && COMPOSE_FILES="-f docker-compose.prod.yml -f docker-compose.mongo-replicaset.yml" ./scripts/clamav_daily_freshness.sh >> /var/log/contraclaim/clamav-freshness.log 2>&1
set -uo pipefail

ROOT_DIR=${ROOT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}
ENV_FILE=${ENV_FILE:-"$ROOT_DIR/.env"}
COMPOSE_FILES=${COMPOSE_FILES:-"-f docker-compose.prod.yml"}
# Beside the backup logs: on the production host that folder exists and belongs
# to the user the backup cron runs as, so the monitor needs no root.
CLAMAV_MONITOR_DIR=${CLAMAV_MONITOR_DIR:-/var/log/contraclaim}
RECORD="$CLAMAV_MONITOR_DIR/clamav-freshness.record"

cd "$ROOT_DIR" || exit 1

# shellcheck disable=SC2086  # COMPOSE_FILES is a list of -f arguments
out=$(docker compose --env-file "$ENV_FILE" $COMPOSE_FILES exec -T backend \
  python - <"$ROOT_DIR/scripts/check_clamav_signature_freshness.py" 2>&1) && rc=0 || rc=$?

summary=$(grep -E '^CLAMAV_(READINESS|FRESHNESS)=' <<<"$out" | tail -n 1 || true)
if [[ -z "$summary" ]]; then
  # No verdict line: the checker did not run. Keep what was said, on one line.
  summary="no verdict: $(tail -n 3 <<<"$out" | tr '\n' ' ' | tr -s ' ' | cut -c1-300)"
fi
case "$rc" in
  0) status=OK ;;
  3) status=WARN ;;
  *) status=FAIL ;;
esac
checked_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)

# Written whole or not at all: a reader must never see half a record.
record_written=true
if mkdir -p "$CLAMAV_MONITOR_DIR" 2>/dev/null && tmp=$(mktemp "$CLAMAV_MONITOR_DIR/.clamav-freshness.XXXXXX" 2>/dev/null); then
  {
    printf 'checked_at=%s\n' "$checked_at"
    printf 'exit_code=%s\n' "$rc"
    printf 'status=%s\n' "$status"
    printf 'summary=%s\n' "$(tr -d '\r\n' <<<"$summary")"
  } >"$tmp" && mv -f "$tmp" "$RECORD" || record_written=false
else
  record_written=false
fi

printf '%s CLAMAV_MONITOR=%s exit=%s %s\n' "$checked_at" "$status" "$rc" "$summary"
if [[ "$status" != OK ]] && command -v logger >/dev/null 2>&1; then
  logger -t contraclaim-clamav -p daemon.err "antivirus freshness $status (exit $rc): $summary" || true
fi
if [[ "$record_written" != true ]]; then
  printf '%s CLAMAV_MONITOR=FAIL could not write %s\n' "$checked_at" "$RECORD"
  # An OK that left no record would read tomorrow as a monitor that stopped.
  [[ "$rc" -eq 0 ]] && exit 1
fi
exit "$rc"

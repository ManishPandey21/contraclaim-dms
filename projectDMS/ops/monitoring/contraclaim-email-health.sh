#!/usr/bin/env bash
# Not installed by any deploy: installing it is an operator step (docs/runbooks/SMTP_ASSIGNMENT_ALERTS.md).
# Runs every 15 minutes from contraclaim-email-health.timer.
# Alerts through a channel that does not depend on SMTP (ALERT_WEBHOOK_URL, e.g. a
# Slack/Teams/ntfy webhook) and pings a dead-man check (HEARTBEAT_URL, e.g. an
# external uptime service) only when the check itself ran, so a dead host or a
# broken timer also alerts. URLs live in /etc/contraclaim/email-health.env (0600, root).
set -uo pipefail
cd "$(dirname "$0")/../.." || exit 1
DC="docker compose --env-file .env -f docker-compose.prod.yml -f docker-compose.mongo-replicaset.yml"
# systemd creates it (StateDirectory=) and names it here.
STATE=${STATE_DIRECTORY:-/var/lib/contraclaim-email-health}

report=$(timeout 120 $DC exec -T backend python -m rbac_backend.scripts.email_health_check --window-hours 24 2>/dev/null)
rc=$?
# Stale leases are in the check; scanner errors come from the backend log.
scanner_errors=$(docker logs --since 15m contraclaim-backend-1 2>&1 | grep -cE "Assignment alert (scan failed|record skipped)")
status=ok
[ "$rc" = 1 ] && status=failing
[ "$rc" = 2 ] && status=attention
# The check always prints a report; without one it did not run (backend down, timeout, crash).
if [ "$rc" -gt 2 ] || [ -z "$report" ]; then status=check_error; fi
[ "$scanner_errors" -gt 0 ] && [ "$status" != check_error ] && status=failing

summary="contraclaim email health: $status (check exit $rc, scanner errors 15m: $scanner_errors)"
[ "$status" = check_error ] && summary="$summary - the check itself failed or timed out (exit $rc)"

# ALERT_FORMAT: slack (JSON {"text": ...}; Slack, Mattermost, Rocket.Chat and
# most chat webhooks) or text (plain body; ntfy). URLs are never printed.
send_alert() {
  local body="$1"
  case "${ALERT_FORMAT:-slack}" in
    text) curl -fsS -m 10 -H 'Content-Type: text/plain' --data-binary "$body" "$ALERT_WEBHOOK_URL" >/dev/null ;;
    *)    curl -fsS -m 10 -H 'Content-Type: application/json'             -d "$(python3 -c 'import json,sys; print(json.dumps({"text": sys.argv[1]}))' "$body")"             "$ALERT_WEBHOOK_URL" >/dev/null ;;
  esac
}

severity() { case "$1" in ok) echo 0 ;; attention) echo 1 ;; *) echo 2 ;; esac; }

# One alert, then at most hourly while it lasts. Within the hour only something
# worse alerts again, so a state that flips back and forth cannot alert on every run.
last=$(cat "$STATE/last_alert" 2>/dev/null || echo ok)
[ -z "$(find "$STATE/last_alert" -mmin -60 2>/dev/null)" ] && last=ok
if [ "$(severity "$status")" -gt "$(severity "$last")" ]; then
  # Recorded only once delivered: a failed alert is tried again on the next run.
  send_alert "$summary
$(printf '%s' "$report" | head -c 1500)" && echo "$status" > "$STATE/last_alert" && touch "$STATE/open"
fi
if [ "$status" = ok ] && [ -e "$STATE/open" ]; then
  send_alert "contraclaim email health recovered" && rm -f "$STATE/open"
fi
[ -n "${HEARTBEAT_URL:-}" ] && [ "$status" != check_error ] && curl -fsS -m 10 "$HEARTBEAT_URL" >/dev/null
logger -t contraclaim-email-health "$summary"
exit 0

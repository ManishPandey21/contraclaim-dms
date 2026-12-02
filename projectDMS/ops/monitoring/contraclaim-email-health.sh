#!/usr/bin/env bash
# Not installed by any deploy: installing it is an operator step (docs/runbooks/SMTP_ASSIGNMENT_ALERTS.md).
# Runs every 15 minutes from contraclaim-email-health.timer.
# Alerts through a channel that does not depend on SMTP (ALERT_WEBHOOK_URL, e.g. a
# Slack/Teams/ntfy webhook) and pings a dead-man check (HEARTBEAT_URL, e.g. an
# external uptime service) only when the check itself ran, so a dead host or a
# broken timer also alerts. URLs live in /etc/contraclaim/email-health.env (0600, root).
set -uo pipefail
cd /opt/contraclaim-dms/projectDMS
DC="docker compose --env-file .env -f docker-compose.prod.yml -f docker-compose.mongo-replicaset.yml"
STATE=/var/lib/contraclaim-email-health; mkdir -p "$STATE"

report=$(timeout 120 $DC exec -T backend python -m rbac_backend.scripts.email_health_check --window-hours 24 2>/dev/null)
rc=$?
# Stale leases are in the check; scanner errors come from the backend log.
scanner_errors=$(docker logs --since 15m contraclaim-backend-1 2>&1 | grep -cE "Assignment alert (scan failed|record skipped)")
status=ok
[ "$rc" = 1 ] && status=failing
[ "$rc" = 2 ] && status=attention
[ "$rc" -gt 2 ] && status=check_error
[ "$scanner_errors" -gt 0 ] && status=failing

summary="contraclaim email health: $status (check exit $rc, scanner errors 15m: $scanner_errors)"
prev=$(cat "$STATE/last_status" 2>/dev/null || echo ok)
# Alert on change of state, and repeat a failing state hourly, not every run.
if [ "$status" != ok ] && { [ "$status" != "$prev" ] || [ -z "$(find "$STATE/last_alert" -mmin -60 2>/dev/null)" ]; }; then
  curl -fsS -m 10 -H 'Content-Type: application/json' \
    -d "$(python3 -c 'import json,sys; print(json.dumps({"text": sys.argv[1] + "\n" + sys.argv[2][:1500]}))' "$summary" "$report")" \
    "$ALERT_WEBHOOK_URL" >/dev/null && touch "$STATE/last_alert"
fi
if [ "$status" = ok ] && [ "$prev" != ok ]; then
  curl -fsS -m 10 -H 'Content-Type: application/json' -d "{\"text\": \"contraclaim email health recovered\"}" "$ALERT_WEBHOOK_URL" >/dev/null
fi
echo "$status" > "$STATE/last_status"
[ -n "${HEARTBEAT_URL:-}" ] && curl -fsS -m 10 "$HEARTBEAT_URL" >/dev/null
logger -t contraclaim-email-health "$summary"
exit 0

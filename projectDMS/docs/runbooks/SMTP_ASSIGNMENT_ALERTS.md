# Outbound email and assignment alerts: operations runbook

Covers SMTP delivery (`services/smtp_settings_service.py`), the shared circuit
breaker (`services/smtp_circuit.py`) and assignment alerts
(`services/assignment_alerts.py`). Alert rules:
`config/monitoring/email-delivery-alerts.yml`.

## How it works

| Piece | Behaviour |
| --- | --- |
| Configuration | The `env` source (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM_EMAIL`), unless an organisation or project has its own row in `smtp_settings`. Encryption defaults to STARTTLS. Containers read `.env` **only when they are created**: editing `.env` changes nothing until the services are recreated |
| Delivery result | `sent`, `transient_failure`, `authentication_failure`, `permanent_failure`, `circuit_open`, `configuration_unavailable`. A failed QUIT after the server accepted the message is still `sent` |
| Circuit breaker | Shared by every process (MongoDB `smtp_circuit_breakers`). After 3 consecutive connection or authentication failures for one server and credential, no process connects for 15 minutes. After that, one process probes; success closes the circuit and failure re-opens it. A changed credential is a new circuit. The settings "test connection" routes bypass it (step-up auth, 5 per user per 10 minutes) |
| Assignment alerts | Drafter, reviewer and overdue alerts. Selection, lease and outcome are MongoDB compare-and-set writes, so several scanners can run at once. Circuit-open, configuration and authentication failures **defer** an alert (2 minutes) without spending its attempts. Transient failures back off 1, 2, 4 ... minutes (at most 6 hours), and the alert is `exhausted` after 8. A rejected recipient is `permanent_failure`. An alert never attempted whose record is older than 72 hours is `expired` instead of sent. Each pass sends at most 20 |
| Delivery guarantee | At least once. If the server accepts a message and the process dies before recording it, the 5-minute lease expires and the alert is sent again. SMTP offers no idempotency key, so this duplicate cannot be prevented, only bounded |

Alert state is stored on the record as `{drafter,reviewer,overdue}_alert_*`
(`for`, `state`, `failures`, `retry_at`, `first_seen_at`, `last_result`,
`lease_token`, `lease_until`, `requeued_at`, `requeued_by`). A success removes
it.

## Checks

```bash
DC="docker compose --env-file .env -f docker-compose.prod.yml -f docker-compose.mongo-replicaset.yml"
$DC exec -T backend python -m rbac_backend.scripts.email_health_check          # exit 0 ok, 1 failing, 2 attention
$DC exec -T backend python -m rbac_backend.scripts.assignment_alert_recovery inventory
```

Production has no metrics scraper. Until it has one, run `email_health_check`
from cron or an uptime monitor. It reads MongoDB, so it covers the contract
worker, whose counters `/metrics` cannot see.

## SMTP authentication failing

1. Confirm `.env` parses: `$DC config --quiet` must exit 0. A malformed line
   makes every `up` fail.
2. Compare the running containers with `.env` (key names and same/different
   only; never print values). If they differ, the services need recreating.
3. Replace the credential in `.env` (for Gmail: 2-Step Verification on, a new
   app password for the same address as `SMTP_USERNAME` and `SMTP_FROM_EMAIL`).
4. Recreate the services that send: `$DC up -d --no-deps --no-build backend contract-worker`.
5. Send one message through `POST /api/notification-test/email` as yourself.
   `email_health_check` turns `ok` after the next delivered notification.

Deferred assignment alerts resume on their own once delivery works. Nothing
historical is resent.

## Email delivery stalled

Same as above, plus `transient_failure` (network or provider outage). Check
`contractdms_email_deliveries_total` by result, then the backend and
contract-worker logs (`SMTP send failed ... stage=... result=...`).

## Backlog

`oldest_pending_age_seconds` above 2 hours means an alert keeps being deferred
or retried. Find the reason in `inventory` (`last_result`).

## Held alerts

`exhausted`, `permanent_failure` and `expired` alerts wait for a decision. They
are never resent automatically. To requeue (at most 20 per run; dry run unless `--apply`):

```bash
$DC exec -T backend python -m rbac_backend.scripts.assignment_alert_recovery requeue \
  --kind drafter --id <record id> --actor-email <Super Admin email> --reason "<why>"     # review
$DC exec -T backend python -m rbac_backend.scripts.assignment_alert_recovery requeue \
  --kind drafter --id <record id> --actor-email <Super Admin email> --reason "<why>" --apply
```

A requeue is refused unless the record still needs the alert (letter not issued,
completed, archived or cancelled; assignment still `assigned` and not notified),
the alert is held for the current assignee, and that user is active with an email
address. Each requeue writes an `assignment_alert.requeue` audit event. Requeued
alerts are spaced 30 seconds apart.

Failed **notification** emails (`notification_delivery_logs`) are single-attempt
and are not requeued. Their in-app notifications exist, and key-date reminders
recur daily.

## Scanner stopped

Only processes with `START_BACKGROUND_SERVICES=true` run the scanner (in
production, `backend`). Check that container's health and logs for
`Assignment alert scan failed`.

## Scheduled monitoring (issue #129)

Production has no metrics scraper, so outages are detected by
`ops/monitoring/contraclaim-email-health.sh` on a systemd timer, every 15
minutes. It runs `email_health_check` inside the backend container, which
reports failing notification email, open SMTP circuits, owed or held
assignment alerts and stale leases. It also counts `Assignment alert scan
failed` / `record skipped` lines in the last 15 minutes of backend logs.

Alerts never use email: the script posts to `ALERT_WEBHOOK_URL` (Slack, Teams
or ntfy) when the state changes, repeats hourly while failing, and pings
`HEARTBEAT_URL` (an external dead-man check) after every run. A dead host or
a stopped timer is noticed by the missing heartbeat.

Cost: one short process every 15 minutes, capped at 20% CPU and 256 MB; a
handful of indexed counts and one aggregate over `notification_delivery_logs`.

What it reports:

| Signal | Source | Level |
|---|---|---|
| SMTP authentication failures (any, in 24 h) | `notification_delivery_logs.error_code` | failing |
| Delivery failures with no success in 24 h | delivery logs | failing |
| More than 20% of notification emails failed | delivery logs | attention |
| Open SMTP circuit | `smtp_circuit_breakers` | failing |
| Held alerts (exhausted, permanent failure, expired) | alert state on records | attention |
| More than 50 alerts pending, per kind | alert state on records | attention |
| Alert owed for more than 2 h | `*_alert_first_seen_at` | failing |
| Lease expired and not reclaimed (more than 2 lease periods) | `*_alert_lease_until` | failing |
| Scanner errors in the last 15 min | backend log | failing |
| The check itself failed or timed out (120 s) | wrapper exit code | alert (`check_error`) |
| Host down, Docker down or timer stopped | missing heartbeat | alert at the heartbeat service |

The wrapper alerts on a change of state, repeats at most hourly while the state
lasts, and sends a recovery message when the state returns to `ok`.

Measured on production (2026-12-02, read-only): one run takes 3.1 s and 46 MB
on the client side; backend CPU stays below 1%. Every 15 minutes is ample. Once
it has run for a week, 5 minutes is reasonable if faster detection is wanted.

**Alert destinations** (`ALERT_WEBHOOK_URL`, `ALERT_FORMAT`), all independent of
the mail system:

| Option | `ALERT_FORMAT` | Notes |
|---|---|---|
| Slack incoming webhook | `slack` | One channel per webhook |
| Mattermost or Rocket.Chat incoming webhook | `slack` | Self-hosted |
| ntfy (ntfy.sh topic or self-hosted) | `text` | Phone push; use a long random topic or an access token |
| Telegram bot | needs a small adapter | Not supported as is |

Heartbeat (`HEARTBEAT_URL`): any dead-man service that alerts when a ping is
late, for example healthchecks.io, Better Stack heartbeats, Cronitor or Uptime
Kuma (self-hosted). Set its period to 15 minutes with a 10-minute grace.

**Privileges and secrets.** The service runs as `ubuntu`, because it needs
`docker compose exec`. Membership of the `docker` group is equivalent to root,
so this is the same privilege the operator already uses, not a minimal one. For
a minimal account, create a `contraclaim-monitor` user with one sudoers line
allowing only the exact `docker compose ... exec -T backend python -m
rbac_backend.scripts.email_health_check` command. The webhook and heartbeat
URLs are secrets. They live only in `/etc/contraclaim/email-health.env` (root,
0600), which systemd reads before switching user. The script never prints them,
and the report it sends holds counts and states only.

Install (an operator step, after approval; nothing in a deploy installs it):

```bash
sudo install -d -m 0750 /etc/contraclaim
sudo install -m 0600 /dev/null /etc/contraclaim/email-health.env   # then add ALERT_WEBHOOK_URL=..., ALERT_FORMAT=slack or text, HEARTBEAT_URL=...
sudo install -m 0644 ops/monitoring/contraclaim-email-health.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now contraclaim-email-health.timer
systemctl list-timers contraclaim-email-health.timer
sudo systemctl start contraclaim-email-health.service && journalctl -t contraclaim-email-health -n 5
```

Remove: `sudo systemctl disable --now contraclaim-email-health.timer` and
delete the two unit files.

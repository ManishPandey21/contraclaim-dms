# Phase 4b readings P-01 to P-16 and R-PAY: operator procedure and evidence template

Revised 2026-12-02 (first issued 2026-11-17). Owner decision AQ-11: the readings
remain mandatory. An unavailable reading is recorded as **not read**, with its
reason. It is never treated as zero, and an unreadable database is never treated
as an empty one.

Plan: `docs/superpowers/specs/2026-11-16-claim-bench-phase-4b-hardening.md` §8.1.
Priority and release decisions: `docs/PHASE_4B_RELEASE_ACCEPTANCE_PACKAGE_2026-11-22.md` §3.

**Status: no reading has been taken on production or staging.** Nobody has been
named as operator and no access has been granted. Section 7 says what was
rehearsed on a disposable database and what was not; a rehearsal is not a reading.

## 1. Who runs this, and what it touches

- **Operator:** one person with authorised shell access to the host, named in
  writing by the release owner. Implementation sessions have no production or
  staging access and do not run it.
- **Read-only.** Three things run:
  1. the wrapper `post_cutover_readonly_checks.sh`: `docker ps`, `inspect`,
     `logs`, and `exec` of commands that read. Besides the Phase 4b lines it also
     reports the FalkorDB topology, third-party image digests and the migration
     list (`migrate_database --list`). To check FalkorDB it reads one credential
     from the host env file and passes it through the environment, never on a
     command line;
  2. the reader `claim_arbitration_readonly_readings.py`: its database access is
     limited to `find`, `count_documents`, `estimated_document_count`, `distinct`
     and `aggregate`; it refuses `$out` and `$merge`;
  3. one `docker exec` that prints whether `PAYMENT_PROVIDER` is set (R-PAY).

  Nothing is started, stopped, restarted, migrated or changed. The only files
  written are one working directory on the host.
- **No secret is typed, pasted or printed.** The operator never puts a credential
  on a command line and never pastes one into a chat, ticket, pull request or
  this repository.
- **What the output contains.** Counts, type names and configuration flags. No
  person's name, email address, document title, amount, or gateway, payment or
  subscription id. Two exceptions the operator must know:
  - **organisation ids** appear as keys in two P-05 tables
    (`bindings_by_category_and_organization`,
    `cancelled_bound_by_class_and_organization`). They are record ids;
  - **P-10** prints the value of `ARBITRATION_REVIEWER_ROLE_MATRIX` if it is set.
    It holds role names, not credentials.

  Section 4 says how both are handled before anything leaves the host.

## 2. Before you start

1. **Authorisation.** Have the release owner's written instruction naming you,
   the environment and the date. Without it, stop.
2. **Environment.** Write down whether this host is production or staging. Run
   the whole procedure once per environment and never merge two reports.
3. **Timing.** The reader scans the `users`, `roles`, `subscriptions`, `payments`
   and claim collections in full and sets no query time limit. Run it outside
   peak hours. On the rehearsal database it finished in about one second; that
   says nothing about production volumes.
4. **Working directory.** Create one outside the deployed checkout, readable
   only by you:

   ```bash
   umask 077 && mkdir -p /tmp/phase4b-readings && cd /tmp/phase4b-readings
   ```

5. **Scripts.** The wrapper and the reader are on branch
   `claude/zen-ptolemy-695liz`, not on the deployed release. Do **not** change
   the deployed checkout to get them. Copy these three files into the working
   directory, taken from that branch at commit `e4aaf2e` (they are unchanged
   since `02747c0`):

   - `projectDMS/scripts/post_cutover_readonly_checks.sh`
   - `projectDMS/scripts/claim_arbitration_readonly_readings.py`
   - `projectDMS/scripts/evidence_secret_scan.py`

6. **Verify the copies.** The output must match these three lines exactly. If
   any line differs, stop: you do not have the reviewed scripts.

   ```bash
   sha256sum post_cutover_readonly_checks.sh claim_arbitration_readonly_readings.py evidence_secret_scan.py
   ```

   ```text
   46d4abb181724079ef6cedd6a350c1486f1be29c596d420158277b1759a89863  post_cutover_readonly_checks.sh
   9d16e6858f9fcd45fd2bbb14f60eee907cf927451d1db291cd9f4878160bb466  claim_arbitration_readonly_readings.py
   40ae01a3dc445e8f2246bcaaf50f50f3f89817eec1a84ccac3f08e348e64eea6  evidence_secret_scan.py
   ```

## 3. Run

Four steps, in this order. Each is safe to repeat.

**Step 1: wrapper (P-01, the migration list, and the P-11 and P-12 request counts).**

```bash
PROJECT_DIR=/opt/contraclaim-dms/projectDMS OUT_DIR=/tmp/phase4b-readings bash /tmp/phase4b-readings/post_cutover_readonly_checks.sh
```

It creates `/tmp/phase4b-readings/post-cutover-readonly-<timestamp>/report.txt`.
Expect these, and do not treat them as errors:

- section A prints the branch, the commit and the backend image revision label.
  Together they are **P-01**;
- section F says the reader "is not in this checkout" and that the readings were
  not taken. That is expected, because the reader is not on the deployed release.
  Step 2 takes them;
- section F still prints the gateway request counts for the last 90 days. Log
  retention bounds them: a shorter log reads as fewer requests, not as no use.

The wrapper exits 1 if any of its own checks FAILED. Record that, and carry on
with step 2 unless docker itself was unavailable.

**Step 2: reader (P-02 to P-16).** Take the backend container's name from the
wrapper's line `backend container: <name>` and use it in place of `<backend>`:

```bash
docker exec -i <backend> python - < /tmp/phase4b-readings/claim_arbitration_readonly_readings.py > /tmp/phase4b-readings/readings.jsonl
```

The reader runs inside the backend container and uses that container's own
database settings. You supply no connection string.

**Step 3: check what was read.** This prints one line per reading, with no data:

```bash
python3 -c 'import json,sys
for r in map(json.loads, sys.stdin): print(r["reading"], r["status"], r.get("reason", ""))' < /tmp/phase4b-readings/readings.jsonl
```

Expect 16 lines: `DB`, then `P-02` to `P-16`. Then apply these rules:

| What you see | What to do |
|---|---|
| A single line `ALL not_read no database: ...` | The reader could not connect. Record every reading as not read with that reason. Stop |
| `readings.jsonl` is empty | The reader did not start in the container. Record every reading as not read ("reader produced no output"). Stop |
| Every reading except P-10 is `not_read` with "holds no application users and roles" | The reader reached an empty or wrong database. Record that. **Do not** point it at another database by hand. Stop |
| Some readings `not_read`, others `read` | Normal. Copy each reason into the template. Typical reasons: a collection that does not exist yet on this release (P-02 ledger name, P-11 `audit_events`) |
| `P-05 not_read` | Record the reason and tell the release owner at once: P-05 is a single reading with nine parts, and one failing part loses all nine. Do not query the database by hand to fill the gap |

Then confirm the database line names the database you expect:

```bash
head -1 /tmp/phase4b-readings/readings.jsonl
```

**Step 4: R-PAY.** It prints one variable and nothing else:

```bash
docker exec <backend> sh -c 'if [ -n "${PAYMENT_PROVIDER+x}" ]; then echo "PAYMENT_PROVIDER set: $PAYMENT_PROVIDER"; else echo "PAYMENT_PROVIDER unset (default noop)"; fi' > /tmp/phase4b-readings/rpay.txt
```

**Never** run `env`, `printenv`, `docker inspect` of the environment, or
`docker compose config` to answer any reading: each prints every secret.

## 4. Sanitise before anything leaves the host

1. **Scan by value** against the host's env file. The scanner prints counts and
   file names, never a secret. You need read access to the env file:

   ```bash
   python3 /tmp/phase4b-readings/evidence_secret_scan.py /tmp/phase4b-readings /opt/contraclaim-dms/projectDMS/.env
   ```

   | Result | Meaning | Action |
   |---|---|---|
   | `RESULT: CLEAN`, exit 0 | No declared secret value in any file | Continue |
   | `RESULT: NOT CLEAN`, exit 1 | A secret value is in a file | Copy nothing. Tell the release owner the file name only. Delete the working directory |
   | exit 2 | The scan could not be trusted (env file missing or unreadable) | Treat as not scanned. Copy nothing until it runs properly |

2. **Fill the template in section 5** from `report.txt`, `readings.jsonl` and
   `rpay.txt`. In the template:
   - write **counts only**;
   - replace each organisation id with a label (`Org-A`, `Org-B`, ...), the same
     label for the same organisation throughout;
   - for P-10, write "set" or "not set". If it is set, give the role names to
     the release owner separately.
3. **Hand over** the filled template to the release owner directly. The raw
   files (`readings.jsonl`, `report.txt`, `rpay.txt`) go to the release owner
   only if they ask, by a private channel.
4. **This repository is public.** Do not commit the raw files, and do not paste
   them into a pull request, issue or chat. Whether the filled template is
   committed to `docs/POST_CUTOVER_OPERATIONAL_ASSESSMENT_2026-11-15.md` §6 is
   the release owner's decision; until they decide, it is not committed.
5. **Clean up.** Once the release owner confirms receipt, delete the working
   directory:

   ```bash
   rm -rf /tmp/phase4b-readings
   ```

## 5. Evidence template

One block per environment. Leave a reading as "Not read" rather than guessing,
and never write 0 for a value that was not read.

```text
Environment:            production | staging
Evidence class:         Production - verified | Staging - verified
Date and time (UTC):
Operator (role, not credentials):
Authorised by, and when:
Access used:            (e.g. SSH to the host, read-only procedure)
Script commit:          e4aaf2e  (checksums matched: yes | no)
Wrapper exit code:      0 | 1 (which check failed)
Secret scan result:     CLEAN | NOT CLEAN (nothing attached) | exit 2 (not scanned)
DB line:                (database name; initialised: true | false; collections: n)

Reading | Status (read | not read) | Result (counts only) | Reason if not read
P-01 deployed branch and commit                   |  |  |
P-01 backend image revision label                 |  |  |
P-02 migration ledger (reader)                    |  |  |
P-02 migration list (wrapper section D)           |  |  |
P-03 claims by status, type and value types       |  |  |
P-04 sla_rules value types                        |  |  |
P-05 reviewer_roles                               |  |  |
P-05 payment_integrity_impact                     |  |  |
P-05 legacy_binding_and_cancellation_reconciliation |  |  |
P-05 subscription_security_impact                 |  |  |
P-05 built_in_role_scope_impact                   |  |  |
P-05 billing_permission_impact                    |  |  |
P-05 flag_off_disclosure_impact                   |  |  |
P-05 custom_role_compatibility                    |  |  |
P-05 built_in_role_shadow_divergence (expected empty) |  |  |
P-06 users with more than one role                |  |  |
P-07 arbitration cases, drafts, matrix rows       |  |  |
P-08 skill_* collections                          |  |  |
P-09 projects with contractual_capacity           |  |  |
P-10 ARBITRATION_REVIEWER_ROLE_MATRIX             |  | set | not set |
P-11 use of claims register and assessment (reader) |  |  |
P-11 gateway request counts, 90 days (wrapper)    |  |  |
P-12 case-less drafts (reader)                    |  |  |
P-12 gateway request counts, 90 days (wrapper)    |  |  |
P-13 arbitration cases hidden by null deleted_at  |  |  |
P-14 notice requirements by status and origin     |  |  |
P-15 extraction-review holders by path            |  |  |
P-16 second-contract key dates from main LOA      |  |  |
R-PAY PAYMENT_PROVIDER in the running backend     |  | set: <value> | unset |

Oldest gateway log line available (bounds P-11 and P-12):
Anything unexpected (free text, no names, no ids):
```

## 6. Readings unavailable as of 2026-12-02, and what waits on each

Every row is **not read** on production and on staging. The reason is the same
for all of them except the first half of P-01: no operator has been named, no
access has been granted, and the implementation sessions have no access to either
environment (AQ-11).

| Reading | Production | Staging | Tickets, decisions and release blockers that wait on it |
|---|---|---|---|
| P-01 | Checkout read 2026-11-15 (`release/contraclaim-rc1`, `34d664a`). Running image label **not read** | Not read | Baseline for every other reading; which migrations and code are live |
| P-02 | Not read | Not read | Migration order for all 33 migrations; 4B-04 (M-01), 4B-36 (M-05); blocker B-8 (dry run on a restored copy) |
| P-03 | Not read | Not read | 4B-18 (contract identity, M-04), 4B-19 (legacy claim coercion), 4B-21 to 4B-23; D-10; conditional blocker C-7 |
| P-04 | Not read | Not read | 4B-12: `sla_rules` coercion was built to coerce defensively; what production holds is unconfirmed |
| P-05 `reviewer_roles`, `custom_role_compatibility` | Not read | Not read | 4B-06 (M-02 conflicts), 4B-07, 4B-10; AQ-3; DEF-5; C-6 |
| P-05 `payment_integrity_impact` | Not read | Not read | Migration `20261124_0001` (stops on duplicates); C-1, C-2 |
| P-05 `legacy_binding_and_cancellation_reconciliation` | Not read | Not read | Finance exposure from cancellations that may still bill; DEF-4 sequence |
| P-05 `subscription_security_impact` | Not read | Not read | Tenant access loss on release from ambiguous scopes; C-2 |
| P-05 `built_in_role_scope_impact`, `built_in_role_shadow_divergence` | Not read | Not read | The security owner's M1 decision; C-4 |
| P-05 `billing_permission_impact`, `flag_off_disclosure_impact` | Not read | Not read | DEF-4 and SEC-1 to SEC-3 decisions |
| P-06 | Not read | Not read | 4B-08: how many users were exposed to the Users screen replacing their role list |
| P-07 | Not read | Not read | 4B-33 (new blockers on drafts in flight), 4B-36, 4B-45; C-5 |
| P-08 | Not read | Not read | M-01: `skill_*` collections expected absent at `34d664a`, unconfirmed; 4B-41 |
| P-09 | Not read | Not read | 4B-15: whether any project already records a contractual capacity |
| P-10 | Not read | Not read | AQ-3: whether the arbitration reviewer matrix is overridden; 4B-06; C-6 |
| P-11 | Not read | Not read | D-09 and AQ-8: retirement of the legacy claim page and AI assessment |
| P-12 | Not read | Not read | 4B-45: switching `ARBITRATION_CASELESS_DRAFT_MODE` to strict; C-5 |
| P-13 | Not read | Not read | C-25: whether the arbitration case-lookup hotfix proposal is taken forward; 4B-33 |
| P-14 | Not read | Not read | 4B-14: whether legacy notice periods need re-verification |
| P-15 | Not read | Not read | 4B-49 steps 2 to 5: no existing extraction-review access is withdrawn before it (AQ-12) |
| P-16 | Not read | Not read | KD-1: whether any stored key date of a second contract was calculated from the main contract's LOA; no key date is recalculated without it and project-specific approval |
| R-PAY | Not read | Not read | Whether the missing Razorpay SDK blocks release; C-3 |

Exit criteria 6 and 8, and release blocker B-1, stay open until every row is
recorded for both environments, as read or as not read with its reason.

**What continues without the readings:** code, tests and migrations that add
indexes or seed skip-existing identities, built and proven against representative
data. **What does not:** applying any migration to production or staging, choosing
seeding or backfill rules from assumed data, switching a compatibility mode, or
withdrawing any access.

## 7. Rehearsal record (2026-12-02)

Run in an implementation container against a disposable MongoDB 8.0 replica set,
with the scripts at `e4aaf2e`. It shows the commands behave as written. It is
not evidence about production or staging.

| Checked | Result |
|---|---|
| Reader over standard input (`python - < reader`), as in step 2 | Runs; exit 0; one JSON line per reading |
| Empty or wrong database | `DB` line says `initialised: false`; every reading except P-10 is `not_read`; nothing reported as zero |
| Database holding only `users`, `roles`, `claims`, `subscriptions` (older shape) | 13 readings read; P-02 and P-11 `not_read` with their reasons |
| Writes | None: the same four collections and the same document counts after the run |
| Seeded email, name, claim title, amount and gateway id in the output | Absent |
| Seeded organisation id in the output | **Present** (in the two P-05 tables named in section 1) |
| Step 3 summary command | Prints reading, status and reason only |
| Scanner: clean directory; directory holding a declared value; missing env file | CLEAN exit 0; NOT CLEAN exit 1; exit 2 |

**Not rehearsed:**

- the wrapper end to end: it needs the deployed compose stack. Only its syntax
  was checked (`bash -n`);
- `docker exec` into a real backend container, and R-PAY;
- the reader on the production image at `34d664a`. It is written to import only
  the backend's configuration and `pymongo`, which that image has, but this has
  not been run;
- production data volumes and run time.

## 8. Known limits

- **P-05 is all or nothing.** Its nine parts are reported as one reading, so an
  error in one part records the whole of P-05 as not read. Six of the first
  eight priorities in the acceptance package are P-05 parts.
- **No query time limit.** The reader sets a 10-second connection timeout but no
  limit on a query. If it runs long, interrupt it with Ctrl-C; it has written
  nothing to the database. Record the readings as not read ("interrupted").
- **P-11 depends on `audit_events`.** Where that collection does not exist, only
  the gateway request counts answer P-11, and those are bounded by log retention.
- **The database cannot see the payment provider.** The cancellation classes in
  P-05 show the evidence on record; they do not confirm what the provider bills.

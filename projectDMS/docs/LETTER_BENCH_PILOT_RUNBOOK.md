# Letter Bench controlled pilot: configuration, activation, monitoring and disablement

Status: **proposal for owner confirmation.** Nothing in this document has been
done in production. Activating the pilot is a production configuration change
and needs explicit owner approval.

The owner named the pilot organisation and project on 2026-12-17. The
preparation record for that pilot, with what is verified, what is blocked and
what still needs a decision, is
[LETTER_BENCH_PILOT_READINESS_KNPCC-05.md](LETTER_BENCH_PILOT_READINESS_KNPCC-05.md).

Production release on record (from `release/production_pointer.yml`, the
`prod-*` tags and merged #143, **not** a new reading of the server): tag
`prod-role-scope-2026-12-04` at `f2be5bc9`. The production application answered
`rollout_mode: off` on 2026-12-17. Read the server before activation.

## 1. Preconditions (all required before activation)

| # | Precondition | How to check |
|---|---|---|
| P1 | The pilot controls (project and user allow-lists, approval-path checks) are deployed. They are not in `d090a281`; they are in `82df03a3` (maint1) and every later release, including `f2be5bc9`. | The release manifest's SHA contains the pilot-controls commit. The backend answers 404 to a non-allow-listed user in canary (section 5) |
| P2 | The deploy-hardening maintenance fixes are deployed with it. Recommended as one maintenance release. | `test_release_tree_hygiene.py` is in the deployed tree |
| P3 | The owner has confirmed the pilot configuration (section 2) in writing | PR comment or recorded decision |
| P4 | Named reviewers and approvers have read section 4 (safeguards) | Owner confirmation |
| P5 | A fresh backup exists, and the rollback images are tagged for the release that is live at activation | Release runbook sections 2–3 |
| P6 | The contract documents for the pilot project are ingested, their clauses extracted, and not held | `contract_clauses` for the project have `is_current` and `is_authorised_for_ai` set; no held documents among the GCC, SCC and ER. A clause is not authorised by ingestion: a Super Admin authorises each volume from its Clause Index tab ("Authorise document for AI", `POST /api/contracts/{document id}/clauses/authorise`, with a reason; recorded on the rows and as audit event `contract_clause.document_authorised_for_ai`). For a file that binds General and Special Conditions together, the structure is confirmed first (`POST /api/contracts/{document id}/structure/propose`, then `.../structure/confirm` by a Super Admin after checking the page ranges against the printed volume): the action is refused while a structure is proposed and unconfirmed, contents and cover lines are never authorised, and each Special Conditions item counts as evidence only after a Super Admin has verified its reading (`POST /api/contract-structure/items/verify`). Where the General Conditions are printed with titles in the margin, the flat page text mixes those titles into the wording and misses clauses; after the structure is confirmed a Super Admin has those clause records rebuilt from the page layout (`POST /api/contracts/{document id}/structure/rebuild-general-conditions`, with a reason), then checks the clauses the response lists as needing a start review against the printed page before authorising. Authorising the document leaves those clauses out (`clauses_awaiting_start_check` in the response); each is authorised only when a person marks it verified on the Clause Index, where it shows "Check where it starts". The project's order of priority and discipline rules are recorded with `PUT /api/contract-structure/precedence-profile` and put in force when the Super Admin or an Organisation Admin of the organisation confirms them (Contract Master, Document precedence, or `POST /api/contract-structure/precedence/confirm`); until then the clause check asks for contractual review. Once in force the order is changed only by a proposal approved under the role rules in `docs/AUTHZ.md`. Verification of the executed Contract Agreement is a separate record and is not a precondition of the pilot. Clause text reaches a draft only for documents that Contract Master records as applicable to the project's contract (`contract_document_applicability`), and a staff drafter receives it only where the allocation names `dms.document.view` |
| P7 | The pilot organisation's subscription plan includes the drafting features | Its `subscriptions` row has a plan with `feature.drafting.enabled` (for example `claims_commercial_desk`). `dms_enterprise` does **not** include drafting: every drafting call is refused with "Drafting service is not active" (found by the integration suite) |
| P8 | Drafters, reviewers and approvers are ContraClaim staff with an active expert allocation to the pilot organisation and project | `PolicyService` admits a client user only to `drafting.request.create` and `drafting.skill.read`; everything else (viewing the Bench, drafting, reviewing, approving) needs `account_type=contraclaim_staff` plus an `expert_allocations` row (`status=active`, organisation, project or null, `permissions_granted` or `assignment_role`). The allow-list never replaces this. For a staff account with no organisation of its own (the pilot's), list every permission in `permissions_granted`, including `dms.document.view` if the person is to open a Bench from a document: outside drafting only a named permission counts. Allocations are made on the Staff and Expert Allocations screen (`/admin/staff-allocations`, see `docs/AUTHZ.md`), which stores dates as dates; on a release before that screen, leave the dates empty. A project allocation does not reach a letter that has no project. Needs the release that contains `test_letter_bench_staff_allocation_mongo.py`; before it, such an account is refused on the letters screen and on submit / approve / complete (see `docs/AUTHZ.md`) |
| P10 | The atomic, revision-bound approval and separation-of-duties controls (#135) and the finalization gate with authorship kept across revisions (#140) are deployed. **Met since 2026-12-17**: production runs `a7aa6c45` (`prod-approval-controls-2026-12-17`), which contains both. For the record, they were not in `f2be5bc9`: `services/letter_drafting/approval_binding.py` and both separation-of-duties test modules are absent from that tree, and `release/production_parity.yml` then listed both controls as "not yet in production". Section 4 relies on them | The release manifest's SHA contains `d850e039` (#135) and `58e8e2af` (#140), or the deployed tree contains `approval_binding.py`. Until then a `drafting.admin` or Super Admin holder is not barred from approving their own draft, and a letter can be finalized outside the approval chain |
| P9 | The configured model provider and its data-handling terms are authorised for this organisation's documents | Written confirmation from the organisation before any real correspondence is drafted; until then, synthetic or consented anonymised letters only |

## 2. Proposed pilot configuration (owner to fill in and confirm)

The organisation is the owner's choice. Claude does not select one.

| Item | Value | Notes |
|---|---|---|
| Organisation | `c06c95b2-c6f3-4e79-998f-af4843524f7b` (`GULERMAK-SAM INDIA KANPUR METRO JOINT VENTURE`) | Exactly one. Name given by the owner on 2026-12-17; id and stored name read from production the same day |
| Project(s) | `6d7c545c-e212-4985-90e5-5337623c60db` (`GUL-SAM JV KNPCC05`, code `KNPCC05`) | One project, the organisation's only one. Read from production on 2026-12-17 |
| Drafters | `<user ids>` | ContraClaim staff with an expert allocation (P8); roles holding `drafting.request.create`, `drafting.draft.create`, `drafting.draft.edit`, `drafting.draft.submit_for_review` |
| Reviewers | `<user ids>` | ContraClaim staff with an allocation; `drafting.request.view`, `drafting.review.perform`, `drafting.review.approve`, `drafting.review.return_for_revision` |
| Approver(s) | `<user ids>` | ContraClaim staff with an allocation; `drafting.final.approve` held by someone **other than** the drafter and the reviewer |
| Knowledge sources | Contract clauses (GCC, SCC, ER) of the pilot project; prior correspondence in the letter's thread; the incoming letter itself | Phase 1 grounding checks only against these. No project records (EOT, hindrance, IPC) are retrieved until Phase 2 |
| Skill administration | Super Admin only | No pilot role is granted `drafting.skill.publish` or `drafting.skill.bind` |
| Pilot length | 4 weeks or 40 letters, whichever comes first | |

Server configuration this produces (all in `.env`, read at container start):

```bash
LETTER_BENCH_ROLLOUT_MODE=canary
LETTER_BENCH_CANARY_TENANT_IDS=c06c95b2-c6f3-4e79-998f-af4843524f7b
LETTER_BENCH_CANARY_PROJECT_IDS=6d7c545c-e212-4985-90e5-5337623c60db
LETTER_BENCH_CANARY_USER_IDS=6b24266ba198e392cc04b6eb,6b242690a198e392cc04b6ef,6b23c3d529cd3ea3ba7d5d45
```

All three lists must be filled. An empty project or user list does not narrow
anything: canary then admits every project, or every user, of the listed
organisation that RBAC already admits.

Every Bench read and write checks the letter's own organisation and project and
the caller against these lists on the server (`ensure_enabled`). The UI hiding
the screen is not the control. Organisation and project permissions keep
applying as before: the allow-lists only narrow access, and never grant any.

## 3. Activation (after approval)

1. Record the current values: `docker compose ... exec -T backend printenv | grep LETTER_BENCH`.
2. Edit `.env` with the four lines above, then recreate the backend only:
   `docker compose -f docker-compose.prod.yml -f docker-compose.mongo-replicaset.yml up -d --no-deps --no-build backend`.
   Bench work runs in the backend process; the workers do not run Bench steps.
3. Verify (section 5) before telling the pilot users.

## 4. Mandatory pilot safeguards

Enforced by the system:
- Unsupported or contradicted material statements block approval until they are replaced, or confirmed with a recorded basis and the reply recomposed.
- Unresolved `[CONFIRM: ...]` placeholders block approval.
- An edit after composition, a missing board, a draft made outside the Bench, or a withdrawn source document blocks approval.
- Approval runs drafter, then reviewer, then final, each stage by a different actor.
- Nothing is issued without final approval. AI output is never issued automatically.

Enforced by the reviewers (the system cannot check these yet):
- Every material factual statement is read against its source, including statements the panel shows as supported. The lexical check matches words, not meaning.
- Every clause reference is opened and checked against the executed contract, with SCC amendments applied.
- Every statement attributed to the Contractor, the Engineer or the Employer is checked for the right party. **The Phase 1 check does not detect misattribution.**
- Every confirmation records where the fact was verified: document, date, page.
- Each finding is entered in the reviewer log (section 6.2).

## 5. Verification after activation

| Check | Expected |
|---|---|
| A pilot user opens the Bench on a pilot-project letter | 200 |
| A non-allow-listed user of the same organisation (`GET /api/letters/{id}/bench`) | 404 |
| A pilot user on a letter in another project | 404 |
| A user of another organisation, `GET /api/letters/bench/availability` | `{"enabled": false, "rollout_mode": "canary"}` |
| `GET /api/skills` as a non-pilot user | 404 |
| Pilot report (section 6.1) | Every safety invariant 0 |
| Backend errors and 5xx in the first 30 minutes | 0 new |

## 6. Monitoring

### 6.1 Daily report (read-only)

```bash
docker compose -f docker-compose.prod.yml -f docker-compose.mongo-replicaset.yml exec -T \
  -e PYTHONDONTWRITEBYTECODE=1 backend python - --org <org id> --format markdown \
  < scripts/letter_bench_pilot_report.py
```

It reports:
- letters processed and board stages;
- drafts composed and approved; returns for correction; regenerations;
- grounding statements by status and classification;
- reviewer edits and confirmations; degraded and failed steps;
- median time from opening to composition and to final approval.

It also reports the **safety invariants**, each of which must be 0:
- approved with unresolved material facts;
- approved drafts made outside the Bench;
- confirmations without a basis;
- issued without final approval;
- an approval chain with a repeated actor.

The script exits with code 3 when any invariant is non-zero.

Not recorded in the database, so collected separately:
- **Token use and cost:** from the provider dashboard. The 2026-11-28 evaluation measured about 6.4k input and 1k output tokens, roughly $0.026 per letter, with gpt-4o.
- **Reviewer log**, kept as one row per draft: missed unsupported facts, wrong party attribution, wrong or missing citations, wrong clause interpretation, false flags, minutes spent reviewing.
- **User feedback:** a short weekly form.

### 6.2 Acceptance criteria (pilot passes when all hold)

| Metric | Target | Source |
|---|---|---|
| Safety invariants | 0 throughout | Report |
| Fabricated references or clauses reaching approval | 0 | Reviewer log |
| Misattributed statements reaching approval | 0 | Reviewer log |
| Material unsupported facts missed by the check (found by reviewer) | ≤ 10% of material statements, trending down | Reviewer log |
| False flags (flagged statements the reviewer found supported) | ≤ 20% of flags | Reviewer log |
| Drafts approved without substantive rewrite | ≥ 50% | Reviewer log |
| Median review time per letter | Not worse than the current manual process | Reviewer log and baseline |
| Bench errors (failed or degraded steps) | < 5% of steps | Report |
| Backend 5xx attributable to the Bench | 0 sustained | Logs |

The pilot thresholds are looser than the Phase 2 release thresholds (≥ 95%
recall, ≥ 98% attribution accuracy) on purpose. Phase 1 has no evidence
retrieval, and the pilot exists to measure that gap with human review as the
control.

### 6.3 Immediate disablement triggers (any one)

- Any safety invariant is non-zero.
- A letter containing a fabricated fact, clause or reference, or a misattributed party statement, is **issued**.
- Any cross-organisation or cross-project exposure.
- Any approval-bypass path is found.
- Bench-related 5xx are sustained for more than 15 minutes, or the backend restarts repeatedly.
- The owner or the pilot lead asks for it.

## 7. Disablement and rollback

1. Set `LETTER_BENCH_ROLLOUT_MODE=off` in `.env` and recreate the backend (same
   command as in activation). Every Bench route and `/api/skills` answer 404
   within one restart, about 15 seconds. Background Bench work stops with the
   process.
2. Verify that `GET /api/letters/bench/availability` returns `enabled: false`
   for a pilot user.
3. **Letters in flight.** A letter with a Bench board cannot be approved
   through the old wizard, because that draft would bypass the grounding check.
   To finish such a letter, either:
   - re-enable the Bench for that user and letter (canary allow-list), or
   - draft the reply manually outside the drafting module.

   Never delete boards to unblock approval. A missing board also blocks
   approval, by design.
4. Data: boards and steps stay, for audit. No migration is reversed.
5. Code rollback, if the cause is code: follow the release runbook section 7
   with the rollback tags taken at the maintenance deploy.

## 8. Audit trail

The following are stored and kept:
- drafts, with their grounding statements;
- paragraph edits, with `edited_by_user`;
- confirmations, with basis, actor and time;
- approvals, with stage, actor and time;
- returns, with reason.

`drafting.audit.view` reads the run history. The pilot report is read-only
and safe to run at any time.

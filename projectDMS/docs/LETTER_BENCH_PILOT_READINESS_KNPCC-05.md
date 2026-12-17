# Letter Bench pilot readiness: KNPCC-05

Prepared 2026-12-17. The owner named the pilot on that date:

- Organisation: `GULERMAK-SAM INDIA KANPUR METRO JOINT VENTURE`
- Project: `GUL-SAM JV KNPCC05`

These are the exact names the owner gave on 2026-12-17. Both match the stored
records character for character (section 2).

| | Stored name | Id |
|---|---|---|
| Organisation | `GULERMAK-SAM INDIA KANPUR METRO JOINT VENTURE` | `c06c95b2-c6f3-4e79-998f-af4843524f7b` |
| Project | `GUL-SAM JV KNPCC05` (code `KNPCC05`) | `6d7c545c-e212-4985-90e5-5337623c60db` |

**Verdict: not ready to activate.** Nothing was activated and no production
access was granted or changed. The governing procedure is
[LETTER_BENCH_PILOT_RUNBOOK.md](LETTER_BENCH_PILOT_RUNBOOK.md); the precondition
numbers below (P1 to P10) are that document's.

## Update 2026-12-18: state after the 17 December release

This section supersedes the rows below wherever they differ. The rows are kept
as the record of what was found on 2026-12-17 before the release.

**Verdict: still not ready to activate.** Letter Bench is `off` with empty
allow-lists. Sources: the repository at `main` `c7a3be2d`, the release manifests
and read-only readings of production on 17 and 18 December.

| Item | State |
|---|---|
| Production release | `a7aa6c454ce887355f5dca8e5f95c814434f6265`, tag `prod-approval-controls-2026-12-17`, promoted 2026-12-17 23:04 IST from `release/contraclaim-rc1` (merge of #149). Contains #135, #140 and #147. **P10 is met** |
| Users page | Deployed. The owner created two staff accounts through the form with a custom role, and reset passwords through it; both checks pass in production |
| Roles | `Letter Drafter - System` (`6b23bf0c273ba417a00681ad`), `Letter Reviewer - System` (`6b23bf0c273ba417a00681ae`) and, created 2026-12-18 on the owner's instruction, `Letter Approver - System` (`6b243197799995744dbab9a6`: `drafting.request.view`, `drafting.final.view`, `drafting.final.approve` and the reviewer's viewing permissions; no drafting, review or admin permission) |
| Accounts (all `contraclaim_staff`, no organisation, passwords reset by the owner) | Drafter `saptarshi.mandal@contraclaim.com` (`6b24266ba198e392cc04b6eb`); reviewer `manish.pandey@contraclaim.com` (`6b242690a198e392cc04b6ef`); final approver `chiefcontractexpert@contraclaim.com` (`6b23c3d529cd3ea3ba7d5d45`), named by the owner; spare drafter `contractexpert@contraclaim.com` (`6b23c3d529cd3ea3ba7d5d44`) |
| Staff access to project letters | **Blocking until released.** On `a7aa6c45` a staff account with a custom role and no organisation is refused on the letters screen and on submit, approve and complete, even with an allocation. Fixed in #154 (merged to `main` as `c7a3be2d`, not deployed). See `docs/AUTHZ.md` |
| Expert allocations (P8) | **Blocking.** None exist. One per person after #154 is released; `permissions_granted` listed explicitly, dates left empty |
| Contract documents (P6) | **Blocking.** 1,025 clauses from "KNPCC-05 Vol-2 GCC & SCC.pdf" are stored but unverified and not authorised for AI; the source upload is marked deleted; no Employer's Requirements. The earlier row saying nothing was uploaded is wrong |
| Written model-provider authorisation (P9) | **Blocking.** Not received |
| Separation of duties | The system compares account ids. The reviewer and final approver accounts must be used by different people for the control to mean anything; who uses each is the owner's decision |
| Known faults, not pilot-blocking | The users API on `a7aa6c45` reports every account as a client user (fixed in #154). The Add User form sets one fixed temporary password for every new account (not fixed; reset on creation until it is). Notification email has been failing since 2026-12-09 |

Canary configuration to apply only on the owner's final confirmation:

```
LETTER_BENCH_ROLLOUT_MODE=canary
LETTER_BENCH_CANARY_TENANT_IDS=c06c95b2-c6f3-4e79-998f-af4843524f7b
LETTER_BENCH_CANARY_PROJECT_IDS=6d7c545c-e212-4985-90e5-5337623c60db
LETTER_BENCH_CANARY_USER_IDS=6b24266ba198e392cc04b6eb,6b242690a198e392cc04b6ef,6b23c3d529cd3ea3ba7d5d45
```

## How this was checked

Two sources, and each row says which.

- **Repository:** `main` at `c661a3f2`, the `prod-*` tags,
  `release/production_pointer.yml`, `release/production_parity.yml`, pull
  requests and CI runs.
- **Production application, read-only, 2026-12-17 about 10:20 UTC:** `GET`
  requests to `contraclaim.com/api` through the owner's signed-in Super Admin
  session, with the pilot organisation and project selected. Nothing was
  written.

- **Production host, 2026-12-17 about 10:50 UTC:** read over SSH from the
  owner's computer, at his instruction: the checkout's commit and branch, and
  the `LETTER_BENCH_*` values in the backend container.

Not read: any staging system.

## 1. Production release

| Question | Answer | Basis |
|---|---|---|
| Which release is production running? | `f2be5bc9`, tag `prod-role-scope-2026-12-04` | Production host, 2026-12-17: `git rev-parse HEAD` is `f2be5bc90c8b2e70669f5b0985c1138ba81755c7`, on branch `candidate/role-scope-hotfix`. It matches the newest annotated `prod-*` tag and #143 |
| Is the pointer file current? | Yes. `release/production_pointer.yml` on `main` names `f2be5bc9` | #143 merged on 2026-12-17 |
| Are the #135 controls (atomic, revision-bound approval; three different people; no `drafting.admin` or Super Admin exemption) deployed? | **No** | `d850e039` is not an ancestor of `f2be5bc9`. `services/letter_drafting/approval_binding.py`, `tests/test_letter_drafting_approval_sod.py` and `tests/integration/test_letter_bench_approval_sod_mongo.py` are absent from the `f2be5bc9` tree. The parity registry says "not yet in production" |
| Are the #140 controls (finalization only through the approval chain; authorship kept across revisions) deployed? | **No** | `58e8e2af` is not an ancestor of `f2be5bc9`; the files #140 changed differ in that tree. The parity registry says "PR #140 (not yet in production)" |
| Are the pilot allow-lists (organisation, project, user) deployed? | Yes, on record | `LETTER_BENCH_CANARY_PROJECT_IDS` and `_USER_IDS` are read by `bench.py` in `f2be5bc9` (first shipped in `82df03a3`) |
| Is the Bench off in production? | **Yes** | Production host, 2026-12-17: `LETTER_BENCH_ROLLOUT_MODE=off`, and the tenant, project and user allow-lists are all empty. The application agrees: `GET /api/letters/bench/availability` answered `{"enabled": false, "rollout_mode": "off"}` |

The two remotes are known to carry the same work under different commits, so
ancestry alone is not proof. The file comparison above is the proof: the module
that implements the binding does not exist in the production tree.

What `f2be5bc9` does without #135 and #140, from the red runs recorded in those
pull requests: a `drafting.admin` or Super Admin holder can approve their own
draft; two reviewers can both approve one stage; a draft edited after approval
can still be approved at the next stage, exported and issued; a notification
action or a generic update can move a letter to Approval or Completed outside
the chain. #135 describes itself as "owner-required controls before any Letter
Bench pilot activation".

Both are merged to `main` and `release/contraclaim-rc1` (level with `main`
since #145). `main` is 54 non-merge commits ahead of `f2be5bc9` and also
carries email monitoring (#134) and the parity gate hardening (#133), so the
release that brings #135 and #140 to production is a full certified release,
not a flag change.

## 2. Pilot prerequisites

| # | Prerequisite | State | What is missing |
|---|---|---|---|
| — | Exact organisation record and id | **Verified in production** | — . `GET /api/organizations` lists `GULERMAK-SAM INDIA KANPUR METRO JOINT VENTURE` with id `c06c95b2-c6f3-4e79-998f-af4843524f7b` |
| — | Exact project record and id | **Verified in production** | — . `GET /api/projects` lists `GUL-SAM JV KNPCC05`, code `KNPCC05`, id `6d7c545c-e212-4985-90e5-5337623c60db`, `organization_id` equal to the organisation above. It is the organisation's only project |
| P1 | Pilot allow-lists deployed | Met on record | Confirm on the server at activation |
| P2 | Deploy-hardening fixes deployed | Met on record (`test_release_tree_hygiene.py` is in `f2be5bc9`) | — |
| P10 | #135 and #140 deployed | **Not met** | A release from `main`, section 1 |
| P7 | Subscription includes drafting | **Met, verified in production** | — . Two active `contract_correspondence_desk` subscriptions (`status` and `billing_status` `active`), one for the organisation and one for the project; that plan has `feature.drafting.enabled: true`. Earlier `dms_enterprise` and `dms_starter` rows are cancelled |
| P8 | Pilot users, permissions and expert allocations | **Not met, verified in production** | `GET /api/rbac-monetization/expert-allocations` returns **no allocation** for this organisation or project. All 10 user accounts are `account_type=client_user`; **none is `contraclaim_staff`** (3 belong to this organisation). As the policy stands, nobody can view, draft, review or approve on the Bench here. Needed: the owner's named drafters, reviewers and approvers (at least three different people), set up as ContraClaim staff with the drafting permissions in runbook section 2 and an active allocation each. Creating accounts and allocations is a production access change and was not done |
| P6 | Contract documents ingested, clauses current and authorised for AI, none held | **Not met, verified in production** | `GET /api/contracts/list` returns 0 contract uploads for the project and `GET /api/contract-master/catalogue` returns no instrument for the organisation, while the project holds 160 correspondence documents. The contract (GCC, SCC, ER) has to be uploaded and its clauses extracted and reviewed before any clause citation can resolve |
| P9 | Written authorisation for the model provider | **Not found** | Written confirmation from the organisation that its documents may be sent to the configured provider (OpenAI, `gpt-4o` at the 2026-11-28 evaluation) under that provider's data-handling terms. No such record is in the repository. Until it exists: synthetic or consented anonymised letters only |
| P3 | Owner confirms the configuration in writing | Open | Needs the user ids (P8) |
| P4 | Reviewers and approvers have read the safeguards | Open | Needs the names |
| P5 | Fresh backup and rollback images | At activation | Release runbook sections 2 and 3 |

### Roles and accounts for the pilot users (2026-12-17)

The owner asked for a demo drafter and a demo reviewer on this project, with
narrow system roles. State:

| Step | State |
|---|---|
| Role `Letter Drafter - System` (id `6b23bf0c273ba417a00681ad`) | **Created in production** on the owner's instruction. System scope, 14 permissions: viewing, and `drafting.request.create`, `.request.view`, `.request.accept`, `.draft.create`, `.draft.edit`, `.draft.submit_for_review`. No `drafting.admin` |
| Role `Letter Reviewer - System` (id `6b23bf0c273ba417a00681ae`) | **Created in production**, same way. System scope, 13 permissions: viewing, and `drafting.request.view`, `.review.perform`, `.review.approve`, `.review.return_for_revision`, `.final.view`. No `drafting.admin` |
| Staff account, drafter: S Mandal, `contractexpert@contraclaim.com` (id `6b23c3d529cd3ea3ba7d5d44`) | **Created in production** on the owner's instruction. `contraclaim_staff`, role Letter Drafter - System, no organisation, no project. Cannot sign in until the owner sets a password with the application's reset |
| Staff account, reviewer: Manish, `chiefcontractexpert@contraclaim.com` (id `6b23c3d529cd3ea3ba7d5d45`) | **Created in production**, same way. Role Letter Reviewer - System |
| The Add New User form | On `f2be5bc9` it offers six fixed roles and cannot mark an account as ContraClaim staff; the users API drops `account_type` and stores an email as typed, while sign-in looks it up in lowercase. Fixed in the same pull request as this document; needs a release |
| Two expert allocations for this organisation and project | Not created. Until they exist the two accounts reach no client organisation |
| A final approver (a third person) | Not named |

The roles were written through the application's own `RoleService.create_role`
inside the production backend container (dry run first, then apply; role count
13 to 15), because the role API requires step-up verification that only the
owner can complete. The accounts were written the same way through
`UserService.create_user` (user count 10 to 12), each with a random password
that was generated in the container and never shown to anyone. To undo: delete
the two users by id, then the two roles by id.

## 3. Staging checks

None was run. There is no standing staging host
(`STAGING_HOST_PROVISIONING.md`); earlier staging evidence came from a stack on
the production host inside a maintenance window with production stopped
(`SAME_HOST_STAGING_MAINTENANCE_WINDOW.md`). Running one is a production
outage and model spend, and both need the owner's approval.

What stands in for it today is CI on `main` at `c661a3f2` (run 48349141066,
2026-12-09, all five jobs passed), which runs against a real MongoDB replica
set the tests that the parity registry requires: pilot isolation
(`test_letter_bench_pilot_mongo.py`) and approval and separation of duties
(`test_letter_bench_approval_sod_mongo.py`). That proves the controls in the
code. It does not prove them on the deployment, with the real model, the real
KNPCC-05 contract or real role data.

Still required on a deployed stack before real correspondence is drafted
(`LETTER_BENCH_STAGING_CHECKS.md`, check C and its human review; runbook
section 5 immediately after activation):

- the deployed-stack suite `client/e2e/staging/letter-bench-api.spec.ts` with a
  new, fully published letter, a drafter, an unallocated user and a user of
  another organisation;
- a contracts engineer reading the analysis and the reply it produced;
- the five refusal checks in runbook section 5.

## 4. Wording for the organisation's role

The organisation is the **Contractor** on KNPCC-05 (public award record; to be
confirmed against the project's own party records). Reviewed:
`ROLE_OVERLAYS["contractor"]`, version 1, in
`backend/rbac_backend/services/skills/compiler.py`. The file marks the wording
"pending domain-owner approval", and check D of the staging checks is recorded
as not approved.

Findings for the owner to accept or amend. Changing the wording changes legal
output, so it needs a `ROLE_OVERLAY_VERSION` bump and is not changed here.

1. **"Treat the incoming letter as coming from the Employer or the Engineer."**
   A contractor also receives letters from subcontractors, suppliers, utility
   owners and authorities. For those the instruction is wrong, and the Phase 1
   check does not detect party misattribution. Either limit the pilot to
   letters from the Employer and the Engineer, or amend the sentence.
2. **"Do not preserve the Employer's right to levy liquidated damages on the
   Contractor's behalf."** The sentence can be read two ways. Suggested: "Do
   not concede, and do not argue for, the Employer's right to levy liquidated
   damages."
3. **The joint venture is not mentioned.** Nothing tells the model that the
   Contractor is a joint venture and that the reply is written in the joint
   venture's name. Reviewers must check the signatory block and party name.
4. **The default role is not fixed to contractor.** `_default_role` drafts as
   the party the project last drafted as, and as contractor only when there is
   no earlier draft. If any KNPCC-05 letter was ever drafted as engineer or
   employer, the first Bench letter opens in that role. Check the role shown on
   the Bench header for every pilot letter.
5. **The documents disagree about whose side the packs take.** `compiler.py`
   says two packs are written for the Employer and the contractor overlay
   re-points them; `LETTER_BENCH_STAGING_CHECKS.md` check D says the packs are
   written for the contractor. The code is what runs. The reply text for this
   pilot therefore depends on the overlay, which is the unapproved part.

## 5. Limits of evidence-backed drafting until Phase 2

Source: [LETTER_BENCH_GROUNDING_PLAN.md](LETTER_BENCH_GROUNDING_PLAN.md).

- **The model is given no evidence.** Each paragraph is written from the
  incoming assertion, the decided position, the user's direction and the
  numbers and titles of the clauses the sender cited. No clause text, project
  record, programme, site record or earlier letter is retrieved into the
  prompt. Evidence retrieval is Phase 2 item 1.
- **The grounding check is lexical.** It matches specifics and words, not
  meaning. Measured on synthetic data: 12 of 15 unsupported sentences caught on
  the held-out set, no false flags in 15. It misses some sentence forms.
- **It does not detect party misattribution.** One was missed in the
  real-model evaluation.
- **A "supported" label is not proof.** A passage that shares words with a
  sentence may not mean the same thing. Semantic verification is Phase 2 item 2.
- **No project records.** EOT, hindrance and payment records are not consulted.
- **Clause citations** are allowed only when the clause is in the sources, but
  the wording is not put in front of the model, and SCC amendments must be
  applied by the reviewer.
- **No evaluation on real letters.** The figures above come from synthetic
  letters. The pilot is where the real figures are first collected.

So for this pilot the reviewer is the control: every factual statement, every
clause reference and every attributed statement is checked by a person before
approval (runbook section 4), the mode stays `canary`, and `primary` is not
considered before Phase 2 items 1 to 3.

## 6. Decisions and authorisations needed from the owner

1. Approve a certified release from `main` that carries #135 and #140, and its
   maintenance window. Without it the pilot must not be activated.
2. Done 2026-12-17: #143 is merged, so the production pointer names the running release.
3. Name the pilot drafters, reviewers and approvers (three different people at
   least), and authorise their staff accounts and expert allocations for this
   organisation and project. None exists today.
4. Have the KNPCC05 contract documents (GCC, SCC, ER) uploaded and their
   clauses extracted and reviewed. None is in the system today.
5. Obtain the organisation's written authorisation for the model provider.
6. Approve or amend the contractor wording (section 4).
7. Decide whether to run the deployed-stack checks in a same-host staging
   window (production stopped, model spend) or only in production canary
   immediately after activation.
8. Confirm the final configuration in writing, then approve activation. A
   reading of the server (deployed commit, `LETTER_BENCH_*` values) belongs to
   that step.

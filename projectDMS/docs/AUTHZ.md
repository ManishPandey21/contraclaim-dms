# Authorization — The Canonical Pattern

> One authorization model, deny-by-default. This document is the single source of
> truth for how to authorize a request in the backend. It was produced by the
> Week-1 authorization-consolidation work.

## Single sources of truth

| Concern | Component | Notes |
|---|---|---|
| **Permission (RBAC)** | `PermissionService.user_has_permission(...)` | The only place permission truth is computed. |
| **Tenant scope** | `ScopeService.is_client_scope_allowed(...)` | Deny-by-default org/project membership. |
| **Subscription/entitlement** | `EntitlementService.check_permission_entitlement(...)` | Gates features by plan. |
| **Orchestrating gate** | `PolicyService.authorize(...)` | Combines all three + emits an audit event. |

Everything funnels through these. Do **not** query `db.roles` directly, re-implement
scope checks, or invent per-router authorization logic.

## Decision guide — which tool do I use?

| Situation | Use | Behaviour |
|---|---|---|
| A scoped or mutating endpoint (create/update/delete, or anything tied to an org/project/document) | `await PolicyService.authorize(user, perm, organization_id=..., project_id=...)` or `authorize_document(user, perm, document)` | Raises `403`; checks permission **+ entitlement + scope**; **audits**. |
| A permission-only gate with no tenant scope (e.g. a global admin read) | `Depends(require_permission("perm"))` | Raises `403`; superadmin bypass; audits. |
| A list endpoint that must return only in-scope rows | `build_scope_query(user, ...)` to build the Mongo filter | Returns a query; never returns out-of-scope rows. |
| A boolean check to drive conditional logic (not a hard gate) | `await PolicyService.has_permission(user, perm)` | Returns `bool`; superadmin bypass; admin perms satisfy sub-perms. |

`AuthorizationService.has_permission(...)` is an acceptable boolean predicate where a
controller already holds an `AuthorizationService` (it delegates to
`PermissionService` and emits a permission-check audit). Prefer
`PolicyService.has_permission` for new code.

## Canonical examples

**Scoped mutation (the default for write endpoints):**
```python
@router.post("/documents", response_model=Document)
async def create_document(payload: DocumentCreate,
                          current_user: CurrentUser = Depends(get_current_user),
                          policy: PolicyService = Depends(get_policy_service)):
    await policy.authorize(
        current_user, Permissions.DOCUMENT_UPLOAD,
        resource_type="documents",
        organization_id=payload.organization_id,
        project_id=payload.project_id,
    )
    ...
```

**Document-bound action:**
```python
document = await service.get_document_by_id(id)
await policy.authorize_document(current_user, Permissions.DOCUMENT_DOWNLOAD, document)
```

**List endpoint (scope by query, not by post-filter):**
```python
query = build_scope_query(current_user, organization_id=org, project_id=proj)
cursor = db.documents.find(query)
```

**Permission-only gate (no tenant scope):**
```python
_: bool = Depends(require_permission("dms.report.view"))
```

## Role lifecycle: a deleted role grants nothing

`RoleService.delete_role` is a soft delete (`is_active=False`, `deleted_at`,
`deleted_by`). The document stays: it is hidden from listings and still readable by
id (behind `roles:read` + `can_view_role`) for history and audit.

Readable is not effective. `PermissionService` resolves every `users.roles` entry
through `_load_role`, and a role whose `is_active` is `False` contributes **no
permission, no wildcard and no role name** to `user_has_permission`,
`get_user_permissions`, `get_effective_permission_names` or `check_resource_access`
(`role_is_active`; a document without the flag predates soft delete and is active).
System roles are referenced by their key (`users.roles: ["superadmin"]`) and
name-based decisions (superadmin bypass, scope, role manageability) read
`CurrentUser.roles`, so the principal itself drops references to inactive roles:
`get_current_user` and `resolve_stored_principal` both build it through
`_without_revoked_roles`. A bare key with no role document is kept, as before.

`delete_role` sets every holder's `user_jwt_min_iat` and then drops their cached
grant, like every other role mutation. A cached grant stores `computed_at`, stamped
before its roles were read. A hit is served only if it is strictly newer, in whole
seconds, than `user_jwt_min_iat`. That way a check that read the roles just before
a deletion cannot write back a grant that outlives it. There is no second lifecycle
flag and no reactivation API. `DataInitializer.initialize_roles` (reached
only through `SetupService`) rewrites `is_active` from `DEFAULT_ROLES`, so re-running
setup would reactivate a deleted system role.

Build cache keys with `permission_cache_key(user_id)` only. The key moved off
`user_perms:{id}` in R-A9B so entries computed before the fix are never read.

## Authority changes are announced before they are written (R-A9D, D4-B)

`user_has_permission` serves a cached grant for up to `PERMISSION_CACHE_TTL_SECONDS`
(one hour). Every mutation that changes someone's authority - `RoleService`
`update_role`, `delete_role`, `update_role_permissions`, `add_permission_to_role`,
`remove_permission_from_role`, and a `roles` change in `UserService.update_user` - uses
the three functions in `services/permission_service.py`:

1. **`begin_authority_change(user_ids)` before the write.** It sets
   `authz_change_pending:{id}` for every affected user (role holders, legacy spellings
   included). While that marker exists no cached grant is served and no new one is
   written. If the holders cannot be read, the store is configured but unreachable, or a
   marker cannot be written, it raises `AuthorityChangeUnavailableError` and **the
   mutation is not made**: the role routes answer 503 through `RoleServiceError`, the user
   route through the domain-error handler.
2. **The write.**
3. **`complete_authority_change(user_ids)` after it**: `user_jwt_min_iat`, then the cached
   grant, then the marker, in that order. If any step fails the marker stays. It lives
   `AUTHORITY_CHANGE_PENDING_TTL_SECONDS`, longer than any entry that could predate the
   change, so a failed invalidation costs cache bypass, never stale authority. A write
   that matched nothing calls `cancel_authority_change` instead.

A deployment with no runtime Redis has no permission cache, so there is nothing to
announce and the mutation proceeds. `test_authority_cache_invalidation_fail_closed.py`
pins every branch; do not add a role or user mutation that bypasses these three calls.

## System administration is nobody's alias (R-A9D, F-A9B-2)

`system:admin` ("Full system administration", non-delegable) gates the platform-wide
`/api/admin/legal-words`. It is declared as no canonical permission's legacy name, in the
backend `LEGACY_PERMISSION_ALIASES` and the client `PERMISSION_ALIASES` alike. Holding
`dms.admin`, `billing.plan.manage` or any `subscription.*` administration does not satisfy
it, and holding it does not satisfy them. It is reached only by holding it (only a Super
Admin can grant it), a `*` wildcard, or the Super Admin principal.
`test_system_admin_authority_contract.py` pins this at the resolver and at the route.

## SSO default role (R-A9D)

`OIDC_DEFAULT_ROLE` becomes the stored role of every newly provisioned SSO user, and Super
Admin authority is name-based (ADR 0001). `oidc_service.resolve_default_role` therefore
refuses provisioning unless the setting is a canonical key (no alias, case or spacing
variant), not `superadmin`/`superuser`, and names exactly one active, non-system-scoped
role document; the production config gate refuses the unsafe spellings before startup.

## Role documents are aligned to the release contract by an explicit operation (R-A9D/R-A9E)

`services/role_contract_alignment.py` brings the `orgadmin` and `projectadmin` documents
to this release's `DEFAULT_ROLES` contract, and touches nothing else: no user write, no
other role, no creation, no reactivation, nothing for an organisation-bound document. It
is a cutover step, **not** a catalogued migration: it must not run unreviewed on
`migrate_database --apply`, and a catalogue entry would expire the proven fresh-install
and upgrade-path evidence. Run `python -m rbac_backend.scripts.align_role_contract`
(inspect) and then `--apply`, which prints the report and proves a second apply is a
no-op.

Every permission it looks at falls into exactly one of three classes, and the report
names all three:

- **canonical additions** — in the release definition of the role and not held;
- **owner-approved removals** — `OWNER_APPROVED_REMOVALS`, which is
  `billing.plan.manage` for `orgadmin` and `projectadmin` and nothing else (owner
  decision F-A9D-1, R-A9E: it gates the platform-wide plan catalogue, and
  `PolicyService`'s billing branch allows it with no tenant scope). A listed permission
  that the role's own release definition contains is refused, not removed;
- **everything else the document holds outside the contract** — `billing.plan.view`,
  `roles:assign`, `drafting.*` and the rest are **preserved and reported**. The decision
  is deliberately not generalised into "remove every production-only permission", and no
  role outside `ALIGNED_ROLE_IDS` is touched at all.

An addition can only make a cached decision briefly more restrictive. A removal is a
**revocation**, so it carries the D4-B contract: the operation reads the role's holders
(by id and by legacy spelling, both of which receive this document's permissions),
announces the authority change before the write and invalidates it afterwards. If the
holders cannot be read, or the announcement cannot be made, the role is **not changed at
all** — the alignment fails closed rather than leaving a revoked grant readable for a
cache TTL.

## Role references: one resolver for tier, permissions and the audit

A `users.roles` entry is resolved by `core/role_reference.py::resolve_role_reference`
and nothing else. The principal (`_without_revoked_roles`, which decides the tier the
account carries) and `PermissionService._load_role` (which decides whose permissions
apply) both call it, so an account can never again have a role's tier without its
permissions, or the reverse. `scripts/system_role_audit.py` embeds a byte-identical copy
(pinned by `test_role_reference_single_definition.py`) and fails when the running image's
copy classifies any reference differently.

- A reference equal to a role document's `_id` resolves to that document.
- Otherwise the key the principal carries for it (`normalize_role_key`: `ROLE_ALIASES`,
  else the lowercased reference) is tried ONE hop: a legacy spelling such as
  `organization-admin` resolves to the `orgadmin` document and receives exactly its
  permissions, and `DocController` resolves to `doccontroller`. It resolves only if no
  other role document carries the reference as its exact name; otherwise it is ambiguous
  and grants nothing.
- A reference contributes to the name-based grants (`users:create`, `users:read`,
  superadmin `*`) exactly the key the principal carries. `permission_service`'s wider
  `_normalize_role_name` table applies to role document display names only.
- Role mutations reach every holder the resolver would give the role to: cache
  invalidation and holder counts match legacy spellings as well as the id. No role may
  be created or renamed so its name spells another role - a legacy spelling of a canonical
  key, or an existing role's key (400, every actor; re-sending an unchanged name is not a
  rename), because such a lookalike would make every holder of that spelling, in every
  organisation, ambiguous. Non-superadmins also may not use a `superadmin`/`superuser`
  key as a name.
- An alias of a system role (`super-admin`) never loads the system document. The
  principal still carries `superadmin` by name (ADR 0001); assignment stores the canonical
  id, and the audit fails the stored alias.
- A deactivated target, reached directly or through an alias, revokes the reference: no
  permission, no role name, no tier.
- Anything else grants nothing. There is no second hop, no lookup by name, and no link to
  permission aliases, which resolve separately (next section).

New writes never store a legacy spelling: `routers/users.py::_resolve_assigned_roles`
stores the resolved document's `_id`. The audit WARNs for a stored legacy spelling only
when authorization really resolves it to an active non-system canonical document.

## Legacy permission aliases translate a name; they never create authority

`LEGACY_PERMISSION_ALIASES` declares, per canonical permission, the legacy names
that used to gate the same capability; `LEGACY_LABEL_ALIASES` holds one-to-one older
spellings (`orgs:view` = `organizations:read`). `equivalent_permissions` is the
only function that reads them:

- A **canonical holder passes a legacy route gate** its alias names
  (`dms.task.manage` passes `require_permission("projects:update")`).
- A **stored legacy name passes each canonical check that declares it**
  (`projects:update` in a role passes `dms.project.manage`).
- **Nothing is transitive.** Canonicals sharing a legacy alias are not equivalent
  (`dms.task.manage` does **not** pass `dms.project.manage`), and legacy names
  sharing a canonical are not either (`projects:create` does not pass
  `projects:delete`).

So a legacy route dependency is coarse by design; the canonical
`PolicyService.authorize(...)` behind it is the precise gate. Do not pre-expand a
name before calling `user_has_permission` - that re-creates the second hop
(R-A9B: it let `billing.plan.manage` reach `dms.admin`).
`test_permission_alias_contract.py` holds the matrix over every shared alias.

## The authorised scope must bind the record you then load (Contract Master v1)

Authorising against a scope *the caller names* and then loading a record *by id
alone* is an IDOR: the gate answers "may this user act in X?" and the load acts on
whatever the id points at. The Contract Master reconciliation routes
(`/contract-master/reconciliation/candidates/{id}/claim|adjudicate|promote`) did
exactly this until the policy-scope fix; a manager of X could claim, adjudicate and
promote a candidate of Y.

- The organisation passed to the service is the one the route authorised, and the
  service loads - and updates - with it:
  `scoped_candidate_filter(candidate_id, organization_id)` in
  `services/contract_migration_reconciliation.py`. Never load by id and compare the
  organisation afterwards, and never take the organisation from the body or the row.
- A record in another organisation is **404, identical to a missing one**
  (`CandidateNotFound`, "reconciliation candidate not found"), not a 403 that
  confirms it exists.
- Derived authority tokens are minted only by their helper:
  `AuthorizedContractScope` comes from `authorize_contract_scope(...)`, which runs
  `PolicyService.authorize` and then proves the (organisation, project) pair.
  `AuthorizedContractScope.for_tests` is test-only and a static guard
  (`tests/test_contract_master_evidence_scope.py`) fails on any production use.
- Contract evidence search is project-specific: it needs the CL-4A selection
  (`Depends(active_scope)`), the body's project must BE the selected one, and nothing
  is inferred from the body or the account (400 `selection_required` / 403
  `context_forbidden`, superadmin included); never `str(None)`.
- **Organisation membership is not authority over another project's record.**
  `PolicyService.authorize(..., project_id=None)` is true for any member of the
  organisation, a Project Admin included, so a record with a project must be
  authorised at that project. For reconciliation candidates the trustworthy anchor is
  `candidate.project_id` or the canonical Document's own `project_id` (they must
  agree, and the project must be in the organisation);
  `session_evidence` and `scope_hint` are evidence, never authority
  (`services/contract_candidate_authority.py`). No anchor, or an act that creates
  organisation-wide authority, needs `ScopeService.has_organization_wide_scope` -
  the same rule `is_client_scope_allowed` uses for unassigned project reach.
- **A permission cannot express organisation tier here.** Project Admin's seeded role
  carries `dms.admin`, which `PolicyService.has_permission` accepts for every
  `dms.*` check, and legacy aliases give `dms.contract.catalogue.browse` to Project
  User - so `ORG_TIER_ONLY_PERMISSIONS` does not survive to the policy. Measured
  against the real seeds on 2026-09-24.

## ContraClaim staff reach a client only through an expert allocation

A staff account (`account_type=contraclaim_staff`) has no organisation and no
project list, and usually a custom role referenced by id. None of the role-name
tiers in `authorize_scope` / `build_scope_query` apply to it. Its whole tie to a
client is an `expert_allocations` row: organisation, project (or none for the
whole organisation), status, optional dates, and `permissions_granted`.

`ScopeService.has_expert_allocation` is the one reading of that row:

* the account must be staff, the allocation `active` and inside its dates;
* an organisation must be named; on a check of one record (`record_bound`, and always
  with `explicit_only`) an allocation made for a project says
  nothing about a record that has no project;
* the role must hold the permission as well: `PolicyService.authorize` checks
  `has_permission` first, so an allocation never makes up for a role.

Where it is consulted:

| Caller | Rule |
|---|---|
| `PolicyService.authorize`, `drafting.*` | Client scope for `drafting.request.create` / `drafting.skill.read`, otherwise the allocation. A staff account without client scope is admitted to those two by an allocation that grants them |
| `PolicyService.authorize`, `dms.*` (client DMS) | Client scope, otherwise an allocation that **names the permission itself** (`explicit_only`): `*` and `assignment_role` grant nothing outside drafting |
| `AuthorizationService.check_letter_access` | When `authorize_scope` refuses a staff account, the action is judged by its drafting permission instead of the client one: read `drafting.request.view`, update/write `drafting.draft.edit`, and the submit / approve / complete transitions by the stage permission the route names (`staff_permission`). `delete`, and an `admin` action that names no permission, are refused |
| `AuthorizationService.build_letter_query` | A staff account with no client scope lists the letters of the allocations that grant `drafting.request.view`; request filters only narrow |

The tenant-context routes (`core/tenant_context.py`: Documents, Contract Master,
registers) answer membership with `is_client_scope_allowed`, which a staff account
never passes. `resolve_active_scope` therefore also admits a staff account to the
project a live allocation names, or to any project of an organisation it is
allocated to as a whole (`_staff_allocated`); an allocation made for one package,
letter or drafting request does not open the project. Selecting is not permission:
each route still asks `PolicyService` for the permission of its action, which the
allocation has to name, so a drafter allocated with `dms.document.view` reads
documents and cannot reach a register its allocation does not name. Contract
Master is not opened by this: `ContractService` still judges scope by client
membership and refuses a staff account with 403. Document
listings for staff are bounded by `AuthorizationService._staff_document_query` to
the allocations that grant `dms.document.view`; fields stored on the staff user row
grant nothing. `tests/test_staff_selection_scope.py` pins this. In practice a client
user starts the request (`drafting.request.create`); staff work on the letter it
creates.
`tests/integration/test_letter_bench_staff_allocation_mongo.py` pins all of this
with accounts shaped like the pilot's.

### Managing allocations

The Staff and Expert Allocations screen (`/admin/staff-allocations`) is the one
place allocations are made and changed; `AllocationService` is the only writer.
It adds no second authorization model: the rows it writes are the rows
`ScopeService` reads, and nothing on the screen is a check.

| Route (`/api/rbac-monetization/expert-allocations…`) | Gate |
|---|---|
| `GET` (listing), `GET /options`, `GET /{id}/history` | `drafting.request.assign` with no organisation named: a Super Admin or a holder of `drafting.admin` (the ContraClaim Drafting Manager role) |
| `POST` | step-up `expert_allocation.manage`, then `drafting.request.assign` for the organisation and project the allocation names |
| `PUT /{id}` | step-up `expert_allocation.manage`, then `drafting.request.assign` with no organisation named, checked before the row is read |

What the writer refuses, so that a stored row means what the administrator meant:

* an account that does not exist, is disabled, or is not `contraclaim_staff`;
* an organisation or project that does not exist, or a project of another organisation;
* no permission, `*`, `drafting.admin`, `dms.admin`, or a name outside the drafting
  and client-DMS catalogues (the only two domains in which an allocation is consulted);
* an end date before the start date, or already past at creation;
* a second standing allocation (active or suspended, not past its end date) for the
  same account, organisation and project: revoking one would otherwise leave access;
* any change to a revoked allocation (a new one is created instead);
* suspending or revoking without a reason.

Dates are stored as dates. Before this they were stored as text, which the access
check never matches, so a dated allocation gave no access at all. One allocation
names one project or the whole organisation (`project_id` null); several projects
are several rows, each with its own role, permissions, dates and status. The
service roles `approver`, `contract_expert` and `contract_manager` imply no
permission: an allocation in one of them grants only what it names (the older
`drafter` / `reviewer` / `senior_reviewer` / `drafting_manager` keep their implied
reading only for a row with an empty permission list, which this writer no
longer creates). The listing's `state` (`active`, `held`, `scheduled`, `suspended`,
`expired`, `revoked`) describes a row to a person; `ScopeService` alone decides
access. Each write emits an `expert_allocation.*` audit event with the row before
and after, and the history route reads those events back.

Separation of drafter, reviewer and approver is enforced per letter by the
approval chain (`test_letter_bench_approval_sod_mongo.py`), not by the allocation.

### Represented party of a project

`project_engagements` holds one record per organisation and project record: the
contractual party that organisation's work on the project is done for
(`contractor`, `employer`, `engineer`, `subcontractor`, `other`), its name, whether
the organisation is that party or advises it, the capacity in which it acts, and
the usual author and recipient of its correspondence. It is stated by a person.
Nothing derives it from a job title, an organisation's name or a role, and an
unset record reads `state: "not_set"` with every field null. An allocation of
ContraClaim Staff has no record of its own: staff working in a project's records
work for the party that project's record names.

**It is not authorization.** No gate, scope query or allocation reads it, and it
is kept outside both knowledge graphs. `EngagementService.context` assembles it,
for an account the route has already authorised, for analysis and drafting to read.

| Route (`/api/engagements…`) | Gate |
|---|---|
| `GET /represented-party`, `GET /context`, `GET /represented-party/history` | `dms.document.view` for the organisation and project: whoever may view the project's documents (a member, or staff whose live allocation names that permission) |
| `PUT /represented-party` | role `orgadmin` or Super Admin (`engagement_service.SETTER_ROLE_KEYS`), then `dms.project.manage` for the organisation and project. A change to a set record needs a reason and is refused against a stale revision |

Each setting and change emits `engagement.represented_party_set` /
`engagement.represented_party_changed` with the record before and after.

### Conflict-of-interest hold on allocations

`ConflictOfInterestService` looks, before an allocation is stored as live and
again when a suspended one is resumed, for another standing allocation of the
same person on a record of the **same real project** whose represented party
**may oppose**. If it finds one the allocation is stored with
`conflict_review.state = "held"`; `ScopeService.active_expert_allocations` (the
one reader behind every staff access decision) excludes a held row, so it gives
no access, appears in no navbar scope and reads `state: "held"` on the screen.
Suspending and resuming it does not lift the hold.

* *Same real project.* A project record belongs to one organisation, so two
  clients on one real project hold two records with different ids; a check on
  project id alone can find nothing. Records are the same real project when a
  Super Admin has linked them (`real_project_links`, relation
  `same_real_project`, links chain), or when they carry an identical contract
  code (`contract_master.contract_code`) or project code (`projects.projectCode`),
  compared on letters and digits only and ignored under four characters. A code
  match is a reason to look: a `not_the_same_project` link silences it for that pair.
* *May oppose.* The represented parties differ, or either is not set.
* *Organisation-wide allocations* are compared on every active project of the
  organisation, at the time of the check.
* *Already live.* A conflict that appears later (a link is made, a party is set
  or changed, `POST /conflict-of-interest/reassess`) on an allocation already
  at work holds it as well: the newer of the two allocations loses its access
  until the review, and the older keeps working
  (`HOLD_ALLOCATIONS_ALREADY_LIVE = True`; `False` would only flag it). Nothing
  runs at deployment: existing allocations are looked at only on one of those
  three events.

The review belongs to a Super Admin (`REVIEWER_ROLE_KEYS`), never the person
concerned. Both decisions need a written reason; approval also needs the
confidentiality safeguards and the clients' consent. Approval releases the hold
for those two records and those parties only, and is stored with the notice that
it overrides no confidentiality obligation and gives no access to another
client's information. Rejection revokes the allocation. Revoking a held
allocation withdraws its review.

**Confidentiality of the hold itself.** A conflict names two clients to each
other. Its basis is stored in `conflict_reviews`, not on the allocation; the
allocation routes return only `conflict_review: {state, raised_at, decided_at}`;
`conflict_of_interest.*` audit events carry no organisation, and the
`expert_allocation.revoked` event of a rejection says only that the review was
not approved. Setting a represented party reports nothing about any review.

| Route (`/api/conflict-of-interest…`) | Gate |
|---|---|
| `GET /reviews`, `GET /reviews/{id}`, `GET /project-links` | Super Admin |
| `POST /reviews/{id}/decision`, `POST /project-links`, `POST /project-links/{id}/remove`, `POST /reassess` | Super Admin, then step-up `conflict_of_interest.review` |

`tests/integration/test_letter_bench_staff_allocation_mongo.py` pins both sections.
An allocation that names more than one stage-signing permission is accepted and
reported (`stage_signing_conflict`) so the administrator sees it. The Letter
Bench rollout settings (canary organisation, project and users) are untouched: an
allocation does not open the Bench to an account the rollout does not name.

**Letters, tasks, reports and concerns follow the selection (CL-4B).** These
modules are older than the navbar and are opened from notifications and task
links, so they read the selection through the same module with two rules of
their own (`ActiveScope.require_visible`, `ActiveScope.require_target`):

| Request | No selection ("All") | Organisation selected | Project selected |
|---|---|---|---|
| List (`GET /letters`, `/tasks`, `/tasks/board`, `/concerns/`, report preview and download, audit export and review queue) | bounded by the caller's own scope, as before | pinned to that organisation | pinned to that project |
| Read one record | as before | 403 `context_forbidden` if it is in another organisation | 403 `context_forbidden` if it is in another project |
| Create, edit, assign, re-thread, submit, approve, complete, comment, delete | 400 `selection_required` | 400 `selection_required` for a record in a project; allowed for a record that belongs to the organisation and to no project | allowed for that project only, 403 `context_forbidden` otherwise |

A filter in the request may narrow the selection and never leave it (403). The
route's own authorisation still answers first: a record the caller may not read
keeps the answer it had, so the selection reveals nothing about it. Letters,
tasks and concerns use `correspondence_scope`, which also lets a staff account
allocated to a single letter, package or drafting request select that item's
project; reports use `active_scope`. Not bound: the drafting-run routes
(`/letters/{id}/drafting/...`), the Letter Bench routes and arbitration.

The concern routes called two `AuthorizationService` methods that did not exist
(`build_concern_query`, `check_concern_access`), so listing, reading, editing and
deleting a concern answered 500. They exist now: the list is bounded by
`build_scope_query`, a single concern by `authorize_scope` and the `concerns:*`
permission of the action, and a new concern is stored in the selected
organisation and project (the page sends neither).

**Navbar lists.** `GET /api/organizations` and `GET /api/projects` answer client
membership, so they refuse a staff account. Its navbar is filled from
`GET /api/rbac-monetization/expert-allocations/my-navigation-scope`
(`ScopeService.staff_navigation_scope`): the organisation of each live allocation,
and the project it names or, for a whole-organisation allocation, that
organisation's active projects. The route answers about the caller only and takes
no parameter. It returns names to choose from, not an entitlement: selecting one
grants nothing, and "All Organisations" / "All Projects" in the navbar is the
absence of a selection (no `X-Org-Id` / `X-Proj-Id`), never a wider scope.
The letter workflow's Initiate New Letter form reads the same lists for a staff
account (and offers the signed-in account as the drafter), instead of calling
`/organizations` and `/users`, which refuse it.

**Letter Bench availability hint.** `GET /api/letters/bench/availability` answers
for the caller's own organisation. A staff account has none, so it may name the
organisation it works in (`organization_id`, the navbar selection) and is
answered for it only when one of its own live allocations names that
organisation; Super Admin may name any. Anyone else is answered for their own
organisation whatever they name, so the canary allow-list cannot be probed. The
hint decides only whether the screen is shown: every Bench route still checks the
letter's own organisation, project and the caller against the rollout lists.
Pinned by `test_letter_bench_pilot_mongo.py`
(`test_a_staff_drafter_with_no_organisation_sees_the_bench_where_it_is_allocated`).

**Contract evidence.** The contract evidence universe
(`resolve_authorized_project_universe`) is the set of contract documents whose
clause text may reach a draft. For a client account it is decided by membership
(`authorize_scope`), as before. A staff account belongs to no client, so it is
admitted only where its role holds `dms.document.view` and a live allocation for
that organisation and project names it; a wildcard or an assignment role grants
nothing. Pinned by `test_letter_bench_staff_allocation_mongo.py`.

**Authorising clauses for AI.** `POST /contracts/{id}/clauses/authorise`
authorises every current clause of one contract document. It needs
`dms.contract.clause.create` in the document's scope **and** a Super Admin, a
reason of at least ten characters, and a document that may publish. Staff
accounts cannot reach it. Pinned by
`test_contract_clause_document_authorisation_mongo.py`.

**Structure of a conditions-of-contract file, and a project's order of
priority.** One uploaded file can bind the General Conditions, several parts
of the Special Conditions and their schedules, so a clause is not classified
by the file it came from. All routes hold the document (or the item) to the
navbar selection.

| Route | Needs | Effect |
|---|---|---|
| `POST /contracts/{id}/structure/propose` | `dms.contract.clause.create` and `dms.ai.contract_processing.run` | Reads the stored page text and keeps a *proposed* section map and item list. Changes no clause record. Refused once a structure is confirmed. |
| `GET /contracts/{id}/structure` | `dms.contract.clause.read` | The stored map, the Special Conditions items, clause counts per section. |
| `POST /contracts/{id}/structure/confirm` | `dms.contract.clause.create` **and** a Super Admin, reason of ten characters or more | Confirms the proposal, or a corrected map sent with the request. Every clause record of the document then carries `contract_section`, `special_conditions_part`, `excluded_from_ai`; cover and contents lines lose any AI authorisation. Audit `contract_structure.confirmed`. |
| `POST /contracts/{id}/structure/rebuild-general-conditions` | `dms.contract.clause.create` **and** a Super Admin, reason of ten characters or more | Needs a confirmed structure. Reads the General Conditions pages of the stored PDF by word position (margin titles kept apart from the wording) and writes one clause record per printed number (`text_reader: margin_layout`, `margin_title`). Earlier records that start on those pages are retired (`is_current: false`, `retired_by_reader`), never deleted; a record a person edited or verified is neither overwritten nor retired. Nothing is authorised for AI by this step; a clause whose start the page does not settle carries `start_needs_review` and `human_review_required`. Refused with 409, changing nothing, when the file is not stored, has no text layer, or is not printed with a margin-title column. A later re-index of a document whose structure is confirmed rewrites no clause record at all (see below). Audit `contract_structure.general_conditions_rebuilt`. |
| `POST /contract-structure/items/verify` | `dms.contract.clause.create` **and** a Super Admin, reason | Confirms or corrects what one Special Conditions item does to a General Conditions clause. An item whose effect the document does not state cannot be verified until a person states it. Audit `contract_structure.item_verified`. |
| `GET /contract-structure/precedence-profile` | `dms.contract.clause.read` | The selected project's order of priority and discipline rules. |
| `PUT /contract-structure/precedence-profile` | `dms.contract.master.manage` **and** a Super Admin, reason | Records the order of priority as the project's contract states it (the contract's own markers, gaps kept) and which part of the Special Conditions each discipline reads. Refused with 409 once the order is confirmed: an order in force is changed only through a proposal (below). Audit `contract_structure.precedence_profile_saved`. |


#### Decision documents (awards, judgments, orders, settlements, determinations)

`routers/decision_documents.py`, `services/decision_documents.py`. No screen yet.
Owner's decisions of 26 December 2026. Recording that a held document is a
decision establishes nothing: its source is verified by a different person
before anything read from it may be relied on, and nobody, the Super Admin
included, can turn a party's assertion into a finding.

Every route needs the navbar's organisation and a named project, and
`dms.document.view` for that project. On top of that the role decides:

| Kind | May classify, verify the source, withdraw, record a later order |
|---|---|
| Arbitral Award, Court Judgment, Court Order, Binding Settlement | Super Admin; Organisation Admin of that organisation |
| Engineer's Determination | Super Admin; Organisation Admin of that organisation; Project Admin |

A ContraClaim Staff allocation is not one of these roles.

| Route | Beyond the role | Effect |
|---|---|---|
| `GET /decision-documents` | none | The project's decision documents. |
| `GET /decision-documents/{id}` | none | One record with its history. |
| `POST /decision-documents` | issuing authority, case reference, two or more parties, decision date, reason | Records the classification as `classified_unverified`. 404 for a document not held for the project. 409 for the same document, the same file content, or the same kind, authority, reference and date. Audit `decision_document.classified`. |
| `POST /decision-documents/{id}/verify-source` | a different person from the classifier; method and note | `source_verified`. 409 when the stored file changed since classification. Audit `decision_document.source_verified`. |
| `POST /decision-documents/{id}/withdraw` | reason | `withdrawn`; the record and history are kept. Audit `decision_document.withdrawn`. |
| `POST /decision-documents/{id}/character` | `finality` (interim, final, not_stated), `binding` (binding, non_binding, not_stated), reason | Records what the document itself states. Both may also be given at classification, at upload (`decisionFinality`, `decisionBinding`) and when a proposal is confirmed. 409 when nothing changes or the record is withdrawn. Audit `decision_document.character_recorded`. |
| `POST /decision-documents/{id}/subsequent` | a later, source-verified decision of the same project; effect and note | Records a stay, modification, challenge, setting aside, supersession, upholding or lifting of a stay and sets the legal status (`in_force`, `stayed`, `modified`, `under_challenge`, `set_aside`, `superseded`). A stayed, set-aside or superseded decision is not eligible for reliance. Audit `decision_document.subsequent_<effect>`. |

**Proposed by the system.** While a document is processed, a letter whose
wording issues a determination is recorded as a proposal
(`services/decision_proposals.py`, collection `decision_document_proposals`,
audit `decision_document.proposed` with no actor). A proposal has no standing:
it classifies nothing and nothing reads it as evidence or for AI reliance. One
per document; a dismissed one is not raised again. Nothing is proposed for a
contract upload or for a document already classified.

| Route | Who | Effect |
|---|---|---|
| `GET /decision-documents/proposals` | `dms.document.view` for the project | Open proposals with the wording that raised each; `include_decided` adds the rest. |
| `POST /decision-documents/proposals/{id}/confirm` | a role that may classify an Engineer's Determination; the same particulars as a classification | Classifies the document as `classified_unverified` by the confirmer; the proposal becomes `confirmed`. 409 once decided. Audit `decision_document.proposal_confirmed`. |
| `POST /decision-documents/proposals/{id}/dismiss` | the same roles; reason | `dismissed`, kept with the reason. Audit `decision_document.proposal_dismissed`. |

**Declared at upload.** `POST /documents` (the ordinary upload, `dms.document.upload`)
takes optional `decisionKind`, `decisionAuthority`, `decisionReference`,
`decisionParties` (repeated, or one field with a party per line or separated by
semicolons), `decisionDate` and `decisionReason`. With a kind, the same role
table applies to the uploader and the particulars and the duplicate of kind,
authority, reference and date are checked before the file is stored: 403, 422
or 409 and nothing is kept. An accepted declaration is recorded as
`classified_unverified` by the uploader, who therefore cannot verify its
source. The upload type stays `incoming` or `outgoing`; the document carries
`decision_declaration` (kind, status, decision id, reason), which says
`not_classified` with the reason if the file itself was refused. Particulars
without a kind are refused, not dropped. No screen offers these fields yet.

#### Passages and findings of a decision document

`routers/decision_findings.py`, `services/decision_findings.py`. A finding
exists only as a verified passage of a source-verified decision; nobody marks a
party's assertion as established. Each passage is one of `party_submission`,
`observation`, `reasoning`, `finding`, `operative_decision`; only the last two
are findings, and a recited submission stays the party's position. Standing
and `ai_reliance` are computed when a passage is read, never stored and never
set: reliance needs the decision's source verified, the decision not stayed,
set aside or superseded, and the passage itself verified.

Every route needs the navbar's organisation and a named project and
`dms.document.view`. Reading needs nothing more. Every write needs the role
that may classify that kind of decision (the table above).

| Route | Beyond the role | Effect |
|---|---|---|
| `GET /decision-documents/{id}/findings`, `GET /decision-findings`, `GET /decision-findings/{id}` | none | Passages with their standing; `target_type` + `target_id` lists those linked to one record. |
| `GET /decision-documents/{id}/finding-candidates` | the role, the decision's source verified, and the caller's own access to the document | Passages picked out of the document's page text by written rules (`services/decision_passage_proposals.py`, `decision_passages.v1`). Nothing is stored and a candidate has no standing; a paragraph reciting a party is offered only as that party's submission. A passage recorded from one carries `origin: system_proposal` and is verified by a different person like any other. |
| `POST /decision-documents/{id}/findings` | the decision's source is verified; kind, wording, page | `recorded_unverified`. 409 for the same wording twice. Audit `decision_finding.recorded`. |
| `POST /decision-findings/{id}/verify` | a different person from the one who recorded or last corrected it; note | `verified`. Audit `decision_finding.verified`. |
| `POST /decision-findings/{id}/correct` | reason | A new revision, `recorded_unverified` again; before and after kept. Audit `decision_finding.corrected`. |
| `POST /decision-findings/{id}/reject`, `/withdraw` | reason | Kept with its history, never relied on. |
| `GET /decision-findings/{id}/link-targets` | the role that may link this passage, and the view permission of the kind asked for (`dms.contract.clause.read`, `dms.claim.view`, `dms.chronology.view`, `dms.evidence_graph.view`; documents and Key Reply Points need `dms.document.view`) | Up to 50 records of the same project to choose from, matched on the words typed (as written, not as a pattern). Clauses only while current and authorised. Used by the screen so nobody types an identifier. |
| `POST /decision-findings/{id}/links` | target in the same project; a clause must be current and authorised; note | A reference to a contract clause, document, claim, chronology event, project event or Key Reply Point. Changes nothing in the record linked to. 404 for a target not held for the project. Audit `decision_finding.link_added`. |
| `POST /decision-findings/{id}/links/{link_id}/remove` | reason | The history keeps the link. Audit `decision_finding.link_removed`. |

Screen: "Decision Documents" (`client/src/pages/DecisionDocumentsPage.tsx`,
`/decision-documents`, offered with `dms.document.view`). It offers every step
and shows the server's answer; it has no control that sets a standing, and it
shows `standing` and `ai_reliance` exactly as the server computed them. The
upload screen (`UploadPage.tsx`, `components/decisions/`) offers the decision
declaration `POST /documents` accepts, one file per declaration.

**The adjudication layer of the graph** (`services/adjudication_graph.py`,
layer `adjudication` in `services/graph_layers.py`). No route writes it. After
every change above, and after a decision's source is verified, its character
or a later decision is recorded, or it is withdrawn, the decision's part of
the graph is replaced from the records: a `Decision` node only while the
source is verified and the classification stands, a `DecisionPassage` node
only for a verified passage (with its kind, standing, `is_finding` and
`ai_reliance` as computed then), `FOUND_IN`, `AFFECTED_BY` (stay, challenge,
modification, superseding, upholding) and `APPLIES` to a clause the authority
graph publishes. The layer fence refuses this writer any label or relationship
of the contract or correspondence layers, and refuses theirs to it; `APPLIES`
only attaches an edge to an existing clause node. Links to documents, claims,
events and Key Reply Points are carried as properties. A graph that is off or
failing never stops the record (the outcome is logged). Existing records are
not published retrospectively: there is no backfill.

#### Governing the order of priority once it is recorded

Service `services/contract_clause/precedence_governance.py`, routes
`routers/contract_precedence.py`, screen: Contract Master, "Document precedence".
Every route needs a project selected in the navbar ("All Projects" is refused
400 `selection_required`) and acts on that project only.

| Route | Needs | Effect |
|---|---|---|
| `GET /contract-structure/precedence` | `dms.contract.clause.read` | The recorded order, whether it is in force, any change awaiting review, the Contract Agreement record, linked documents and the history. |
| `POST /contract-structure/precedence/confirm` | `dms.contract.master.manage` **and** a reviewer (the Super Admin, or an Organisation Admin of that organisation), reason, the revision that was read | Puts the recorded order in force (or records that it was confirmed again). 409 when the revision is stale. Audit `contract_precedence.confirmed`. |
| `POST /contract-structure/precedence/changes` | `dms.contract.master.manage` **and** one of the four proposing roles (below), contractual reference, justification of twenty characters or more | Stores a proposed order beside the one in force. Changes nothing. One proposal per project at a time; supporting documents must be held for the same project. Audit `contract_precedence.change_proposed`. |
| `POST /contract-structure/precedence/changes/{id}/decision` | `dms.contract.master.manage` **and** an approver for the proposer's role (below), reason | Approve: the proposal replaces the order in force as the next revision. Reject: nothing changes. 409 when the order in force moved on after the proposal was written. Audit `contract_precedence.change_approved` / `.change_rejected`. |
| `POST /contract-structure/precedence/changes/{id}/withdraw` | `dms.contract.master.manage`, and the proposer or anyone who may decide it, reason | Closes a proposal awaiting review. Audit `contract_precedence.change_withdrawn`. |
| `POST /contract-structure/precedence/documents` | `dms.contract.master.manage`, note | Links documents held for the project to its order. The order is not changed. Audit `contract_precedence.document_linked`. |
| `POST /contract-structure/precedence/documents/unlink` | `dms.contract.master.manage` **and** a reviewer, reason | Removes a link; the history keeps that it existed. Audit `contract_precedence.document_unlinked`. |
| `POST /contract-structure/precedence/agreement` | `dms.contract.master.manage`; a reviewer for every step except linking the uploaded document | The executed Contract Agreement's own verification record (`contract_agreement_verifications`). Audit `contract_agreement.*`. |

Rules the code keeps, each pinned by `test_contract_structure_mongo.py`:

- **Only a confirmed or approved order is applied.** `read_approved_precedence`
  is the one read used by the clause check (Letter Bench), contract question
  answering (which Claim Bench's assessment and the contract appraisal run on)
  and the arbitration context and clause agent. A recorded but unconfirmed
  order, and a proposal awaiting review, are reported and never applied. A
  project with no approved order keeps the general wording those prompts had.
- **An order in force is never edited in place.** A change needs a contractual
  reference and a justification, and takes effect only on approval.
- **Who proposes and who approves** (owner's decision, 22 December 2026). The
  role is read when the proposal is written and stored on it
  (`proposed_by_role`); the decision stores `decided_by_role`.

  | Proposed by | Approved by |
  |---|---|
  | Project Admin (`projectadmin` on the project) | an Organisation Admin of that organisation |
  | Organisation Admin (`orgadmin` of the organisation) | an Organisation Admin of that organisation, the proposer included |
  | ContraClaim Staff (allocated to the project) | a different ContraClaim Staff member allocated to the project |
  | Super Admin | the Super Admin, the proposer included |

  The Super Admin may approve any proposal. Everyone else acts only inside
  their own organisations and projects: a client account through the navbar
  selection check, a staff account through a live allocation for that
  organisation and project that names `dms.contract.master.manage` (the
  routes admit such a staff account, which the general selection check
  refuses; an allocation made for one letter or package does not count).
  An account in none of the four roles cannot propose, whatever permission
  its role carries. Confirming a recorded order, verifying the Contract
  Agreement and removing a document link are for the Super Admin and for an
  Organisation Admin within their own organisation (owner's decision of the
  same day); a Project Admin and ContraClaim Staff cannot.
- **A staff account is judged project by project.** It may hold allocations
  for several projects in different organisations. Each request is answered
  for the organisation and project it names, from the allocation for that
  project: an allocation elsewhere, or one that does not name the
  permission, gives nothing here.
- **The history only grows.** `contract_precedence_history` receives one row
  per step (recorded, confirmed, proposed, approved, rejected, withdrawn,
  document linked or unlinked, each Contract Agreement step) with the actor,
  the reason and the order as it stood. No route updates or deletes a row.
- **The executed Contract Agreement is its own record.** Confirming the order
  never marks it verified. It becomes verified only when a reviewer records
  a review of an uploaded, linked document, or expressly confirms its relevant
  provisions with a statement; either way the reviewer says whether it changes
  the order. An agreement that changes the order changes nothing by itself: the
  change is proposed and approved like any other. The order in force does not
  wait for the agreement, and prompts say that the agreement is not verified.
- An approved order of priority is part of the arbitration generation hash, so
  a pleading generated under one approved order is not reused under the next.

Rules the code keeps, each pinned by `test_contract_structure_mongo.py`:

- Nothing here is a rule for all contracts. The order of priority and the
  discipline rules are stored per organisation, project and contract; a
  project with none configured gets "contractual review is needed", never a
  default order.
- A proposal has no effect. Only a confirmed structure reaches the clause
  check, drafting, or authorisation; a document whose structure is proposed
  but not confirmed cannot be authorised for AI as a whole.
- An unverified item is never evidence. The clause check names it as
  "not verified"; drafting receives a warning naming the item instead of its
  text.
- Two parts amending one General Conditions clause are reported as two
  answers, never joined and never ranked against each other; which part
  governs depends on the work concerned and is left to the person, with a
  review flag.
- A cover or contents line is not a provision: it cannot be authorised by the
  document action or by "mark verified".

**Only a person authorises a clause for AI.** No reader (flat text, page
layout, re-index) sets `is_authorised_for_ai`; a clause is authorised only by
a Super Admin verifying it on the review screen or authorising the document.
When a reader runs again over a record a person verified, the decision stands
only if the wording is unchanged; new wording loses its verification and its
authorisation and goes back for review (`reader_wording_changed_at`). Once a
document's structure is confirmed, Re-index and Run indexing keep every clause
record as it is (none added, changed or retired) and only write the search
vectors owed for records a person authorised. Clause vectors are stored under
a UUID5 point id derived from `clause_uid` (`retrieval.point_ids.clause_point_id`);
the payload keeps `clause_id` = `clause_uid`. The Clause Index list leaves out
records a page-layout rebuild retired unless `include_retired=true`.

**Correcting and reviewing clause records.** The uploaded PDF is never
changed. A clause record and a Special Conditions item each keep what the
reader first extracted (`original_extraction`), the corrected wording, and one
history row per change in `contract_clause_revisions` (who, when, why, before
and after). Every route holds the record to the navbar selection, takes a
reason of ten characters or more, and (for a change) the revision the caller
read: a write made on an older revision is refused with 409 and changes
nothing. *Correct* means `dms.contract.clause.create` **and**
`dms.contract.update` in the record's scope; *review* means
`dms.contract.clause.create` **and** a Super Admin.

| Route | Needs | Effect |
|---|---|---|
| `GET /contracts/clauses/{uid}/review` | `dms.contract.clause.read` | The record beside its source pages (stored page text), first extraction, neighbours, the Special Conditions provisions that affect it (one answer per part), the project's order of priority, and its history. |
| `GET /contracts/clauses/{uid}/history` | `dms.contract.clause.read` | Every recorded change, newest first. |
| `GET /contracts/{id}/clauses/review-summary` | `dms.contract.clause.read` | Counts per review state for one document. |
| `GET /contracts/{id}/page-text` | `dms.contract.clause.read` | Stored text of named pages, for comparison. |
| `POST /contracts/clauses/{uid}/corrections` | correct | Wording, number, title, pages, document type, section and part, disciplines; related clauses and a note on a misprint in the source (these two change no wording and leave the review standing). |
| `PATCH /contracts/clauses/{uid}` | correct (title); review (verify, supersede) | The earlier quick actions, now recorded through the same service. |
| `POST /contracts/clauses/{uid}/split`, `POST /contracts/clauses/merge`, `POST /contracts/clauses/boundary` | correct | Divide a record, join records, or move wording across the boundary between neighbours. No word is added or dropped; no record is deleted (a merged record is retired with `merged_into`). |
| `POST /contracts/{id}/clauses` | correct | Add a clause the reader missed, as printed (`origin: added_by_person`). |
| `POST /contracts/clauses/{uid}/review` | review | `verify`, `authorise`, `verify_and_authorise`, `require_correction`, `withhold`, `release`, `supersede`, `restore`. |
| `POST /contract-structure/items/correct`, `POST /contract-structure/items/split`, `POST /contracts/{id}/structure/items` | correct | Correct an item's stored wording, heading, number or pages; divide an item that holds more than one provision; add an item the reader missed. |
| `POST /contract-structure/items/classify` | review | States what the provision does (supplement or addition, partial modification, full substitution, deletion, new independent provision, clarification, applicability requiring contractual review) and the exact clause, paragraph or sentence affected. |
| `GET /contract-structure/items/history` | `dms.contract.clause.read` | History of one item. |

Rules the code keeps, each pinned by `test_contract_clause_correction_mongo.py`:

- A material correction (wording, number, title, pages, classification,
  split, merge, boundary) withdraws the record's verification and its AI
  authorisation in the same write, removes it from the clause index, and
  leaves it `corrected_awaiting_verification` until a Super Admin reviews the
  corrected version. Authorising a whole document skips such records.
- Clause search drops a vector hit whose record is no longer current,
  authorised, or of the same wording (checksum), so a stale index entry
  cannot return superseded text.
- A whole clause is recorded as replaced or deleted only when the words of
  the Special Conditions that say so are quoted and are found in the item;
  anything less is a partial modification. Part 1 and Part 2 provisions are
  separate records and are never joined.
- A record a person corrected or added is not overwritten by a re-index or by
  confirming the structure again.
- Not covered: the page-chunk evidence projection of Contract Master
  (`document_vectors`) is built from stored page text and does not take up a
  clause correction.

## Master Contractual Event Register: read routes (Phase 1)

Records and rules: `models/event_register.py`, `services/event_register/`. The
register is off unless `EVENT_REGISTER_ENABLED` is set; while it is off every
route below answers 404 before anything else is checked.

**Pilot list (Phase 3).** `EVENT_REGISTER_SCOPES` names the projects the register
works for, as `organisation_id:project_id` separated by commas (`*` for every
project). While it is empty no document of any project is processed. Once it
names projects, only their documents are processed and only their registers can
be read: every route answers 404 for a project that is not listed. The list is
consulted after the permission check, so an account without
`dms.chronology.view` still gets 403 and learns nothing about the list. Runs are
queued by the upload and metadata-correction paths and carried out by a worker
that starts only where `START_EVENT_REGISTER_WORKERS` is set (in production, offered to `contract-worker` only); neither does
anything for a project that is not listed. The statement routes of Phase 2 follow the same list: a project outside it has no statements to read or review, and statements are taken, by a person or by a queued run, only for a project that is switched on and listed.

Every route is a read, is held to the organisation and project selected in the
navbar, and is authorised by `PolicyService.authorize` with
`dms.chronology.view` (entitlement `feature.dms.chronology`). A record of
another project or organisation is answered as not found. No route in this
phase writes.

| Route | Returns |
|---|---|
| `GET /event-register/events?view=&as_of=` | Events with their developments in one view: `live_working` (default; unreviewed suggestions included and labelled), `reviewed`, `evidence_grade`. `as_of` shows the register as it stood. |
| `GET /event-register/events/{reference}` | One event by Event ID or identifier; the identifier of a merged event leads to the event it joined. |
| `GET /event-register/issues` | Contractual issues. |
| `GET /event-register/provisions` | Obligations, rights, notice requirements and time limits, each derived from one authorised clause, with whether it may be relied on. |
| `GET /event-register/obligations?as_of=` | Occurrences of provisions with due date, basis and computed state. |
| `GET /event-register/potential-claims?include_earlier=` | `dms.claim.view`, not the chronology permission. The Potential Claims Register. Empty until the project records its represented party; never included in any other route. Assessments prepared under an earlier record of the represented party are kept and shown only on request. |
| `POST /event-register/potential-claims`, `/{id}/change`, `/{id}/review`, `/{id}/withdraw`, `/{id}/link-claim` | `dms.claim.assess`. Refused until the project records whom the organisation represents; the perspective follows that record (Contractor or Employer) and cannot be typed in. Review is by a different person from the author. `link-claim` points at a claim of the same project and does not change the claim. |
| `GET /event-register/record-links`, `POST /event-register/events/{reference}/record-links` | `dms.chronology.view` to read, `dms.chronology.edit` to link an event to a claim or variation of the same project. Relations are neutral (`relates_to`, `supports_claim`, `rebuts_claim`, `indicates_potential_...`); a link does not establish entitlement, causation or responsibility and is not written to `event_links`. |
| `POST /event-register/record-links/{link_id}/review`, `/verify`, `/withdraw` | `dms.chronology.edit`, verify `dms.chronology.verify` by a second, different person. A link reaches the reviewed reading once reviewed and the evidence-grade reading once verified. |
| `GET /event-register/revisions/{kind}/{id}` | History of one record. The history of a potential claim also needs `dms.claim.view`. |
| `GET /event-register/export?format=&reading=&as_of_date=` | `dms.chronology.export`, on top of `dms.chronology.view`, same organisation, project and pilot list (Phase 7). The register as an Excel workbook of nine sheets, a Word document or a PDF, made from ONE reading that the file names; only a file from the evidence-grade reading says so. Every row says whose statement it is, its page, its review and its computed standing; time and cost stay in separate claimed, assessed and established columns. The Potential Claims Register is in no export. A document of another project, or a deleted one, is neither named nor linked; a link to a page is written only for an address in `CORS_ORIGINS`. Wording that begins like a formula is written as text. Each export is recorded in `audit_events` (`event_register.exported`) with the reading, the day and a digest of the contents. |
| `GET /event-register/views` | The thirteen views of the register (Phase 4). Same permission and scope as the other routes. |
| `GET /event-register/views/{view_key}?reading=&as_of_date=&reference=&group=` | One view through one reading (`live_working`, `reviewed`, `evidence_grade`), today or as the chronology stood on a day. A view selects and groups the same records and has no data of its own; potential claims are in none of them. |
| `POST /event-register/events/{reference}/review`, `/developments/{development_id}/review` | `dms.chronology.edit`. One named person records that the entry was compared with its source. Says nothing about whether the statement behind it is true. |
| `POST /event-register/events/{reference}/verify`, `/developments/{development_id}/verify` | `dms.chronology.verify`. A second, different person confirms. Refused for the person who reviewed or proposed the entry. |
| `POST /event-register/events/{reference}/correct` | `dms.chronology.edit`. Title, description, category, asset type, location, work type and nature only, with a reason. No field for responsibility, entitlement or outcome exists; corrected fields are kept from later runs. |
| `POST /event-register/developments/{development_id}/reject`, `/restore` | `dms.chronology.edit`, with a reason. A rejected development leaves every reading and stays on record; restoring returns it unreviewed. |
| `POST /event-register/events/{reference}/merge`, `/unmerge`, `/split`, `/move-developments` | `dms.chronology.edit`, with a reason. Only a person rearranges events. Event IDs are never reused; a merged ID keeps leading to the event it joined and returns with an unmerge. Every record touched gets a history entry. |

**Classification from extracted letter metadata.** With `EVENT_REGISTER_CLASSIFICATION` on (off by default), each
register run also carries the metadata the letter's upload already extracted (asset type, location, work type, issue
nature, claim category, place in the chain of correspondence) to the events that letter's own statements sit on. It adds
no route and no permission: the values are part of the event and are read under `dms.chronology.view` with the same
organisation, project and pilot-list checks as the event itself. Every value is kept per letter, with whether a person
corrected it on the letter, and is an unreviewed suggestion. A run fills an event's asset type, location, work type and
nature only while no person has set that field and the event is unreviewed; a field a person corrected, and a reviewed
event, are never overwritten. The responsibility a letter was read as alleging stays with that letter, is never a value
of the event, and is in no export and no drafting reading. The event a letter was read as concerning attaches and
merges nothing; it can only raise a flag for a reviewer. A letter classifies only events its own statements sit on.
`python -m rbac_backend.scripts.event_register_classify --organization --project [--write]` does the same for letters
already read, without reading them again or calling a model; it reports only unless `--write` is given.

**Pilot tooling (Phase 10).** `python -m rbac_backend.scripts.event_register_pilot survey|queue|status|withdraw|restore`
is an operator command run inside the backend container; it has no route and no screen. It works only for a
project on the pilot list (`EVENT_REGISTER_SCOPES`), switches nothing on and starts no worker. `survey` and
`status` read only. `queue` takes at most 500 letters into one named batch, either the oldest or the ones named by document id (refused whole if one cannot be processed), by a named person with a reason, and
queues dry runs unless `--write` is given. `withdraw` reports what it would do unless `--confirm` is given; it
closes the batch's open runs and takes its developments, and the events left empty, out of every reading. It
deletes nothing, leaves what a person reviewed unless `--include-reviewed` is given, and never touches another
batch or project; `restore` reverses it. Queueing, withdrawing and restoring are each recorded in `audit_events`
(`event_register.pilot_batch_queued`, `_withdrawn`, `_restored`). Running it against production is a production
change and needs the owner's approval each time.

What is computed at read and never stored: the label of a development (who
made it, whether one person reviewed it and a second verified it), the
lifecycle of an event, the state of an obligation, and whether a provision
entry may be relied on (verified by a person other than its proposer, and its
clause still current and authorised). "Reviewed" and "verified" mean the record
matches the document; neither changes whose statement it is. No model has a
field for established, proven, breach, time-barred or entitled, and
`assert_storable` refuses a document that carries one.

## Master Contractual Event Register: statements and party roles (Phase 2)

Rules: `services/event_register/statements.py` (what is taken from a page) and
`services/event_register/statement_service.py` (who may do what). Behind the
same switch as Phase 1. Every route is held to the organisation and project
selected in the navbar and authorised by `PolicyService.authorize`.

| Route | Permission | What it does |
|---|---|---|
| `POST /event-register/documents/{document_id}/statements` | `dms.chronology.create`, and `dms.document.view` on that letter | Takes the statements of one letter from its canonical page text. Idempotent per revision. A contract source is refused with 409; a letter with no published page text yields nothing. |
| `GET /event-register/statements?document_id=&review_state=&include_replaced=` | `dms.chronology.view` | Statements with party, page, revision and review state. |
| `GET /event-register/statements/{id}` | `dms.chronology.view`, and `dms.document.view` on the letter | One statement with the cited words read from the page, or why they cannot be shown. |
| `POST /event-register/statements/{id}/review` | `dms.chronology.edit` | One person records that the statement matches the page. |
| `POST /event-register/statements/{id}/verify` | `dms.chronology.verify` | A second, different person confirms it. The reviewer is refused. |
| `POST /event-register/statements/{id}/reject` | `dms.chronology.edit` | Records, with a reason, that it was not read correctly. The record is kept. |
| `POST /event-register/statements/{id}/correct` | `dms.chronology.edit` | Writes a new statement by the named person at the same place and keeps the old one as superseded. |
| `GET /event-register/party-roles` | `dms.chronology.view` | The project's party role map. |
| `POST /event-register/party-roles/propose` | `dms.chronology.create` | Lists senders and recipients of the project's letters as parties with no role. Contract uploads are not read. |
| `PUT /event-register/party-roles/{party_key}` | `dms.chronology.admin` | Sets the name, role and aliases of a party, with a reason. |

What these routes cannot do, by construction:

- A statement taken from a letter is the position of the party who wrote it.
  The only `record` taken from a letter is that the letter was issued, cited to
  where its number is written. A correction accepts `kind` only as `position`.
- No request body has a field for standing, truth, breach or entitlement;
  unknown fields are refused (422), and `assert_storable` guards the write.
- A review or verification says the record matches the page. The response
  repeats whose statement it is.
- A party's role is read only from the role map. An unknown or ambiguous sender
  stays `unidentified` and flagged; nothing is inferred from a name, a
  designation or the upload type. The role under the Contract is not the
  represented party and grants no access.
- Setting a role updates statements nobody has checked and only flags
  (`party_role_changed`) those a person reviewed or wrote.
- When a letter is read again, the same words on the same page keep their
  review; changed words make the old statement `stale`. Nothing is deleted.
- A queued run has no user: `StatementService.extract_for_run(key, document, run)`
  takes the same statements under the same refusals, with the scope read from
  the document row and checked against the scope the run was queued for. It is
  not reachable from any route.
- A model's proposal is kept only when its quote is found on the page it
  cites, and is always an unreviewed position of the writer. The model is asked
  only for exact quotes and a stance, page by page
  (`services/event_register/statement_proposer.py`, prompt version recorded on
  each statement); any other field it returns is dropped before the gate. The
  page text is passed as delimited data. No model is called unless
  `EVENT_REGISTER_MODEL_PROPOSALS` is set (off by default); turning it on
  sends the page text of letters to the configured model provider. When the
  model is not configured or its answer cannot be read, the letter is taken by
  the rules alone and the result reports `model_proposals.failed`.
  `build_statement_service` is the one place the switch is read, for routes
  and for queued runs.

### The screen

`client/src/pages/LetterStatementsPage.tsx` at `/letter-statements`, shown to a
person with `dms.chronology.view`. It lists the party roles and the statements,
filtered by letter and by check, and offers each step: read the statements of a
letter, first check, second check, reject, correct, list senders and recipients,
set a role. The screen decides nothing: every step is sent to the routes above
and the server's refusal is shown as given. It has no control that marks a
statement true, admitted or established, and its test asserts that. While the
register is switched off it says so instead of showing an error. It is not in
the sidebar yet, so that a switched-off production shows no dead entry.

## Contractual Parties of a project

Rules: `services/contractual_parties/` (`matching.py` what a name on a letter
resolves to, `service.py` who may do what, `party_graph.py` the graph copy).
The records are the party list of the section above (`project_party_roles`,
same `party_key`, same history in `register_revisions`); these routes are a
fuller way to keep it, not a second list. They take `organization_id` and
`project_id` as query parameters, are authorised by `PolicyService.authorize`
for that scope, and do **not** depend on `EVENT_REGISTER_ENABLED` or the pilot
list, because a party list is part of registering a project.

| Route | Permission | What it does |
|---|---|---|
| `GET /contractual-parties` | `dms.document.view` | The project's parties: names, roles in force today, appointments, representatives. |
| `GET /contractual-parties/{party_key}` | `dms.document.view` | One party with the history of its record. |
| `POST /contractual-parties` | `dms.chronology.admin` | Registers a party, with a reason. |
| `PUT /contractual-parties/{party_key}` | `dms.chronology.admin` | Changes the record, with a reason. Letters already identified are brought in line. |
| `POST /contractual-parties/{party_key}/merge` | `dms.chronology.admin` | Makes this record names of another party. The merged record is kept as history and answers to no name. |
| `GET /contractual-parties/reconciliation/preview` | `dms.chronology.view` | What matching every letter to the list would give. Writes nothing. |
| `POST /contractual-parties/reconciliation/apply` | `dms.chronology.admin` | Writes the previewed result. Needs the preview's fingerprint; refused (409) when the list or the letters changed since. |
| `GET /contractual-parties/documents/{document_id}` | `dms.document.view` | Sender and recipient of one letter: the text as written and the party it resolves to. |
| `POST /contractual-parties/documents/{document_id}/confirm` | `dms.chronology.edit`; with `save_as_alias` also `dms.chronology.admin` | A person says who the sender or recipient is, and may keep the spelling as a name of that party. |

What is kept apart, by construction:

- **Contractual party, role and appointment.** A party is one record per
  project. Its role is what a person recorded. Dated appointments let one
  party hold several roles (General Consultant and, for a period, Engineer's
  Representative) each with the authority delegated, in the words recorded.
- **Representative.** A named person who signs for a party. It is not a user
  account: no request body has a field for an account, and unknown fields are
  refused (422).
- **Account and RBAC role.** Never read to decide a party or a role. The
  permissions above decide only who may keep the list.
- **Represented party.** `project_engagements` (above). Nothing here reads or
  changes it, and no party record says which side the organisation works for.
- **Project.** Every record and every match is for one organisation and one
  project. The same company is another record, with its own role, elsewhere.

A name resolves only when it is a registered name of exactly one party. A
close spelling, an email domain, or a name two parties answer to is a
proposal: it names candidates and no party until a person confirms it. A role
word on a sender line ("The Employer") resolves nothing. The text read from
the letter (`from`, `to`) is never changed; the result is stored beside it in
`party_identification`. A person's answer stands for the text it was given on
and is kept across reconciliations.

`CONTRACTUAL_PARTY_GRAPH` (off by default) publishes `Party` and
`PartyRepresentative` nodes and `SENT_BY` / `ADDRESSED_TO` / `ACTS_FOR` edges
in the correspondence layer, one node per party per project. The event
register layer attaches `STATED_BY` and `ORIGINATED_BY` to a party node that
exists. No node or edge carries an account, an account's role or the
represented party.

## Master Contractual Event Register: graph layer and finding links (Phase 8)

Rules: `services/event_register/register_graph.py` and the layer fence in
`services/graph_layers.py`. No route is added.

- A fourth graph layer, `event_register`, owns the labels `ContractualEvent`,
  `EventDevelopment`, `ContractualIssue` and `LinkedRecord` and the
  relationships `DEVELOPS`, `CONCERNS`, `MERGED_INTO` and `LINKED_TO`. The fence at `FalkorGraphService._execute`
  refuses a write of this layer that names anything of another layer, and the
  reverse.
- It is a projection. MongoDB stays the authority; `reconcile_events` makes one
  event's part of the graph equal to its current records and never raises. A
  withdrawn, superseded or stale development is not published. A merged event
  keeps a node that points at the event it joined.
- A claim or variation an event is linked to (`event_record_links`) is a
  `LinkedRecord` reference node with a `LINKED_TO` edge from the event, one
  edge per active link. The edge carries the link's relation in the register's
  neutral vocabulary, its origin and review state, and `nature: assessment`.
  A withdrawn or superseded link is no edge; the record's name is read from
  the claim or variation of the same project when published.
- Publishing needs `EVENT_REGISTER_ENABLED`, the project on
  `EVENT_REGISTER_SCOPES` and `EVENT_REGISTER_GRAPH` (off by default). There is
  no backfill: only events named to `reconcile_events` are published.
- Every writer of the register calls `register_graph.after_change` once its
  own write and history row exist, naming only the events it changed: a run
  (also when it loses its lease part of the way; a dry run names none), a
  review, a verification, a correction, a rejection, a restoration, a move, a
  split (both events), a merge (absorbed and surviving), an unmerge, and a link
  to a claim or variation being made, reviewed, verified or withdrawn. The
  outcome never reaches the caller: with the graph off no graph client is
  constructed, and a failing graph leaves the register and its history as
  written and the route answering 200
  (`tests/integration/test_event_register_integration_mongo.py`).
- A development node says whose statement it is (party and role under the
  Contract), the stance, the page, the origin and whether a person checked it
  against the page. No property or relationship says a statement is true,
  proved, admitted or established, and publication stops if one appears.
- A passage of a decision can be linked to an event of the register, a
  development or a statement of a letter (`register_event`,
  `event_development`, `letter_statement`), by the role that may link that
  passage and with `dms.chronology.view`. Only current records of the same
  project, and only while the register can be read for that project; otherwise
  the answer is the same as for a record that is not there. The link says the
  decision refers to the record. It changes nothing in it and gives a party's
  statement no standing. In the graph the adjudication layer attaches its own
  `REFERS_TO` edge from a verified passage to a published event.

## Master Contractual Event Register: what drafting reads (Phase 9)

Rules: `services/event_register/reading.py`. One route,
`routers/event_register_reading.py`.

- Letter drafting, claim assessment and the pleadings (Statement of Claim,
  Statement of Defence, rejoinder) take register entries from
  `RegisterReadingService.read` and from nowhere else. It is read only when
  `EVENT_REGISTER_ENABLED` and `EVENT_REGISTER_DRAFTING` (off by default) are
  both on and the project is named in `EVENT_REGISTER_SCOPES`. For any other
  project drafting is unchanged.
- The read goes through `EventRegisterService` with the drafter's own user:
  `dms.chronology.view`, the organisation, the project and the pilot list, as
  on the register's routes. A reading for a claim or a variation, and the
  purposes `claim_preparation` and `claim_assessment`, also need
  `dms.claim.view`. A drafter without the permission gets a draft without
  register entries and a warning that says so; the draft is not refused.
- Only the evidence-grade reading is handed over: entries a second, different
  person verified against the cited page. What is not verified is counted and
  not described.
- Every entry is worded as the statement of the party that made it. A party's
  position is that party's case: a pleading may use it for the chronology and
  not as a source for a fact (`permitted_uses` is `["chronology"]`), and a
  letter receives it as history only. No entry is marked as an established
  fact. A determination is handed over as such only through a verified
  decision document.
- An entry is withheld when its cited document has lost publication authority.
  In a pleading the source ledger resolves that again from the document
  (`register_development` in `publication_policy.DERIVED_SOURCE_COLLECTIONS`).
- Potential claims are not read. A link to a claim or variation travels only
  once verified, with the sentence that it does not establish entitlement,
  causation or responsibility.

| Route | Rule |
|---|---|
| `GET /event-register/drafting-reading?purpose=&event=&claim_id=&variation_id=&limit=` | `dms.chronology.view` on the selected project; `dms.claim.view` as well for a claim or variation reading. 404 until both switches are on and the project is in the pilot list. |

`CHRONOLOGY_LEGACY_EXTRACTOR_RETIRED` (off by default) retires the Chronology
Builder's one-entry-per-document extraction: `POST /chronologies/{id}/extract`
answers 409 for a project the register processes. Other projects keep it, and
existing chronologies and their entries stay readable and editable.

## Removed / forbidden

These were removed in the Week-1 consolidation and are blocked by a pre-commit hook
(`forbid-legacy-authz`):

- **`core.security.has_permission(permission)`** — a dependency that queried
  `db.roles` directly and swallowed errors into a superadmin bypass. Use
  `require_permission` or `PolicyService` instead.
- **`core.security.require_roles(*roles)`** — role-name gating that bypassed the
  permission model. Use permissions, not raw role names.
- **`_ensure_scope(...)`** (retrieval engine) — replaced by `PolicyService.authorize`
  in Hotfix #1.
- **Direct `db.roles.find(...)` permission checks** in routers.
- **Imports from the deleted `archive/` package.**

## Auditing

Every `PolicyService.authorize(...)` call emits a `policy.authorize` audit event
(`allow`/`deny` + reason) via `AuditEventService`. When you add a new gated endpoint,
authorizing through `PolicyService` gives you the audit trail for free — do not add
ad-hoc gates that skip it.
```

# Letter Bench Phase 2: evidence-backed contractual drafting

Status: design plus milestone M1 (first slice) on
`feature/letter-bench-phase2-evidence-grounding`. Independent release scope,
based on the deployed release `d090a281`, the pilot controls and the deploy
hardening. Nothing here is deployed.

## 1. Problem

Phase 1 writes each reply paragraph from the assertion, the decided position
and the numbers and titles of the clauses the sender cited. No passage text
reaches the model. A model asked to justify a position with nothing to cite
invents the justification. The Phase 1 grounding check then judges the draft
against a different ledger: the first 60 eligible clause rows, of which the top
6 are kept. Those may not include the clauses in dispute (`context.py`
`_clause_record_sources`).

Phase 2 makes the reply argue from the project's own records, and verifies the
meaning of what it says, not only the words.

## 2. What is reused (audit of the existing architecture, 2026-11-29)

| Need | Existing seam (reused) | Gap closed in Phase 2 |
|---|---|---|
| Who may see which contract documents | `resolve_authorized_project_universe` (`contract_scope_resolver.py:494`). Checks actor entitlement, then applicability ∩ canonical document ∩ consumable ∩ projection-current, and fails closed. Already used by letter v2, arbitration and LangGraph | None. It is the authority |
| Clause records | `contract_clauses` (`models/contract_clause.py`): `clause_no`, `parent_clause_no`, `document_type`, `is_current`, `is_superseded`, `is_authorised_for_ai`, text, pages | `document_type` is a free string; normalise GCC, SCC, PC, ER and Spec at read time |
| Amendments and precedence | `LegalEffectKind` OVERRIDE/SUPERSEDE (`models/contract_document.py:133`), `resolve_precedence` (`contract_qa_evidence.py:122`, no production caller yet). SCC→GCC `MODIFIED_BY` edges in FalkorDB | Use `resolve_precedence` plus `LegalEffect`, never graph edges or score. Show "unresolved" when it cannot decide |
| Correspondence thread | `ConversationService.get_authorized_conversation_chain` (scoped in the query) | Use the letter **body** (`consumable_fact_text`), not `summary` |
| Documents and correspondence search | `RetrievalService.search` (RAG_FUSION, Qdrant, org filter in the store) | Move publication blocking into the store filter; unresolvable documents count as blocked for drafting |
| Registers | `ArbitrationContextBuilder._register_sources`: claims, variations, IPC (re-authorised), BG; key dates; `delay_events` (hindrance); chronology `pleading_context` | Lift into the shared façade; rank rows by relevance, not "latest 5" |
| Passage model | `SourceEvidence` (`models/letter_drafting.py:491`), `EvidenceLedgerEntry` with adapters | None. Every consumer speaks `SourceEvidence` |
| Strict LLM calls | `SkillExecutor` (schema-validated JSON, deterministic fallback, degraded marking, prompt versions) | Used for the semantic verifier, which needs a new output schema |
| Reviewer UI | `GroundingPanel`, `ReplyComposer` | Evidence panels and statement-level actions |

Nothing new is introduced as a retrieval store, knowledge base or citation
format.

## 3. Architecture

```
incoming letter ──► dissect (Phase 1) ──► assertions (who said it, cited clauses, quoted text)
                                                │
                              ┌─────────────────┴──────────────────┐
                              │  AssertionEvidence (shared façade) │  services/assertion_evidence.py
                              │   authority: universe resolver,    │
                              │   conversation chain, document     │
                              │   scope, all inside the query      │
                              │   sources: clauses (M1) ─► thread, │
                              │   registers, documents (M2)        │
                              └─────────────────┬──────────────────┘
                                                │ SourceEvidence (passage text, document, page, type)
                     ┌──────────────────────────┼───────────────────────────┐
                     ▼                          ▼                           ▼
            assessment per assertion     paragraph prompt (sources)   run ledger (same passages)
            (M3: 11-field table)                                            │
                                                                            ▼
                                       deterministic grounding (Phase 1) ─► semantic verifier (M4)
                                                                            │  (can only downgrade)
                                                                            ▼
                                                     approval gate (Phase 1 + pilot controls)
```

Invariants:
1. Organisation and project come from the record being drafted, never from the request.
2. Authority is part of the query. No retrieval result is filtered for authority afterwards.
3. The paragraph prompt, the run ledger and the grounding check use the **same** passages.
4. Semantic verification can only downgrade a status. It never upgrades one, and it never overrides access control or the approval gate.
5. When a check is uncertain, the outcome is human review, never a pass.

## 4. Per-assertion contractual assessment (M3)

For each assertion the Bench produces, and the reviewer sees:

| # | Field | Source |
|---|---|---|
| 1 | Incoming assertion (verbatim) | Dissect |
| 2 | Party making it | Letter metadata (sender) plus the board role; attribution check (M4) |
| 3 | Relevant provisions, with SCC amendments applied | Façade clauses plus `resolve_precedence` |
| 4 | Supporting evidence | Façade passages that the verifier rates as supporting |
| 5 | Contradicting evidence | Passages the verifier rates as contradicting; never dropped |
| 6 | Previous contractual position | Our earlier letters in the thread (`previous_position` sources) |
| 7 | Missing information | Facts the response needs but no passage gives |
| 8 | Proposed response | Paragraph (decided position plus reasons from 3–6) |
| 9 | Citations | Source ids → document, page, passage (clickable) |
| 10 | Facts requiring confirmation | `[CONFIRM: what and where]` items, plus unsupported statements |
| 11 | Risks and reservations | Skill output plus the contradicting evidence |

Statement classes, extending the Phase 1 classes:
- documentary fact;
- party assertion (Contractor, Engineer, Employer);
- obligation;
- interpretation;
- Engineer's determination;
- Employer's decision;
- claim;
- proposed argument;
- assumption;
- inference;
- contradiction;
- missing evidence;
- user-confirmed.

## 5. Semantic verification (M4)

- **Input:** a statement, its candidate passages and the drafting side.
- **Executor:** `SkillExecutor`, strict, with output schema `grounding_judge.v1`:
  - `verdict` (supports / partially / contradicts / insufficient);
  - `attributed_party`, `party_correct`;
  - `dates_amounts_match`;
  - `causation_supported`;
  - `chronology_consistent`;
  - `entitlement_supported`;
  - `omitted_contrary_evidence`;
  - `rationale`.
- **Combination with the deterministic status:** the final status is the more severe of the deterministic status and the verifier status.
  - `insufficient` or a degraded call → `partially_supported` with a review flag (never `supported`).
  - The verifier never reads documents itself: it gets only the passages the façade authorised.
- **Recorded on the statement:** model, prompt version and rationale.
- **Detects:**
  - unsupported, partial and contradicted statements;
  - wrong party attribution;
  - wrong dates and amounts;
  - wrong clause interpretation (passage vs paraphrase);
  - fabricated references (deterministic, Phase 1);
  - unsupported causation;
  - wrong chronology;
  - unsupported entitlement;
  - wrong statements about prior determinations;
  - omitted contrary evidence (a contradicting passage exists, but the paragraph does not engage with it).
- **Not a proof.** A valid citation never establishes truth on its own.

## 6. Reuse across modules (M6)

The façade is `services/assertion_evidence.py`. It is not Bench-specific. It
takes an organisation, a project, an actor and a query (assertion text plus
cited clauses), and returns `SourceEvidence`. Claim Bench, Arbitration Bench,
EOT and Key Date, determinations, briefs and position papers call the same
function. Arbitration's richer register code moves behind it rather than being
copied. No unrelated branch is merged to achieve this. Each consumer adopts it in
its own release.

## 7. User experience (M5)

- Incoming letter and reply side by side.
- An assertion-by-assertion panel showing the 11 fields.
- Supporting and contradicting evidence panels; each citation opens the source passage at its page.
- Clause text with the SCC amendment shown inline, and a "precedence unresolved" badge where `resolve_precedence` cannot decide.
- Missing-evidence alerts.
- Attribution warnings.
- Paragraph-level regeneration (exists).
- Evidence selection and replacement: the reviewer removes a passage or adds one from a scoped search, and the paragraph recomposes.
- Statement-level confirm, replace or reject, with a recorded basis.
- An audit and revision history.

## 8. Milestones and acceptance criteria

| M | Scope | Acceptance (all must pass) | Status |
|---|---|---|---|
| M0 | Per-call token, latency, retry, error-type and cost capture for Bench steps (`SkillStep.usage`) and for the run pipeline's own calls (`DraftRun.model_usage`, per stage: context retrieval and embeddings, incoming analysis, strategy, draft) | Pilot report shows tokens and cost per letter, steps plus pipeline; failures counted by type; no prompt or output text stored; tests | **Done (this branch)** |
| **M1** | Façade v1 with clauses: actor-scoped universe in the query, cited clause first, lexical relevance, budget. Paragraph prompt carries clause words. Run ledger and grounding use the same passages. A clause withdrawn since a frozen paragraph stops supporting it | Tests: ineligible document, another org, another project, not current and not AI-authorised are never read; an unresolvable universe gives no evidence plus a warning; the cited clause reaches only its assertion's prompt; the provision is grounded `supported` against the passage | **Done (this branch)** |
| M2 | Façade sources: authorised thread (body text), registers (key dates, EOT, hindrance `delay_events`, IPC, variations, claims), documents via `RetrievalService` with blocking in the store filter. Fixes S8 and S9 from the security disposition | Cross-organisation and cross-project tests per source; blocked or quarantined documents never returned; no `blocked_document_ids` post-filter on these paths; recall@4 ≥ 0.8 on the dev set | **Done on this branch except the recall measurement**: documents, the two retrieval gaps (S8, S9), the authorised thread and the registers. Recall@4 is not measured. See section 11 |
| M3 | Assessment table (11 fields); `resolve_precedence` for SCC over GCC; contradicting evidence kept | Each field populated or explicitly "none found"; precedence matches labelled cases; contradicting passages are never dropped | **Implemented, not accepted.** Unit-tested on synthetic cases; no labelled real-contract precedence set yet. See section 12 |
| M4 | Semantic verifier (`grounding_judge.v1`), attribution check, can only downgrade | Downgrade-only property test; party-misattribution recall ≥ 98% on dev; degraded becomes review | **Implemented, not accepted.** Downgrade-only property test passes; misattribution recall not measured (no dev set). See section 12 |
| M5 | UI (section 7), statement-level actions, audit events | Playwright: citation opens passage; confirm requires basis; replace evidence recomposes | Planned |
| M6 | Evaluation on the held-out acceptance set (evaluation framework doc) | Targets in section 9 met, or each miss reported with cases | Planned |

## 9. Release acceptance targets (proposed)

| Metric | Target |
|---|---|
| Unsupported material fact detection recall | ≥ 95% |
| Party attribution accuracy | ≥ 98% |
| Claim assertion extraction recall | ≥ 95% |
| Citation accuracy | ≥ 98% |
| Fabricated references or clauses | 0 observed |
| Unauthorised cross-organisation retrieval | 0 observed |
| Unresolved material facts passing approval | 0 observed |
| Approval bypass | 0 observed |
| False-positive rate | ≤ 5% |

These are release thresholds measured on a finite set, not guarantees. The
reported numbers carry confidence intervals (evaluation framework).

## 10. What M1 does not do yet

- Only contract clauses are retrieved. Correspondence, registers and documents are M2.
- Selection is lexical. A relevant clause that shares under 20% of the assertion's terms and is not cited is not offered.
- No precedence resolution yet. An SCC clause and the GCC clause it amends are both offered when both match, without saying which governs.
- No semantic verification, and no attribution check.

## 11. M2 status on this branch

Done:

- **Store-side drafting scope.** `RetrievalService.search(..., eligible_document_ids=...)` re-resolves the caller's set against the canonical `documents` rows (`publication_policy.consumable_document_ids_in_workspace`: same organisation and project, consumable, and an id that resolves to nothing counts as blocked) and pushes it into every store's `document_id` condition: the Qdrant generic and `contract_clauses` namespaces, and the Mongo `chunks`, `contract_clauses` and `document_vectors` paths. A blocked document can no longer fill the top K and leave an eligible passage out. An empty or unresolvable scope returns nothing and never widens. The old post-filter stays as defence in depth only.
- **Selected context documents are scoped.** `DraftContextBuilder._document_sources` reads through `get_documents_by_ids_in_scope` (actor entitlement and the letter's organisation and project in the query, publication authority per row). A letter with no organisation reads no documents. Withheld documents are counted in a warning, never named.
- **Project documents in the façade.** `AssertionEvidence.eligible_document_ids` builds the set from `build_scope_query` for the actor, intersected with the record's organisation and project, consumable only, contract documents excluded (their text comes only through the clause universe). `document_passages` retrieves through `RetrievalService` with that set, and drops anything outside it.
- **Bench compose uses them.** Up to two document passages per assertion sit beside the clause passages in the paragraph prompt and in the run ledger. The incoming letter is excluded from the eligible set, so the sender's own words never support the sender. A retrieval failure becomes a note with the error type and no passages.
- **Correspondence thread in the façade.** `AssertionEvidence.thread_passages` reads the thread only through `ConversationService.get_authorized_conversation_chain` (the actor's letter visibility, narrowed to the anchor's workspace). It drops any member outside the draft's organisation and project and any letter the publication policy withholds, and it excludes the incoming document. Thread letters are `history_only`: the prompt marks them "what was said, not proof".
- **Registers in the façade.** `AssertionEvidence.register_passages` reads the five most recent rows of key dates, variations, claims (with EOT days), hindrances (`delay_events`), IPC bills and bank guarantees. Each read uses the actor's `build_scope_query` and the draft's organisation and project. A register is read only when `PolicyService.has_permission` grants its view permission (`dms.keydate.view`, `dms.variation.view`, `dms.claim.view`, `dms.hindrance.view`, `dms.ipc.view`, `dms.bankguarantee.view`); with no checker, nothing is read.
- **Bench compose uses them.** Up to two thread or register passages per assertion, chosen by lexical relevance, sit beside the clause and document passages and are recorded in the run ledger.
- **Tests.** Real Mongo (`integration/test_letter_bench_evidence_mongo.py`, in CI): cross-organisation, cross-project, Super Admin narrowing, quarantined, review-held, deleted, unresolvable and contract documents, top-K displacement before and after, the context builder, registers (cross-organisation, cross-project, missing view permission) and a reply chain that crosses projects and organisations through the real `get_authorized_conversation_chain`. Unit: the Qdrant filters (`test_retrieval_drafting_scope.py`) and compose wiring (`test_letter_bench_document_evidence.py`).

Not done yet:

- `ConversationService._load_conversation_family` builds `Letter(**doc)` from raw rows for `conversation_id` siblings and replies, and that fails on an ObjectId `_id`, so those letters are silently left out of the family. Only the `previous_letter_id` ancestor walk (which goes through `LetterService.get_letter`) reaches them. This is pre-existing shared code with other callers and is not changed here; until it is fixed, the thread recall is lower than it should be.
- Recall@4 on a development set has not been measured. Document selection is the retrieval store's ranking; lexical selection applies to clauses only.
- Retrieved passages are typed `context_document`. The grounding check therefore treats them as independent evidence, like a selected document. Each passage's document, page and chunk are recorded for the reviewer.

## 12. M3 and M4 status on this branch

Implemented (unit and Bench tests; **not yet accepted**: no acceptance evidence on real letters):

- **Precedence.** `ProjectEvidenceUniverse.legal_effects` carries the resolved contracts' legal-effect rows. `clause_ledger` records each clause's instrument and applies `resolve_precedence` where two instruments of one contract carry the same clause number: the overriding instrument is marked `governs`, the amended wording stays with `superseded` and is labelled as not governing, and with no canonical OVERRIDE or SUPERSEDE effect both are `unresolved` and the prompt asks for confirmation. A clause chosen for a paragraph brings its whole precedence group.
- **Assessment.** `services/letter_drafting/assessment.py` builds `PositionBoard.assessments`, one eleven-field record per assertion, from the passages the paragraph prompt was given and the run's grounding. Every empty field carries a reason in `none_found`. Contradicting statements are listed and named as risks.
- **Semantic verifier.** `services/letter_drafting/semantic_verifier.py` runs `grounding_judge.v1` through `SkillExecutor` (prompt `letter_drafting.v3.grounding_judge`) on the statements of each point paragraph that claim support, against that paragraph's authorised passages only. `combine` can only lower a status (exhaustive property test). Insufficient evidence, no answer, a degraded call, or a wrong party, date or amount, cause, chronology or entitlement gives at most `partially_supported` with `review_required`. The run's own grounding is unchanged; the board's grounding records the verdict, flags, rationale, model and prompt version. A statement the verifier lowered to `contradicted` blocks Bench approval.

Not done:

- Acceptance evidence: labelled precedence cases from real contracts, and party-misattribution recall on a development set.
- The verifier does not run on framing paragraphs (opening, request, closing), and the deterministic attribution check is not separate from the model's.
- The UI does not yet show the assessment or the verifier flags (M5).

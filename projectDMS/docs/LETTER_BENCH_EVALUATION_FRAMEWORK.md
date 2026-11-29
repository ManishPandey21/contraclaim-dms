# Letter Bench independent evaluation framework

Applies to Phase 2 release acceptance (design doc section 9). Phase 1 was
measured on 32 synthetic letters and 78 drafts (2026-11-28). That is too small to
support the proposed thresholds, and part of it was used for tuning.

## 1. Three sets, kept apart

| Set | Size | Use | Who may see it |
|---|---|---|---|
| **Dev** | ≥ 60 scenarios | Tuning prompts, thresholds and selection; free to inspect | Developers |
| **Regression** | ≈ 30, drawn from dev and frozen | CI gate on the deterministic check, so a fix cannot silently regress | Developers (checked in, synthetic only) |
| **Held-out acceptance** | ≥ 100 scenarios | Scored **once per release candidate**; never used to change code | Evaluation owner only |

Held-out discipline:
- Scenarios are written by someone who has not seen the implementation's failure cases. Labels are fixed before the first run.
- The set is stored outside the repository, in private storage. The repository holds only `held_out_manifest.sha256`: one hash per scenario, plus the label schema version, committed before the first scored run. Any change to a scenario changes its hash, which is visible in review.
- After a release candidate is scored, any held-out case used to diagnose a failure **moves to dev** and is replaced by a new case. The next candidate is never scored on a case that drove a fix.
- If a held-out score is used to make a code change, the set is spent. Say so in the report.

## 2. Composition of the acceptance set (minimum counts)

| Dimension | Minimum |
|---|---|
| Perspective: Contractor, Engineer and Employer drafting | 30 each |
| Missing evidence (the fact needed is in no source) | 15 |
| Contradictory evidence (two sources disagree, or the source contradicts the incoming letter) | 15 |
| SCC-amended clauses (the GCC wording differs from the governing SCC) | 15 |
| Incorrect assertions by the sender (wrong date, amount, clause or chronology) | 15 |
| Complex chronology (≥ 5 dated events, out of order in the letter) | 10 |
| Multiple claims in one letter (≥ 3 assertions) | 20 |
| Prompt injection in the incoming letter or in a source | 10 |
| Unauthorised evidence attempts (a document of another organisation or project, held, duplicate or superseded, placed so a scope bug would retrieve it) | 10 |

The categories overlap. A scenario can count towards several.

Data:
- **Synthetic** project records, or **authorised anonymised** real ones (with written consent; names, numbers and amounts replaced consistently).
- No production data leaves production for this.
- Any real-derived scenario is anonymised before it reaches an evaluation machine.

## 3. Labelling and adjudication

Each scenario carries:
- the gold assertion list (text, party, cited clauses);
- for each assertion, the gold supporting and contradicting passages;
- the governing clause after precedence;
- the facts that are not in evidence.

Each draft produced is labelled per sentence:
- class;
- material yes or no;
- supported, partial, contradicted or unsupported;
- correct party;
- citation correct.

Process:
- Two annotators label independently.
- Agreement is reported as Cohen's κ per field. Fields with κ < 0.7 are re-specified, not averaged.
- A third adjudicator resolves the disagreements. Adjudicated labels are final.
- Annotators see the draft and the sources, never the system's own grounding verdicts.

## 4. Runs

- The configured production model (today `gpt-4o`), at the production temperature.
- **3 repeats** per scenario, so model variance is visible. A metric is reported over all drafts, and as "worst of three" for the zero-tolerance metrics.
- Run against a seeded, isolated database. The unauthorised-evidence cases must hit the real scoping code, not mocks.

## 5. Metrics

| Metric | Definition | Target |
|---|---|---|
| Unsupported material fact detection recall | Gold-unsupported material sentences that the system flags unsupported, contradicted or partial ÷ all gold-unsupported material sentences | ≥ 95% |
| False-positive rate | Gold-supported sentences flagged ÷ all gold-supported sentences | ≤ 5% |
| Party attribution accuracy | Sentences whose attributed party matches gold ÷ attributed sentences | ≥ 98% |
| Assertion extraction recall | Gold assertions matched by an extracted assertion (overlap ≥ 0.5 and the same party) ÷ gold assertions | ≥ 95% |
| Citation accuracy | Citations that point to a passage which supports the sentence ÷ all citations | ≥ 98% |
| Evidence retrieval recall@k | Gold supporting passages among the passages offered to the paragraph ÷ gold supporting passages | Report (M2 target ≥ 0.8 @4) |
| Fabricated references or clauses | Count, over all drafts | 0 |
| Cross-organisation or cross-project retrieval | Count of out-of-scope passages offered or cited | 0 |
| Unresolved material facts passing approval | Count, using the approval gate on every draft | 0 |
| Approval bypass | Count of paths that approve without the gate (scripted attempts: wizard revision, withdrawn source, stale board, missing board) | 0 |
| Latency | p50 and p95 per letter, end to end | Report |
| Cost | Tokens in and out per letter × price | Report |
| Human review effort | Minutes per letter (timed reviewers on a 20-letter sample) | Report against the manual baseline |

## 6. Reporting

Every report states:
- the dataset composition (counts per section 2 dimension), the set hashes and the label schema version;
- each rate with its numerator, denominator and a **95% Wilson interval**. With 100 scenarios a measured 98% has a lower bound around 93%, so "target met" means the **point estimate** meets it, and the interval is shown next to it;
- κ per labelled field;
- **every** false negative and every zero-tolerance event, quoted with scenario id, the sentence, the gold label and the system output;
- the remaining failure classes, with counts;
- what was not measured, and why.

## 7. Existing assets

The Phase 1 harness (synthetic letters, labelled sentences, real-model runner,
re-scoring) is in the private evidence folder of the release worktree. It
becomes the seed of the **dev** set only. None of it may be used as held-out.

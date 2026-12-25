import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import Badge from "@/components/ui/badge";
import { toast } from "sonner";
import { ArrowLeft, ArrowRight, FileText, FilePenLine, Loader2 } from "lucide-react";
import {
  correctClause,
  getClauseReview,
  mergeClauses,
  moveClauseBoundary,
  reviewClause,
  splitClause,
  type ClauseCorrection,
  type ClauseReviewDecision,
  type ClauseReviewView,
} from "@/services/contracts-api";
import { extractErrorMessage } from "@/lib/error-logger";
import AmendmentClassificationEditor from "./AmendmentClassificationEditor";
import {
  MIN_REASON,
  REVIEW_STATE_LABEL,
  REVIEW_STATE_VARIANT,
  SECTION_OPTIONS,
  WORKFLOW_STAGES,
  actionLabel,
  changedFields,
  formatWhen,
  parseList,
  partLabel,
  sameList,
  showValue,
  workflowStage,
} from "./clause-review-format";

interface Props {
  clauseUid: string;
  /** The stored PDF, as the contract viewer already loaded it. Never written to. */
  pdfUrl?: string | null;
  onClose: () => void;
  /** Called after any write, so the clause table behind shows the new state. */
  onChanged?: () => void;
  /** Open another clause of the same document (a neighbour, a split part). */
  onOpenClause?: (clauseUid: string) => void;
}

const inputClass = "h-9 w-full rounded-md border px-2 text-sm text-foreground";
const labelClass = "block space-y-1 text-xs font-medium text-muted-foreground";

/**
 * Contract Clause Review: the stored PDF and its page text on the left, the
 * version-controlled clause record on the right. A material correction
 * returns the clause to verification; verifying and authorising for AI are a
 * Super Admin's separate, recorded decisions.
 */
const ClauseReviewPanel: React.FC<Props> = ({ clauseUid, pdfUrl, onClose, onChanged, onOpenClause }) => {
  const [view, setView] = useState<ClauseReviewView | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [page, setPage] = useState<number | null>(null);

  const [number, setNumber] = useState("");
  const [title, setTitle] = useState("");
  const [section, setSection] = useState("");
  const [part, setPart] = useState("");
  const [documentType, setDocumentType] = useState("");
  const [pageStart, setPageStart] = useState("");
  const [pageEnd, setPageEnd] = useState("");
  const [disciplines, setDisciplines] = useState("");
  const [related, setRelated] = useState("");
  const [sourceNote, setSourceNote] = useState("");
  const [text, setText] = useState("");
  const [reason, setReason] = useState("");
  const [secondNumber, setSecondNumber] = useState("");
  const [showOriginal, setShowOriginal] = useState(false);
  const textRef = useRef<HTMLTextAreaElement | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await getClauseReview(clauseUid);
      const clause = data.clause;
      setView(data);
      setNumber(clause.clause_no ?? "");
      setTitle(clause.clause_title ?? "");
      setSection(clause.contract_section ?? "");
      setPart(clause.special_conditions_part ?? "");
      setDocumentType(clause.document_type ?? "");
      setPageStart(clause.page_start ? String(clause.page_start) : "");
      setPageEnd(clause.page_end ? String(clause.page_end) : "");
      setDisciplines((clause.disciplines ?? []).join(", "));
      setRelated((clause.related_clause_nos ?? []).join(", "));
      setSourceNote(clause.source_note ?? "");
      setText(clause.cleaned_text ?? clause.text ?? "");
      setPage((current) => current ?? clause.page_start ?? null);
    } catch (err) {
      setError(extractErrorMessage(err, "The clause could not be loaded."));
    } finally {
      setLoading(false);
    }
  }, [clauseUid]);

  useEffect(() => {
    setPage(null);
    void load();
  }, [load]);

  const clause = view?.clause;
  const revision = clause?.record_revision ?? 0;
  const canCorrect = Boolean(view?.permissions.can_correct) && clause?.is_current !== false;
  const canReview = Boolean(view?.permissions.can_review);
  const reasonOk = reason.trim().length >= MIN_REASON;
  const stage = view ? workflowStage(view.review_state, Boolean(view.original_extraction)) : 0;

  /** Only what the person changed is sent; an untouched field is not a correction. */
  const changes = useMemo(() => {
    if (!clause) return {};
    const out: Partial<ClauseCorrection> = {};
    if (text !== (clause.cleaned_text ?? clause.text ?? "")) out.text = text;
    if (number.trim() !== (clause.clause_no ?? "")) out.clause_no = number.trim();
    if (title.trim() !== (clause.clause_title ?? "")) out.clause_title = title.trim();
    if (documentType.trim() !== (clause.document_type ?? "")) out.document_type = documentType.trim();
    if (section && section !== (clause.contract_section ?? "")) out.contract_section = section;
    if (part.trim() !== (clause.special_conditions_part ?? "")) {
      out.special_conditions_part = part.trim();
      out.contract_section = section || clause.contract_section || "special_conditions";
    }
    const start = Number(pageStart);
    const end = Number(pageEnd || pageStart);
    if (start && (start !== clause.page_start || end !== (clause.page_end ?? clause.page_start))) {
      out.page_start = start;
      out.page_end = end;
    }
    const nextDisciplines = parseList(disciplines, true);
    if (!sameList(clause.disciplines, nextDisciplines)) out.disciplines = nextDisciplines;
    const nextRelated = parseList(related);
    if (!sameList(clause.related_clause_nos, nextRelated)) out.related_clause_nos = nextRelated;
    if (sourceNote.trim() !== (clause.source_note ?? "")) out.source_note = sourceNote.trim();
    return out;
  }, [clause, text, number, title, documentType, section, part, pageStart, pageEnd, disciplines, related, sourceNote]);
  const changed = Object.keys(changes);
  const onlyNotes = changed.length > 0 && changed.every((key) => key === "related_clause_nos" || key === "source_note");

  const run = async (key: string, done: string, action: () => Promise<unknown>) => {
    setBusy(key);
    try {
      await action();
      toast.success(done);
      setReason("");
      onChanged?.();
      await load();
    } catch (err) {
      toast.error("Not saved", { description: extractErrorMessage(err) });
    } finally {
      setBusy(null);
    }
  };

  const onSave = () =>
    run(
      "save",
      onlyNotes ? "Saved" : "Correction saved. The clause is back at the verification stage.",
      () => correctClause(clauseUid, { ...changes, reason: reason.trim(), expected_revision: revision }),
    );

  const onDecision = (decision: ClauseReviewDecision, done: string) =>
    run(decision, done, () =>
      reviewClause(clauseUid, { decision, reason: reason.trim(), expected_revision: revision }),
    );

  const cursor = () => textRef.current?.selectionStart ?? 0;
  const saved = clause?.cleaned_text ?? clause?.text ?? "";
  const textUntouched = text === saved;

  const onSplit = () => {
    const at = cursor();
    if (at <= 0 || at >= saved.length) {
      toast.error("Place the cursor in the wording where the second clause begins.");
      return;
    }
    void run("split", "Clause split. Both parts await verification.", async () => {
      const result = await splitClause(clauseUid, {
        split_at: at,
        reason: reason.trim(),
        expected_revision: revision,
        second_clause_no: secondNumber.trim() || undefined,
      });
      setSecondNumber("");
      const second = result.parts[1];
      if (second) toast.message(`The second part is clause ${second.clause_no ?? "(no number)"}.`);
    });
  };

  const onGive = (direction: "previous" | "next") => {
    const neighbour = direction === "previous" ? view?.previous_clause : view?.next_clause;
    const at = cursor();
    if (!neighbour) return;
    if (at <= 0 || at >= saved.length) {
      toast.error("Place the cursor in the wording at the point where this clause should start or end.");
      return;
    }
    void run("boundary", "Boundary moved. Both clauses await verification.", () =>
      moveClauseBoundary({
        source_uid: clauseUid,
        target_uid: neighbour.clause_uid,
        take: direction === "previous" ? "start" : "end",
        split_at: at,
        reason: reason.trim(),
        expected_revisions: { [clauseUid]: revision, [neighbour.clause_uid]: neighbour.record_revision },
      }),
    );
  };

  const onMergeNext = () => {
    const next = view?.next_clause;
    if (!next) return;
    void run("merge", "Merged. The other record is retired, not deleted.", () =>
      mergeClauses({
        clause_uids: [clauseUid, next.clause_uid],
        reason: reason.trim(),
        separator: "line",
        expected_revisions: { [clauseUid]: revision, [next.clause_uid]: next.record_revision },
      }),
    );
  };

  if (loading && !view) {
    return (
      <div className="flex h-40 items-center justify-center text-muted-foreground">
        <Loader2 className="mr-2 h-5 w-5 animate-spin" /> Loading the clause…
      </div>
    );
  }
  if (error || !view || !clause) {
    return (
      <div className="space-y-3 p-6 text-center">
        <p className="text-sm text-red-600">{error ?? "The clause could not be loaded."}</p>
        <Button variant="outline" size="sm" onClick={onClose}>
          Back to the clause index
        </Button>
      </div>
    );
  }

  const original = view.original_extraction;
  const stands = view.precedence.this_clause_stands_at;
  const pdfSrc = pdfUrl && page ? `${pdfUrl}#page=${page}&toolbar=1&navpanes=0&view=FitH` : null;
  const shownPages = view.source_pages.filter((p) => !page || p.page_number === page);
  const structuralDisabled = !canCorrect || !reasonOk || busy !== null || !textUntouched;

  return (
    <div className="space-y-4 rounded-lg border p-4" data-testid="clause-review-panel">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <h2 className="text-lg font-semibold">Contract Clause Review</h2>
          <p className="text-sm text-muted-foreground">
            {view.document.title || view.document.filename || "Contract document"} · record revision {revision}
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Badge variant={REVIEW_STATE_VARIANT[view.review_state]}>{REVIEW_STATE_LABEL[view.review_state]}</Badge>
          <Button size="sm" variant="outline" onClick={onClose}>
            Back to the clause index
          </Button>
        </div>
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        {/* Left: the immutable source */}
        <section className="space-y-3 rounded-lg border p-3" aria-label="Original PDF">
          <div>
            <h3 className="flex items-center gap-2 font-semibold">
              <FileText className="h-4 w-4" /> Original PDF
            </h3>
            <p className="text-xs text-muted-foreground">Immutable contractual source. Nothing on this screen changes it.</p>
          </div>
          <div className="flex flex-wrap items-center gap-2 text-sm">
            <Button
              size="sm"
              variant="outline"
              aria-label="Previous page"
              disabled={!page || page <= 1}
              onClick={() => setPage((current) => (current && current > 1 ? current - 1 : current))}
            >
              <ArrowLeft className="h-4 w-4" />
            </Button>
            <span>
              Page {page ?? "\u2014"} of {view.document.page_count || "\u2014"}
            </span>
            <Button
              size="sm"
              variant="outline"
              aria-label="Next page"
              disabled={!page || (view.document.page_count > 0 && page >= view.document.page_count)}
              onClick={() => setPage((current) => (current ? current + 1 : current))}
            >
              <ArrowRight className="h-4 w-4" />
            </Button>
            {clause.page_start && page !== clause.page_start ? (
              <button type="button" className="text-xs text-blue-600 hover:underline" onClick={() => setPage(clause.page_start ?? null)}>
                Back to the clause's first page
              </button>
            ) : null}
          </div>
          {pdfSrc ? (
            <iframe key={pdfSrc} title="Source page of the contract PDF" src={pdfSrc} className="h-[28rem] w-full rounded border" />
          ) : (
            <p className="rounded border border-dashed p-3 text-xs text-muted-foreground">
              The PDF preview is not loaded here; the stored text of the page is below. Open the Document tab for the PDF.
            </p>
          )}
          <div>
            <p className="text-xs font-medium text-muted-foreground">Stored text of the source page (read-only)</p>
            {shownPages.length ? (
              shownPages.map((p) => (
                <pre key={p.page_number} className="mt-1 max-h-64 overflow-auto whitespace-pre-wrap rounded bg-muted/40 p-2 text-xs">
                  {p.text}
                </pre>
              ))
            ) : (
              <p className="mt-1 text-xs text-muted-foreground">
                Not among this clause's source pages ({clause.page_start}
                {clause.page_end && clause.page_end !== clause.page_start ? `\u2013${clause.page_end}` : ""}).
              </p>
            )}
          </div>
          <p className="rounded bg-muted/40 px-2 py-1 text-xs">
            Source: {clause.volume ? `${clause.volume}, ` : ""}
            {clause.contract_section === "special_conditions"
              ? partLabel(clause.special_conditions_part)
              : SECTION_OPTIONS.find((o) => o.value === clause.contract_section)?.label ?? clause.document_type ?? "document"}
            , page {clause.page_start ?? "\u2014"}
            {clause.page_end && clause.page_end !== clause.page_start ? `\u2013${clause.page_end}` : ""}
          </p>
        </section>

        {/* Right: the version-controlled record */}
        <section className="space-y-3 rounded-lg border p-3" aria-label="Editable clause record">
          <div>
            <h3 className="flex items-center gap-2 font-semibold">
              <FilePenLine className="h-4 w-4" /> Editable clause record
            </h3>
            <p className="text-xs text-muted-foreground">
              Version-controlled extraction. Extraction confidence: {clause.confidence ?? "\u2014"}
              {clause.verified_by ? ` · verified ${formatWhen(clause.verified_at)}` : " · not verified"}
            </p>
          </div>
          <div className="grid gap-2 md:grid-cols-2">
            <label className={labelClass}>
              Clause number
              <input aria-label="Clause number" className={inputClass} value={number} disabled={!canCorrect} onChange={(e) => setNumber(e.target.value)} />
            </label>
            <label className={labelClass}>
              Title
              <input aria-label="Clause title" className={inputClass} value={title} disabled={!canCorrect} onChange={(e) => setTitle(e.target.value)} />
            </label>
            <label className={labelClass}>
              Classification
              <select aria-label="Classification" className={inputClass} value={section} disabled={!canCorrect} onChange={(e) => setSection(e.target.value)}>
                <option value="">Not set</option>
                {SECTION_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
            </label>
            <label className={labelClass}>
              SCC part (1, 2 …; blank for GCC)
              <input aria-label="Special Conditions part" className={inputClass} value={part} disabled={!canCorrect || section === "general_conditions"} onChange={(e) => setPart(e.target.value)} />
            </label>
            <label className={labelClass}>
              Document type
              <input aria-label="Document type" className={inputClass} value={documentType} disabled={!canCorrect} onChange={(e) => setDocumentType(e.target.value)} />
            </label>
            <div className="grid grid-cols-2 gap-2">
              <label className={labelClass}>
                First page
                <input aria-label="First page" type="number" min={1} className={inputClass} value={pageStart} disabled={!canCorrect} onChange={(e) => setPageStart(e.target.value)} />
              </label>
              <label className={labelClass}>
                Last page
                <input aria-label="Last page" type="number" min={1} className={inputClass} value={pageEnd} disabled={!canCorrect} onChange={(e) => setPageEnd(e.target.value)} />
              </label>
            </div>
            <label className={labelClass}>
              Applicable work discipline
              <input aria-label="Applicable work discipline" className={inputClass} placeholder="for example: civil, e&m" value={disciplines} disabled={!canCorrect} onChange={(e) => setDisciplines(e.target.value)} />
            </label>
            <label className={labelClass}>
              Related contractual provisions
              <input aria-label="Related contractual provisions" className={inputClass} placeholder="for example: 8.4, 20.1" value={related} disabled={!canCorrect} onChange={(e) => setRelated(e.target.value)} />
            </label>
          </div>
          <label className={labelClass}>
            Note on the printed source
            <input aria-label="Note on the printed source" className={inputClass} placeholder="A misprint in the contract stays as printed; describe it here" value={sourceNote} disabled={!canCorrect} onChange={(e) => setSourceNote(e.target.value)} />
          </label>
          <label className={labelClass}>
            Corrected text
            <textarea
              ref={textRef}
              aria-label="Corrected text"
              className="min-h-[14rem] w-full rounded-md border p-2 text-sm text-foreground"
              value={text}
              disabled={!canCorrect}
              onChange={(e) => setText(e.target.value)}
            />
          </label>
          {original ? (
            <div>
              <button type="button" className="text-xs text-blue-600 hover:underline" onClick={() => setShowOriginal((v) => !v)}>
                {showOriginal ? "Hide" : "Show"} the text as first extracted
              </button>
              {showOriginal ? (
                <pre className="mt-1 max-h-48 overflow-auto whitespace-pre-wrap rounded bg-muted/40 p-2 text-xs" data-testid="original-extraction">
                  {String(original.text ?? "")}
                </pre>
              ) : null}
            </div>
          ) : (
            <p className="text-xs text-muted-foreground">Not corrected yet: this is the text as extracted.</p>
          )}

          <label className={labelClass}>
            Reason for this correction or decision (recorded with your name)
            <input aria-label="Reason" className={inputClass} placeholder="At least 10 characters" maxLength={500} value={reason} onChange={(e) => setReason(e.target.value)} />
          </label>
          {canCorrect ? (
            <div className="space-y-2">
              <Button size="sm" onClick={onSave} disabled={!changed.length || !reasonOk || busy !== null}>
                {busy === "save" ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : null}
                Save correction
              </Button>
              <div className="rounded-md border border-dashed p-2">
                <p className="text-xs text-muted-foreground">
                  Boundaries. Place the cursor in the corrected text, then choose. Save or undo any typed change first.
                </p>
                <div className="mt-2 flex flex-wrap items-center gap-2">
                  <Button size="sm" variant="outline" disabled={structuralDisabled || !view.previous_clause} onClick={() => onGive("previous")}>
                    Text before the cursor belongs to {view.previous_clause?.clause_no ?? "the previous clause"}
                  </Button>
                  <Button size="sm" variant="outline" disabled={structuralDisabled || !view.next_clause} onClick={() => onGive("next")}>
                    Text after the cursor belongs to {view.next_clause?.clause_no ?? "the next clause"}
                  </Button>
                  <Button size="sm" variant="outline" disabled={structuralDisabled || !view.next_clause} onClick={onMergeNext}>
                    Merge with next ({view.next_clause?.clause_no ?? "\u2014"})
                  </Button>
                </div>
                <div className="mt-2 flex flex-wrap items-center gap-2">
                  <input aria-label="Number of the second clause" className="h-9 w-40 rounded-md border px-2 text-sm" placeholder="Second clause no." value={secondNumber} onChange={(e) => setSecondNumber(e.target.value)} />
                  <Button size="sm" variant="outline" disabled={structuralDisabled} onClick={onSplit}>
                    Split at the cursor
                  </Button>
                </div>
              </div>
            </div>
          ) : (
            <p className="text-xs text-muted-foreground">
              {clause.is_current === false
                ? "This record is superseded and cannot be corrected."
                : "You can read this record. Correcting it needs the contract clause permissions for this project."}
            </p>
          )}
        </section>
      </div>

      {/* Review workflow */}
      <section className="space-y-2 border-t pt-3" aria-label="Review workflow">
        <h3 className="font-semibold">Review workflow</h3>
        <ol className="flex flex-wrap items-center gap-2 text-sm">
          {WORKFLOW_STAGES.map((name, index) => (
            <React.Fragment key={name}>
              {index ? <span aria-hidden="true">→</span> : null}
              <li
                aria-current={index === stage ? "step" : undefined}
                className={`rounded-md border px-2 py-1 ${index === stage ? "border-green-600 bg-green-50 font-medium text-green-800" : index < stage ? "bg-muted" : "text-muted-foreground"}`}
              >
                {name}
              </li>
            </React.Fragment>
          ))}
        </ol>
        <p className="text-xs text-muted-foreground">Every material correction returns the clause to the verification stage.</p>
        {clause.search_index_state && clause.search_index_state !== "indexed" && clause.search_index_state !== "removed" ? (
          <p className="text-xs text-amber-700">Search index: {clause.search_index_state.replace(/_/g, " ")}.</p>
        ) : null}
        {canReview ? (
          <div className="flex flex-wrap items-center gap-2">
            <Button size="sm" disabled={!reasonOk || busy !== null || changed.length > 0} onClick={() => onDecision("verify", "Verified as it now reads")}>
              Verify
            </Button>
            <Button size="sm" variant="outline" disabled={!reasonOk || busy !== null || view.review_state !== "verified"} onClick={() => onDecision("authorise", "Authorised for AI use")}>
              Authorise for AI use
            </Button>
            <Button size="sm" variant="outline" disabled={!reasonOk || busy !== null} onClick={() => onDecision("require_correction", "Marked as needing correction")}>
              Correction required
            </Button>
            {clause.withheld_from_ai ? (
              <Button size="sm" variant="outline" disabled={!reasonOk || busy !== null} onClick={() => onDecision("release", "Released")}>
                Release from withholding
              </Button>
            ) : (
              <Button size="sm" variant="outline" disabled={!reasonOk || busy !== null} onClick={() => onDecision("withhold", "Withheld from AI use")}>
                Withhold from AI use
              </Button>
            )}
            {clause.is_current === false ? (
              <Button size="sm" variant="outline" disabled={!reasonOk || busy !== null || Boolean(clause.merged_into)} onClick={() => onDecision("restore", "Restored as current")}>
                Restore as current
              </Button>
            ) : (
              <Button size="sm" variant="outline" disabled={!reasonOk || busy !== null} onClick={() => onDecision("supersede", "Marked superseded")}>
                Supersede or delete
              </Button>
            )}
          </div>
        ) : (
          <p className="text-xs text-muted-foreground">Verifying, authorising for AI use, withholding and superseding are a Super Admin's decisions.</p>
        )}
        <div className="flex flex-wrap gap-3 text-xs">
          {view.previous_clause ? (
            <button type="button" className="text-blue-600 hover:underline" onClick={() => onOpenClause?.(view.previous_clause!.clause_uid)}>
              ← Previous: {view.previous_clause.clause_no ?? "(no number)"} {view.previous_clause.clause_title ?? ""}
            </button>
          ) : null}
          {view.next_clause ? (
            <button type="button" className="text-blue-600 hover:underline" onClick={() => onOpenClause?.(view.next_clause!.clause_uid)}>
              Next: {view.next_clause.clause_no ?? "(no number)"} {view.next_clause.clause_title ?? ""} →
            </button>
          ) : null}
        </div>
      </section>

      {/* Precedence and amendments */}
      <section className="space-y-2 border-t pt-3" aria-label="Applicable contractual precedence">
        <h3 className="font-semibold">Applicable contractual precedence</h3>
        {view.precedence.profile ? (
          <p className="text-sm">
            {stands
              ? `This clause stands at ${stands.label} ${stands.name}, position ${stands.rank} of ${view.precedence.profile.entries.length}.`
              : "The project's order of priority does not place this clause's part of the document."}{" "}
            <span className="text-muted-foreground">Source: {view.precedence.profile.source_reference}.</span>
          </p>
        ) : null}
        {view.precedence.problem ? <p className="text-sm text-amber-700">Note: {view.precedence.problem}.</p> : null}
        {view.effective_by_part.length ? (
          <div className="grid gap-2 md:grid-cols-2">
            {view.effective_by_part.map((entry) => (
              <div key={entry.special_conditions_part ?? "none"} className="rounded-md border p-2 text-sm" data-testid={`effective-part-${entry.special_conditions_part ?? "none"}`}>
                <p className="font-medium">
                  {entry.special_conditions_part ? partLabel(entry.special_conditions_part) : "Discipline not covered"}
                  {entry.disciplines?.length ? ` (${entry.disciplines.join(", ")})` : ""}: {entry.status.replace(/_/g, " ")}
                </p>
                <p className="text-xs text-muted-foreground">
                  {entry.general_conditions_wording_applies === false
                    ? "The General Conditions wording does not apply under this part."
                    : "The General Conditions wording applies, as amended by the items below."}
                  {entry.items.length ? ` Items: ${entry.items.join(", ")}.` : " No item of this part touches the clause."}
                </p>
                {entry.effective_wording ? (
                  <p className="mt-1 whitespace-pre-wrap rounded bg-muted/40 p-2 text-xs">
                    <span className="font-medium">Effective wording, as recorded by a reviewer: </span>
                    {entry.effective_wording}
                  </p>
                ) : null}
                {entry.review_reasons.map((why) => (
                  <p key={why} className="text-xs text-amber-700">
                    Needs review: {why}.
                  </p>
                ))}
              </div>
            ))}
          </div>
        ) : null}
        {view.amendments.length ? (
          <div className="space-y-2">
            <h4 className="text-sm font-medium">Special Conditions provisions that touch clause {clause.clause_no}</h4>
            <p className="text-xs text-muted-foreground">
              Each part is kept as its own provision. The General Conditions wording above is never rewritten.
            </p>
            {view.amendments.map((item) => (
              <AmendmentClassificationEditor
                key={`${item.modification_id}:${item.record_revision ?? 0}`}
                item={item}
                defaultClauseNo={clause.clause_no}
                canCorrect={Boolean(view.permissions.can_correct)}
                canReview={canReview}
                onOpenPage={(target) => setPage(target)}
                onChanged={() => void load()}
              />
            ))}
          </div>
        ) : (
          <p className="text-sm text-muted-foreground">No Special Conditions provision is recorded against this clause number.</p>
        )}
      </section>

      {/* History */}
      <section className="space-y-2 border-t pt-3" aria-label="Revision history">
        <h3 className="font-semibold">Revision history</h3>
        {view.history.length ? (
          <ol className="space-y-2">
            {view.history.map((entry) => (
              <li key={entry.revision} className="rounded-md border p-2 text-sm">
                <p>
                  <span className="font-medium">
                    {entry.revision}. {actionLabel(entry)}
                  </span>{" "}
                  by {entry.actor_label || entry.actor_id || "unknown"} on {formatWhen(entry.at)}
                  {entry.material ? <span className="ml-2 text-xs text-amber-700">material</span> : null}
                </p>
                <p className="text-xs text-muted-foreground">Reason: {entry.reason}</p>
                {changedFields(entry).map((field) => (
                  <details key={field} className="text-xs">
                    <summary className="cursor-pointer">{field.replace(/_/g, " ")}</summary>
                    <p className="whitespace-pre-wrap text-muted-foreground">Before: {showValue(entry.before?.[field])}</p>
                    <p className="whitespace-pre-wrap">After: {showValue(entry.after?.[field])}</p>
                  </details>
                ))}
              </li>
            ))}
          </ol>
        ) : (
          <p className="text-sm text-muted-foreground">No correction or review decision has been recorded for this clause.</p>
        )}
      </section>
    </div>
  );
};

export default ClauseReviewPanel;

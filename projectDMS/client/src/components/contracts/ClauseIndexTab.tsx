import React, { useCallback, useEffect, useState } from "react";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Button } from "@/components/ui/button";
import Badge from "@/components/ui/badge";
import { toast } from "sonner";
import {
  Loader2,
  ExternalLink,
  FilePenLine,
  CheckCircle2,
  Ban,
  RefreshCw,
  RotateCw,
  GitMerge,
  Plus,
  Play,
  ShieldCheck,
  ListTree,
} from "lucide-react";
import {
  listDocumentClauses,
  updateClause,
  regenerateClauseEmbedding,
  mergeClauses,
  addMissingClause,
  runClauseIndexing,
  authoriseDocumentClauses,
  type ClauseRow,
} from "@/services/contracts-api";
import { extractErrorMessage } from "@/lib/error-logger";
import ContractStructurePanel from "./ContractStructurePanel";
import ClauseReviewPanel from "./ClauseReviewPanel";
import { sectionLabel } from "./contract-structure-format";
import { MIN_REASON, REVIEW_STATE_LABEL, REVIEW_STATE_VARIANT } from "./clause-review-format";

interface Props {
  documentId: string;
  onOpenPage?: (page: number) => void;
  /** The stored PDF as the viewer loaded it, shown beside a clause under review. */
  pdfUrl?: string | null;
}

const EMPTY_NEW_CLAUSE = { clause_no: "", clause_title: "", page_start: "", text: "", reason: "" };

const ClauseIndexTab: React.FC<Props> = ({ documentId, onOpenPage, pdfUrl }) => {
  const [clauses, setClauses] = useState<ClauseRow[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [busy, setBusy] = useState<string | null>(null);
  const [indexing, setIndexing] = useState(false);
  const [authorising, setAuthorising] = useState(false);
  const [authoriseReason, setAuthoriseReason] = useState<string | null>(null);
  const [showStructure, setShowStructure] = useState(false);
  const [reviewing, setReviewing] = useState<string | null>(null);
  const [stateFilter, setStateFilter] = useState<string>("");
  const [mergeReason, setMergeReason] = useState<string | null>(null);
  const [newClause, setNewClause] = useState<typeof EMPTY_NEW_CLAUSE | null>(null);

  const load = useCallback(async () => {
    if (!documentId) return;
    setLoading(true);
    setError(null);
    try {
      const data = await listDocumentClauses(documentId);
      setClauses(data.clauses || []);
    } catch (err) {
      setError(extractErrorMessage(err, "Failed to load clauses."));
    } finally {
      setLoading(false);
    }
  }, [documentId]);

  useEffect(() => {
    void load();
    setSelected(new Set());
    setReviewing(null);
  }, [load]);

  const applyRow = (row: ClauseRow) =>
    setClauses((prev) => prev.map((c) => (c.clause_uid === row.clause_uid ? { ...c, ...row } : c)));

  const runAction = useCallback(
    async (uid: string, label: string, fn: () => Promise<void>) => {
      setBusy(uid);
      try {
        await fn();
        toast.success(label);
      } catch (err) {
        toast.error(`${label} failed`, { description: extractErrorMessage(err) });
      } finally {
        setBusy(null);
      }
    },
    [],
  );

  const onVerify = (row: ClauseRow) =>
    void runAction(row.clause_uid, "Marked verified", async () => {
      applyRow(
        await updateClause(row.clause_uid, {
          mark_verified: true,
          expected_revision: row.record_revision ?? 0,
        }),
      );
    });

  const onSupersede = (row: ClauseRow) =>
    void runAction(row.clause_uid, row.is_superseded ? "Restored as current" : "Marked superseded", async () => {
      applyRow(
        await updateClause(row.clause_uid, {
          is_superseded: !row.is_superseded,
          expected_revision: row.record_revision ?? 0,
        }),
      );
    });

  const onRegenerate = (row: ClauseRow) =>
    void runAction(row.clause_uid, "Embedding queued", async () => {
      applyRow(await regenerateClauseEmbedding(row.clause_uid));
    });

  /** In reading order: the first keeps the merged wording, the others are retired. */
  const onMerge = () => {
    const rows = clauses.filter((c) => selected.has(c.clause_uid));
    const reason = (mergeReason || "").trim();
    if (rows.length < 2 || reason.length < MIN_REASON) return;
    void runAction("merge", "Clauses merged; the merged clause awaits verification", async () => {
      await mergeClauses({
        clause_uids: rows.map((row) => row.clause_uid),
        reason,
        expected_revisions: Object.fromEntries(rows.map((row) => [row.clause_uid, row.record_revision ?? 0])),
      });
      setSelected(new Set());
      setMergeReason(null);
      await load();
    });
  };

  const onAddClause = () => {
    if (!newClause) return;
    const page = Number(newClause.page_start);
    void runAction("add", "Clause added; it awaits verification", async () => {
      const added = await addMissingClause(documentId, {
        clause_no: newClause.clause_no.trim() || undefined,
        clause_title: newClause.clause_title.trim() || undefined,
        text: newClause.text,
        page_start: page,
        reason: newClause.reason.trim(),
      });
      setNewClause(null);
      await load();
      setReviewing(added.clause_uid);
    });
  };

  const onRunIndexing = useCallback(() => {
    if (!documentId) return;
    setIndexing(true);
    runClauseIndexing(documentId)
      .then(() => {
        toast.success("Clause indexing started", {
          description: "Running in the background — refresh in a moment to see clauses.",
        });
        window.setTimeout(() => void load(), 5000);
      })
      .catch((err) =>
        toast.error("Failed to start clause indexing", { description: extractErrorMessage(err) }),
      )
      .finally(() => setIndexing(false));
  }, [documentId, load]);

  const onAuthoriseDocument = useCallback(() => {
    const reason = (authoriseReason || "").trim();
    if (!documentId || reason.length < 10) return;
    setAuthorising(true);
    authoriseDocumentClauses(documentId, reason)
      .then((result) => {
        toast.success("Document authorised for AI use", {
          description:
            `${result.clauses_authorised} of ${result.clauses_total} clauses are now authorised.` +
            (result.clauses_awaiting_start_check
              ? ` ${result.clauses_awaiting_start_check} were left out: check where each starts and verify it by itself.`
              : ""),
        });
        setAuthoriseReason(null);
        return load();
      })
      .catch((err) =>
        toast.error("The document was not authorised", { description: extractErrorMessage(err) }),
      )
      .finally(() => setAuthorising(false));
  }, [authoriseReason, documentId, load]);

  const toggle = (uid: string) =>
    setSelected((prev) => {
      const next = new Set(prev);
      next.has(uid) ? next.delete(uid) : next.add(uid);
      return next;
    });

  const confidenceVariant = (c?: string | null) =>
    c === "high" ? "success" : c === "medium" ? "warning" : c === "low" ? "danger" : "neutral";

  if (loading) {
    return (
      <div className="flex h-40 items-center justify-center text-muted-foreground">
        <Loader2 className="mr-2 h-5 w-5 animate-spin" /> Loading clause index…
      </div>
    );
  }
  if (error) {
    return (
      <div className="p-6 text-center">
        <p className="text-sm text-red-600">{error}</p>
        <Button variant="outline" size="sm" className="mt-3" onClick={() => void load()}>
          Retry
        </Button>
      </div>
    );
  }
  if (reviewing) {
    return (
      <ClauseReviewPanel
        clauseUid={reviewing}
        pdfUrl={pdfUrl}
        onClose={() => {
          setReviewing(null);
          void load();
        }}
        onOpenClause={(uid) => setReviewing(uid)}
      />
    );
  }
  if (!clauses.length) {
    return (
      <div className="flex flex-col items-center gap-3 p-8 text-center">
        <p className="text-sm text-muted-foreground">
          No clause records yet. Run clause indexing to populate the Clause Index.
        </p>
        <div className="flex items-center gap-2">
          <Button size="sm" className="gap-2" onClick={onRunIndexing} disabled={indexing}>
            {indexing ? <Loader2 className="h-4 w-4 animate-spin" /> : <Play className="h-4 w-4" />}
            Run clause indexing
          </Button>
          <Button size="sm" variant="outline" className="gap-2" onClick={() => void load()}>
            <RotateCw className="h-4 w-4" /> Refresh
          </Button>
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2 px-1">
        <p className="text-sm text-muted-foreground">
          {clauses.length} clause records, {clauses.filter((c) => c.is_authorised_for_ai).length} authorised
          for AI
        </p>
        <div className="flex items-center gap-2">
          <select
            aria-label="Show clauses by review state"
            className="h-9 rounded-md border px-2 text-sm"
            value={stateFilter}
            onChange={(event) => setStateFilter(event.target.value)}
          >
            <option value="">All review states</option>
            {Object.entries(REVIEW_STATE_LABEL).map(([value, label]) => (
              <option key={value} value={value}>
                {label} ({clauses.filter((c) => c.review_state === value).length})
              </option>
            ))}
          </select>
          <Button
            size="sm"
            variant="outline"
            className="gap-2"
            disabled={selected.size < 2}
            onClick={() => setMergeReason((current) => (current === null ? "" : null))}
          >
            <GitMerge className="h-4 w-4" /> Merge selected ({selected.size})
          </Button>
          <Button
            size="sm"
            variant="outline"
            className="gap-2"
            onClick={() => setNewClause((current) => (current ? null : { ...EMPTY_NEW_CLAUSE }))}
          >
            <Plus className="h-4 w-4" /> Add missing clause
          </Button>
          <Button size="sm" variant="outline" className="gap-2" onClick={() => void load()}>
            <RotateCw className="h-4 w-4" /> Refresh
          </Button>
          <Button size="sm" className="gap-2" onClick={onRunIndexing} disabled={indexing}>
            {indexing ? <Loader2 className="h-4 w-4 animate-spin" /> : <Play className="h-4 w-4" />}
            Run indexing
          </Button>
          <Button
            size="sm"
            variant="outline"
            className="gap-2"
            onClick={() => setShowStructure((current) => !current)}
          >
            <ListTree className="h-4 w-4" /> Document structure
          </Button>
          <Button
            size="sm"
            variant="outline"
            className="gap-2"
            onClick={() => setAuthoriseReason((current) => (current === null ? "" : null))}
          >
            <ShieldCheck className="h-4 w-4" /> Authorise document for AI
          </Button>
        </div>
      </div>
      {mergeReason !== null && (
        <div className="space-y-2 rounded-md border p-3">
          <p className="text-sm">
            The selected records are joined in page order into the first one. The others are retired, not deleted,
            and the merged clause goes back to verification.
          </p>
          <div className="flex flex-wrap items-center gap-2">
            <input
              aria-label="Reason for merging"
              className="h-9 min-w-[18rem] flex-1 rounded-md border px-3 text-sm"
              placeholder="Reason, for example: one clause printed across two pages"
              maxLength={500}
              value={mergeReason}
              onChange={(event) => setMergeReason(event.target.value)}
            />
            <Button
              size="sm"
              onClick={onMerge}
              disabled={busy !== null || selected.size < 2 || mergeReason.trim().length < MIN_REASON}
            >
              Merge
            </Button>
            <Button size="sm" variant="outline" onClick={() => setMergeReason(null)}>
              Cancel
            </Button>
          </div>
        </div>
      )}
      {newClause && (
        <div className="space-y-2 rounded-md border p-3">
          <p className="text-sm">
            Add a clause the reader missed, exactly as printed. It is recorded as added by you and must be verified
            before it can be authorised for AI use.
          </p>
          <div className="grid gap-2 md:grid-cols-3">
            <input
              aria-label="New clause number"
              className="h-9 rounded-md border px-3 text-sm"
              placeholder="Clause number"
              value={newClause.clause_no}
              onChange={(event) => setNewClause({ ...newClause, clause_no: event.target.value })}
            />
            <input
              aria-label="New clause title"
              className="h-9 rounded-md border px-3 text-sm"
              placeholder="Title"
              value={newClause.clause_title}
              onChange={(event) => setNewClause({ ...newClause, clause_title: event.target.value })}
            />
            <input
              aria-label="New clause page"
              type="number"
              min={1}
              className="h-9 rounded-md border px-3 text-sm"
              placeholder="PDF page it starts on"
              value={newClause.page_start}
              onChange={(event) => setNewClause({ ...newClause, page_start: event.target.value })}
            />
          </div>
          <textarea
            aria-label="New clause wording"
            className="min-h-[6rem] w-full rounded-md border p-2 text-sm"
            placeholder="Wording, as printed"
            value={newClause.text}
            onChange={(event) => setNewClause({ ...newClause, text: event.target.value })}
          />
          <div className="flex flex-wrap items-center gap-2">
            <input
              aria-label="Reason for adding the clause"
              className="h-9 min-w-[18rem] flex-1 rounded-md border px-3 text-sm"
              placeholder="Reason (at least 10 characters)"
              maxLength={500}
              value={newClause.reason}
              onChange={(event) => setNewClause({ ...newClause, reason: event.target.value })}
            />
            <Button
              size="sm"
              onClick={onAddClause}
              disabled={
                busy !== null ||
                !newClause.text.trim() ||
                !(Number(newClause.page_start) >= 1) ||
                !(newClause.clause_no.trim() || newClause.clause_title.trim()) ||
                newClause.reason.trim().length < MIN_REASON
              }
            >
              Add clause
            </Button>
            <Button size="sm" variant="outline" onClick={() => setNewClause(null)}>
              Cancel
            </Button>
          </div>
        </div>
      )}
      {showStructure && (
        <ContractStructurePanel documentId={documentId} onOpenPage={onOpenPage} onChanged={() => void load()} />
      )}
      {authoriseReason !== null && (
        <div className="space-y-2 rounded-md border p-3">
          <p className="text-sm">
            This authorises every current clause of this document for use by the drafting assistant. Only a
            Super Admin can do it, and the decision is recorded with your name and this reason. Cover and
            contents lines are left out, and a document whose structure is read but not confirmed is refused.
          </p>
          <div className="flex flex-wrap items-center gap-2">
            <input
              aria-label="Reason for authorising this document"
              className="h-9 min-w-[18rem] flex-1 rounded-md border px-3 text-sm"
              placeholder="Reason, for example: checked against the signed contract"
              maxLength={500}
              value={authoriseReason}
              onChange={(event) => setAuthoriseReason(event.target.value)}
            />
            <Button
              size="sm"
              className="gap-2"
              onClick={onAuthoriseDocument}
              disabled={authorising || authoriseReason.trim().length < 10}
            >
              {authorising ? <Loader2 className="h-4 w-4 animate-spin" /> : <ShieldCheck className="h-4 w-4" />}
              Authorise
            </Button>
            <Button size="sm" variant="outline" onClick={() => setAuthoriseReason(null)} disabled={authorising}>
              Cancel
            </Button>
          </div>
        </div>
      )}
      <div className="overflow-auto rounded-md border">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead className="w-8" />
              <TableHead>Clause No.</TableHead>
              <TableHead>Title</TableHead>
              <TableHead>Type</TableHead>
              <TableHead>Page</TableHead>
              <TableHead>Confidence</TableHead>
              <TableHead>Status</TableHead>
              <TableHead>Embedding</TableHead>
              <TableHead>Review</TableHead>
              <TableHead className="text-right">Actions</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {clauses
              .filter((row) => !stateFilter || row.review_state === stateFilter)
              .map((row) => (
              <TableRow key={row.clause_uid} className={row.is_superseded ? "opacity-60" : ""}>
                <TableCell>
                  <input
                    type="checkbox"
                    className="h-4 w-4"
                    checked={selected.has(row.clause_uid)}
                    onChange={() => toggle(row.clause_uid)}
                  />
                </TableCell>
                <TableCell className="font-mono text-xs">
                  {row.clause_no ||
                    (row.chunk_type === "table"
                      ? row.table_type === "boq"
                        ? "BOQ"
                        : "TABLE"
                      : "—")}
                  {row.chunk_total && row.chunk_total > 1 ? ` (${row.chunk_part}/${row.chunk_total})` : ""}
                </TableCell>
                <TableCell className="max-w-[220px] truncate" title={row.clause_title || row.table_title || ""}>
                  {row.clause_title || row.table_title || "—"}
                  {row.table_type === "boq" && Array.isArray(row.table_rows)
                    ? ` (${row.table_rows.length} items)`
                    : ""}
                </TableCell>
                <TableCell className="text-xs">
                  {sectionLabel(row)}
                  {row.excluded_from_ai ? <span className="text-muted-foreground"> (not a provision)</span> : null}
                </TableCell>
                <TableCell className="text-xs">
                  {row.page_start ? (
                    <button
                      type="button"
                      className="text-blue-600 hover:underline"
                      onClick={() => onOpenPage?.(row.page_start as number)}
                      title="Open source page"
                    >
                      {row.page_start}
                      {row.page_end && row.page_end !== row.page_start ? `–${row.page_end}` : ""}
                    </button>
                  ) : (
                    "—"
                  )}
                </TableCell>
                <TableCell>
                  <Badge variant={confidenceVariant(row.confidence)}>{row.confidence || "—"}</Badge>
                </TableCell>
                <TableCell>
                  <Badge variant={row.is_superseded ? "warning" : "success"}>
                    {row.is_superseded ? "Superseded" : "Current"}
                  </Badge>
                </TableCell>
                <TableCell className="text-xs">{row.embedding_status || "—"}</TableCell>
                <TableCell>
                  {row.review_state ? (
                    <Badge variant={REVIEW_STATE_VARIANT[row.review_state]}>
                      {REVIEW_STATE_LABEL[row.review_state]}
                    </Badge>
                  ) : (
                    <Badge variant={row.quality_status === "validated" ? "success" : "warning"}>
                      {row.quality_status === "validated"
                        ? row.verified_by
                          ? "Verified"
                          : "Validated"
                        : "Needs review"}
                    </Badge>
                  )}
                  {row.start_needs_review ? (
                    <div
                      className="mt-1 text-xs text-amber-700"
                      title={
                        row.starts_mid_paragraph
                          ? "In the PDF this clause number stands inside a running paragraph. Compare the wording with the page before verifying."
                          : "The first lines of this clause were taken from above its number in the PDF. Compare the wording with the page before verifying."
                      }
                    >
                      Check where it starts
                    </div>
                  ) : null}
                </TableCell>
                <TableCell>
                  <div className="flex items-center justify-end gap-1">
                    {row.page_start ? (
                      <IconBtn title="Open source page" onClick={() => onOpenPage?.(row.page_start as number)}>
                        <ExternalLink className="h-3.5 w-3.5" />
                      </IconBtn>
                    ) : null}
                    <IconBtn title="Review and correct" onClick={() => setReviewing(row.clause_uid)}>
                      <FilePenLine className="h-3.5 w-3.5" />
                    </IconBtn>
                    <IconBtn title="Mark verified" onClick={() => onVerify(row)} disabled={busy === row.clause_uid}>
                      <CheckCircle2 className="h-3.5 w-3.5" />
                    </IconBtn>
                    <IconBtn
                      title={row.is_superseded ? "Restore as current" : "Mark superseded"}
                      onClick={() => onSupersede(row)}
                      disabled={busy === row.clause_uid}
                    >
                      <Ban className="h-3.5 w-3.5" />
                    </IconBtn>
                    <IconBtn title="Regenerate embedding" onClick={() => onRegenerate(row)} disabled={busy === row.clause_uid}>
                      <RefreshCw className="h-3.5 w-3.5" />
                    </IconBtn>
                  </div>
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </div>
    </div>
  );
};

const IconBtn: React.FC<{
  title: string;
  onClick: () => void;
  disabled?: boolean;
  children: React.ReactNode;
}> = ({ title, onClick, disabled, children }) => (
  <button
    type="button"
    title={title}
    onClick={onClick}
    disabled={disabled}
    className="rounded p-1 text-gray-500 hover:bg-gray-100 hover:text-gray-800 disabled:opacity-40"
  >
    {children}
  </button>
);

export default ClauseIndexTab;

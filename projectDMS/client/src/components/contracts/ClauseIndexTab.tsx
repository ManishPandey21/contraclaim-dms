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
  Pencil,
  CheckCircle2,
  Ban,
  RefreshCw,
  RotateCw,
  Scissors,
  GitMerge,
  Play,
  ShieldCheck,
  ListTree,
} from "lucide-react";
import {
  listDocumentClauses,
  updateClause,
  regenerateClauseEmbedding,
  splitClause,
  mergeClauses,
  runClauseIndexing,
  authoriseDocumentClauses,
  type ClauseRow,
} from "@/services/contracts-api";
import { extractErrorMessage } from "@/lib/error-logger";
import ContractStructurePanel from "./ContractStructurePanel";
import { sectionLabel } from "./contract-structure-format";

interface Props {
  documentId: string;
  onOpenPage?: (page: number) => void;
}

const ClauseIndexTab: React.FC<Props> = ({ documentId, onOpenPage }) => {
  const [clauses, setClauses] = useState<ClauseRow[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [busy, setBusy] = useState<string | null>(null);
  const [indexing, setIndexing] = useState(false);
  const [authorising, setAuthorising] = useState(false);
  const [authoriseReason, setAuthoriseReason] = useState<string | null>(null);
  const [showStructure, setShowStructure] = useState(false);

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

  const onEditTitle = (row: ClauseRow) => {
    const next = window.prompt("Edit clause title", row.clause_title || "");
    if (next === null || next === row.clause_title) return;
    void runAction(row.clause_uid, "Title updated", async () => {
      applyRow(await updateClause(row.clause_uid, { clause_title: next }));
    });
  };

  const onVerify = (row: ClauseRow) =>
    void runAction(row.clause_uid, "Marked verified", async () => {
      applyRow(await updateClause(row.clause_uid, { mark_verified: true }));
    });

  const onSupersede = (row: ClauseRow) =>
    void runAction(row.clause_uid, row.is_superseded ? "Restored as current" : "Marked superseded", async () => {
      applyRow(await updateClause(row.clause_uid, { is_superseded: !row.is_superseded }));
    });

  const onRegenerate = (row: ClauseRow) =>
    void runAction(row.clause_uid, "Embedding queued", async () => {
      applyRow(await regenerateClauseEmbedding(row.clause_uid));
    });

  const onSplit = (row: ClauseRow) => {
    const raw = window.prompt("Split at character offset", "");
    const at = Number(raw);
    if (!raw || !Number.isFinite(at) || at <= 0) return;
    void runAction(row.clause_uid, "Clause split", async () => {
      await splitClause(row.clause_uid, at);
      await load();
    });
  };

  const onMerge = () => {
    const uids = [...selected];
    if (uids.length < 2) return;
    void runAction("merge", "Clauses merged", async () => {
      await mergeClauses(uids);
      setSelected(new Set());
      await load();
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
          <Button size="sm" variant="outline" className="gap-2" disabled={selected.size < 2} onClick={onMerge}>
            <GitMerge className="h-4 w-4" /> Merge selected ({selected.size})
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
            {clauses.map((row) => (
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
                  <Badge variant={row.quality_status === "validated" ? "success" : "warning"}>
                    {row.quality_status === "validated"
                      ? row.verified_by
                        ? "Verified"
                        : "Validated"
                      : "Needs review"}
                  </Badge>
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
                    <IconBtn title="Edit title" onClick={() => onEditTitle(row)}>
                      <Pencil className="h-3.5 w-3.5" />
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
                    <IconBtn title="Split clause" onClick={() => onSplit(row)} disabled={busy === row.clause_uid}>
                      <Scissors className="h-3.5 w-3.5" />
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

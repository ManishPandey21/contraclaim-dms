import React, { useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import Badge from "@/components/ui/badge";
import { toast } from "sonner";
import { Loader2 } from "lucide-react";
import {
  classifySpecialConditionItem,
  correctSpecialConditionItem,
  splitSpecialConditionItem,
  type AmendmentClassification,
  type AmendmentTarget,
  type SpecialConditionItem,
} from "@/services/contracts-api";
import { extractErrorMessage } from "@/lib/error-logger";
import {
  CLASSIFICATIONS,
  MIN_REASON,
  TARGET_SCOPES,
  classificationLabel,
  needsExpressWords,
  parseList,
  partLabel,
  startingClassification,
} from "./clause-review-format";

interface Props {
  item: SpecialConditionItem;
  /** The General Conditions clause on screen, offered as the default target. */
  defaultClauseNo?: string | null;
  canCorrect: boolean;
  canReview: boolean;
  onOpenPage?: (page: number) => void;
  onChanged: () => void;
}

/**
 * One Special Conditions provision: its wording as stored (correctable), an
 * explicit classification, and the exact clause, paragraph or sentence of the
 * General Conditions it affects. Each part's provision is its own record;
 * nothing here joins Part 1 with Part 2.
 */
const AmendmentClassificationEditor: React.FC<Props> = ({
  item,
  defaultClauseNo,
  canCorrect,
  canReview,
  onOpenPage,
  onChanged,
}) => {
  const first = item.targets?.[0];
  const [classification, setClassification] = useState<string>(startingClassification(item));
  const [clauseNo, setClauseNo] = useState(first?.base_clause_no ?? item.base_clause_no ?? defaultClauseNo ?? "");
  const [scope, setScope] = useState<string>(first?.scope ?? "clause");
  const [locator, setLocator] = useState(first?.locator ?? "");
  const [affected, setAffected] = useState(first?.affected_text ?? "");
  const [basis, setBasis] = useState(item.express_basis ?? item.effect_phrase ?? "");
  const [disciplines, setDisciplines] = useState((item.disciplines ?? []).join(", "));
  const [effective, setEffective] = useState(item.effective_text ?? "");
  const [text, setText] = useState(item.text ?? "");
  const [editingText, setEditingText] = useState(false);
  const [note, setNote] = useState(item.source_note ?? "");
  const [splitNo, setSplitNo] = useState("");
  const textRef = useRef<HTMLTextAreaElement | null>(null);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState<string | null>(null);

  const revision = item.record_revision ?? 0;
  const reasonOk = reason.trim().length >= MIN_REASON;
  const independent = classification === "new_independent_provision";
  const undecided = classification === "applicability_requires_review";
  const hint = CLASSIFICATIONS.find((entry) => entry.value === classification)?.hint;

  const run = async (key: string, done: string, action: () => Promise<unknown>) => {
    setBusy(key);
    try {
      await action();
      toast.success(done);
      setReason("");
      onChanged();
    } catch (err) {
      toast.error("Not saved", { description: extractErrorMessage(err) });
    } finally {
      setBusy(null);
    }
  };

  const onClassify = () =>
    run("classify", undecided ? "Recorded as needing contractual review" : "Classification recorded", () => {
      const targets: AmendmentTarget[] =
        independent || !clauseNo.trim()
          ? []
          : [
              {
                base_clause_no: clauseNo.trim(),
                scope: scope as AmendmentTarget["scope"],
                locator: locator.trim(),
                affected_text: affected.trim(),
              },
            ];
      return classifySpecialConditionItem({
        modification_id: item.modification_id,
        classification: classification as AmendmentClassification,
        targets,
        express_basis: basis.trim() || undefined,
        disciplines: parseList(disciplines, true),
        effective_text: effective,
        verified: !undecided,
        reason: reason.trim(),
        expected_revision: revision,
      });
    });

  const onCorrectText = () =>
    run("text", "Wording corrected; its verification is withdrawn", async () => {
      await correctSpecialConditionItem({
        modification_id: item.modification_id,
        reason: reason.trim(),
        expected_revision: revision,
        text,
      });
      setEditingText(false);
    });

  const onSaveNote = () =>
    run("note", "Note on the printed source saved", () =>
      correctSpecialConditionItem({
        modification_id: item.modification_id,
        reason: reason.trim(),
        expected_revision: revision,
        source_note: note.trim(),
      }),
    );

  const onSplit = () => {
    const at = textRef.current?.selectionStart ?? 0;
    if (text !== (item.text ?? "")) {
      toast.error("Save or cancel the wording change before splitting");
      return;
    }
    if (at <= 0 || at >= text.length) {
      toast.error("Place the cursor where the second provision begins");
      return;
    }
    return run("split", `Item divided; ${splitNo.trim()} is a provision of its own`, async () => {
      await splitSpecialConditionItem({
        modification_id: item.modification_id,
        split_at: at,
        new_item_no: splitNo.trim(),
        reason: reason.trim(),
        expected_revision: revision,
      });
      setEditingText(false);
      setSplitNo("");
    });
  };

  return (
    <div className="space-y-3 rounded-md border p-3" data-testid={`amendment-${item.modification_id}`}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="text-sm font-medium">
          {partLabel(item.special_conditions_part)}, item {item.item_no}
          {item.title ? `: ${item.title}` : ""}
          {item.part_scope ? <span className="ml-2 font-normal text-muted-foreground">({item.part_scope})</span> : null}
        </div>
        <div className="flex items-center gap-2">
          <Badge variant={item.verified ? "success" : item.requires_contractual_review ? "danger" : "warning"}>
            {item.verified
              ? "Classification verified"
              : item.requires_contractual_review
                ? "Needs contractual review"
                : "Not verified"}
          </Badge>
          {item.page_start ? (
            <button
              type="button"
              className="text-xs text-blue-600 hover:underline"
              onClick={() => onOpenPage?.(item.page_start as number)}
            >
              Page {item.page_start}
              {item.page_end && item.page_end !== item.page_start ? `\u2013${item.page_end}` : ""}
            </button>
          ) : null}
        </div>
      </div>

      {editingText ? (
        <textarea
          ref={textRef}
          aria-label={`Wording of item ${item.item_no}`}
          className="min-h-[8rem] w-full rounded-md border p-2 text-sm"
          value={text}
          onChange={(event) => setText(event.target.value)}
        />
      ) : (
        <p className="whitespace-pre-wrap rounded bg-muted/40 p-2 text-sm">{item.text}</p>
      )}
      {item.corrected_by_person ? (
        <p className="text-xs text-muted-foreground">
          {item.origin === "added_by_person"
            ? "Added by a person from the printed page."
            : "Wording corrected by a person; the first reading is kept in its history."}
        </p>
      ) : null}
      {canCorrect ? (
        <div className="flex flex-wrap items-center gap-2">
          {editingText ? (
            <>
              <Button size="sm" onClick={onCorrectText} disabled={!reasonOk || busy !== null || text === item.text}>
                {busy === "text" ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : null}
                Save corrected wording
              </Button>
              <Button
                size="sm"
                variant="outline"
                onClick={() => {
                  setEditingText(false);
                  setText(item.text ?? "");
                }}
              >
                Cancel
              </Button>
              <input
                aria-label={`Number of the second provision of item ${item.item_no}`}
                className="h-8 w-28 rounded-md border px-2 text-sm"
                placeholder={`${item.item_no}(b)`}
                value={splitNo}
                onChange={(event) => setSplitNo(event.target.value)}
              />
              <Button size="sm" variant="outline" onClick={onSplit} disabled={!reasonOk || busy !== null || !splitNo.trim()}>
                Split at the cursor
              </Button>
            </>
          ) : (
            <Button size="sm" variant="outline" onClick={() => setEditingText(true)}>
              Correct this wording
            </Button>
          )}
        </div>
      ) : null}

      {canCorrect || item.source_note ? (
        <div className="flex flex-wrap items-end gap-2">
          <label className="min-w-[16rem] flex-1 space-y-1 text-xs font-medium text-muted-foreground">
            Note on the printed source
            <input
              aria-label={`Note on the printed source of item ${item.item_no}`}
              className="h-9 w-full rounded-md border px-2 text-sm text-foreground"
              placeholder="A misprint in the contract stays as printed; describe it here"
              value={note}
              disabled={!canCorrect}
              onChange={(event) => setNote(event.target.value)}
            />
          </label>
          {canCorrect ? (
            <Button size="sm" variant="outline" onClick={onSaveNote} disabled={!reasonOk || busy !== null || note.trim() === (item.source_note ?? "")}>
              Save note
            </Button>
          ) : null}
        </div>
      ) : null}

      <div className="grid gap-2 md:grid-cols-2">
        <label className="space-y-1 text-xs font-medium text-muted-foreground">
          Amendment classification
          <select
            aria-label={`Classification of item ${item.item_no}`}
            className="h-9 w-full rounded-md border px-2 text-sm text-foreground"
            value={classification}
            disabled={!canReview}
            onChange={(event) => setClassification(event.target.value)}
          >
            <option value="">Not classified</option>
            {CLASSIFICATIONS.map((entry) => (
              <option key={entry.value} value={entry.value}>
                {entry.label}
              </option>
            ))}
          </select>
        </label>
        <label className="space-y-1 text-xs font-medium text-muted-foreground">
          Applicable discipline
          <input
            aria-label={`Disciplines of item ${item.item_no}`}
            className="h-9 w-full rounded-md border px-2 text-sm text-foreground"
            placeholder="for example: civil"
            value={disciplines}
            disabled={!canReview}
            onChange={(event) => setDisciplines(event.target.value)}
          />
        </label>
      </div>
      {hint ? <p className="text-xs text-muted-foreground">{hint}</p> : null}
      {!item.amendment_classification && item.proposed_classification ? (
        <p className="text-xs text-amber-700">
          Proposed from the wording: {classificationLabel(item.proposed_classification)}. Nothing is recorded until
          a Super Admin saves it.
        </p>
      ) : null}

      {!independent ? (
        <div className="grid gap-2 md:grid-cols-3">
          <label className="space-y-1 text-xs font-medium text-muted-foreground">
            GCC clause affected
            <input
              aria-label={`GCC clause affected by item ${item.item_no}`}
              className="h-9 w-full rounded-md border px-2 text-sm text-foreground"
              value={clauseNo}
              disabled={!canReview}
              onChange={(event) => setClauseNo(event.target.value)}
            />
          </label>
          <label className="space-y-1 text-xs font-medium text-muted-foreground">
            What part of it
            <select
              aria-label={`Extent affected by item ${item.item_no}`}
              className="h-9 w-full rounded-md border px-2 text-sm text-foreground"
              value={scope}
              disabled={!canReview}
              onChange={(event) => setScope(event.target.value)}
            >
              {TARGET_SCOPES.map((entry) => (
                <option key={entry.value} value={entry.value}>
                  {entry.label}
                </option>
              ))}
            </select>
          </label>
          <label className="space-y-1 text-xs font-medium text-muted-foreground">
            Where in the clause
            <input
              aria-label={`Place affected by item ${item.item_no}`}
              className="h-9 w-full rounded-md border px-2 text-sm text-foreground"
              placeholder="for example: first paragraph, item (i)"
              value={locator}
              disabled={!canReview}
              onChange={(event) => setLocator(event.target.value)}
            />
          </label>
          <label className="space-y-1 text-xs font-medium text-muted-foreground md:col-span-3">
            GCC wording affected (quote)
            <textarea
              aria-label={`GCC wording affected by item ${item.item_no}`}
              className="min-h-[3.5rem] w-full rounded-md border p-2 text-sm text-foreground"
              value={affected}
              disabled={!canReview}
              onChange={(event) => setAffected(event.target.value)}
            />
          </label>
        </div>
      ) : null}

      {needsExpressWords(classification) ? (
        <label className="block space-y-1 text-xs font-medium text-muted-foreground">
          Words of the Special Conditions that expressly replace or delete the whole clause (quote exactly)
          <input
            aria-label={`Express words of item ${item.item_no}`}
            className="h-9 w-full rounded-md border px-2 text-sm text-foreground"
            value={basis}
            disabled={!canReview}
            onChange={(event) => setBasis(event.target.value)}
          />
        </label>
      ) : null}

      <label className="block space-y-1 text-xs font-medium text-muted-foreground">
        Effective wording for this part's work (optional; recorded for {partLabel(item.special_conditions_part)} only)
        <textarea
          aria-label={`Effective wording under item ${item.item_no}`}
          className="min-h-[3.5rem] w-full rounded-md border p-2 text-sm text-foreground"
          value={effective}
          disabled={!canReview}
          onChange={(event) => setEffective(event.target.value)}
        />
      </label>

      {canReview || canCorrect ? (
        <div className="flex flex-wrap items-center gap-2">
          <input
            aria-label={`Reason for item ${item.item_no}`}
            className="h-9 min-w-[16rem] flex-1 rounded-md border px-3 text-sm"
            placeholder="Reason (at least 10 characters)"
            maxLength={500}
            value={reason}
            onChange={(event) => setReason(event.target.value)}
          />
          {canReview ? (
            <Button size="sm" onClick={onClassify} disabled={!reasonOk || !classification || busy !== null}>
              {busy === "classify" ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : null}
              {undecided ? "Record as needing review" : "Save and verify classification"}
            </Button>
          ) : null}
        </div>
      ) : null}
      {!canReview ? (
        <p className="text-xs text-muted-foreground">Only a Super Admin classifies and verifies a provision.</p>
      ) : null}
    </div>
  );
};

export default AmendmentClassificationEditor;

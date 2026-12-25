import AmendmentClassificationEditor from "./AmendmentClassificationEditor";
import React, { useCallback, useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import Badge from "@/components/ui/badge";
import { toast } from "sonner";
import { Loader2, Plus, Trash2 } from "lucide-react";
import {
  addSpecialConditionItem,
  confirmContractStructure,
  rebuildGeneralConditions,
  type GeneralConditionsRebuildSummary,
  getContractStructure,
  getPrecedenceProfile,
  proposeContractStructure,
  savePrecedenceProfile,
  verifySpecialConditionItem,
  type ContractSection,
  type ContractSectionKind,
  type ContractStructureView,
  type PrecedenceProfile,
  type SpecialConditionItem,
} from "@/services/contracts-api";
import { extractErrorMessage } from "@/lib/error-logger";
import { entriesToText, rulesToText, textToEntries, textToRules } from "./contract-structure-format";

interface Props {
  documentId: string;
  onOpenPage?: (page: number) => void;
  /** Called after a confirmation, so the clause table shows the new sections. */
  onChanged?: () => void;
}

const KINDS: Array<{ value: ContractSectionKind; label: string }> = [
  { value: "cover", label: "Cover or divider" },
  { value: "contents", label: "Contents" },
  { value: "general_conditions", label: "General Conditions" },
  { value: "special_conditions", label: "Special Conditions" },
  { value: "schedule", label: "Schedule or form" },
  { value: "unclassified", label: "Not classified" },
];

const EFFECTS: Array<{ value: string; label: string }> = [
  { value: "unstated", label: "Not stated in the document" },
  { value: "supplements", label: "Adds to the clause" },
  { value: "partially_modifies", label: "Changes part of the clause" },
  { value: "substitutes", label: "Replaces the clause" },
  { value: "deletes", label: "Deletes the clause" },
  { value: "disapplies", label: "Clause does not apply" },
  { value: "read_with", label: "Read with the clause" },
  { value: "additional_clause", label: "Additional clause" },
  { value: "preamble", label: "Preamble" },
  { value: "not_used", label: "Not used" },
];

const MIN_REASON = 10;

const ContractStructurePanel: React.FC<Props> = ({ documentId, onOpenPage, onChanged }) => {
  const [view, setView] = useState<ContractStructureView | null>(null);
  const [sections, setSections] = useState<ContractSection[]>([]);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState<string | null>(null);
  const [reason, setReason] = useState("");
  const [openItem, setOpenItem] = useState<string | null>(null);
  const [missing, setMissing] = useState({ part: "", item_no: "", title: "", text: "", page: "" });
  const [effects, setEffects] = useState<Record<string, string>>({});
  const [profile, setProfile] = useState<PrecedenceProfile | null>(null);
  const [sourceReference, setSourceReference] = useState("");
  const [entriesText, setEntriesText] = useState("");
  const [rulesText, setRulesText] = useState("");
  const [discrepancyRule, setDiscrepancyRule] = useState("");
  const [profileConfirmed, setProfileConfirmed] = useState(false);
  const [rebuilt, setRebuilt] = useState<GeneralConditionsRebuildSummary | null>(null);

  const reasonOk = reason.trim().length >= MIN_REASON;

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [structure, stored] = await Promise.all([
        getContractStructure(documentId),
        getPrecedenceProfile().catch(() => null),
      ]);
      setView(structure);
      setSections(structure.structure?.sections ?? []);
      setProfile(stored);
      setSourceReference(stored?.source_reference ?? "");
      setEntriesText(entriesToText(stored));
      setRulesText(rulesToText(stored));
      setDiscrepancyRule(stored?.discrepancy_rule ?? "");
      setProfileConfirmed(Boolean(stored?.confirmed));
    } catch (err) {
      toast.error("The document's structure could not be loaded", { description: extractErrorMessage(err) });
    } finally {
      setLoading(false);
    }
  }, [documentId]);

  useEffect(() => {
    void load();
  }, [load]);

  const run = async (key: string, done: string, action: () => Promise<unknown>) => {
    setBusy(key);
    try {
      await action();
      toast.success(done);
      await load();
    } catch (err) {
      toast.error("Not done", { description: extractErrorMessage(err) });
    } finally {
      setBusy(null);
    }
  };

  const editSection = (index: number, patch: Partial<ContractSection>) =>
    setSections((current) => current.map((section, i) => (i === index ? { ...section, ...patch } : section)));

  const onConfirm = () =>
    run("confirm", "Structure confirmed", async () => {
      await confirmContractStructure(documentId, reason.trim(), sections);
      onChanged?.();
    });

  const onRebuild = () =>
    run("rebuild", "General Conditions clause records rebuilt", async () => {
      setRebuilt(await rebuildGeneralConditions(documentId, reason.trim()));
      onChanged?.();
    });

  const onAddItem = () =>
    run("add-item", `Item ${missing.item_no.trim()} added; classify and verify it next`, async () => {
      await addSpecialConditionItem(documentId, {
        special_conditions_part: missing.part.trim() || undefined,
        item_no: missing.item_no.trim(),
        title: missing.title.trim(),
        text: missing.text,
        page_start: Number(missing.page),
        reason: reason.trim(),
      });
      setMissing({ part: "", item_no: "", title: "", text: "", page: "" });
      onChanged?.();
    });

  const onVerify = (item: SpecialConditionItem) =>
    run(item.modification_id, `Item ${item.item_no} verified`, () =>
      verifySpecialConditionItem({
        modification_id: item.modification_id,
        reason: reason.trim(),
        effect: effects[item.modification_id] ?? item.effect,
      }),
    );

  const onSaveProfile = () =>
    run("profile", "Order of priority saved", () =>
      savePrecedenceProfile({
        contract_id: profile?.contract_id ?? "primary",
        source_reference: sourceReference.trim(),
        entries: textToEntries(entriesText),
        discrepancy_rule: discrepancyRule.trim(),
        discipline_rules: textToRules(rulesText),
        confirmed: profileConfirmed,
        reason: reason.trim(),
      }),
    );

  if (loading) {
    return (
      <div className="flex items-center gap-2 rounded-md border p-3 text-sm text-muted-foreground">
        <Loader2 className="h-4 w-4 animate-spin" /> Loading the document's structure…
      </div>
    );
  }

  const structure = view?.structure ?? null;
  const items = view?.special_condition_items ?? [];
  const gaps = Object.entries(structure?.item_numbers_not_found ?? {}).filter(([, missing]) => missing.length);
  const unverified = items.filter((item) => !item.verified).length;

  return (
    <div className="space-y-4 rounded-md border p-3 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <p className="font-medium">Document structure</p>
          <p className="text-muted-foreground">
            {structure === null
              ? "Not read yet. Use this for a file that binds General and Special Conditions together."
              : structure.status === "confirmed"
                ? `Confirmed. ${items.length} Special Conditions items, ${unverified} not yet verified.`
                : "Proposed from the page headings. Nothing changes until a Super Admin confirms it."}
          </p>
        </div>
        {structure?.status !== "confirmed" && (
          <Button
            size="sm"
            variant="outline"
            disabled={busy !== null}
            onClick={() => run("propose", "Structure read", () => proposeContractStructure(documentId))}
          >
            {busy === "propose" ? <Loader2 className="h-4 w-4 animate-spin" /> : null}
            Read the document's structure
          </Button>
        )}
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <input
          aria-label="Reason for this decision"
          className="h-9 min-w-[18rem] flex-1 rounded-md border px-3"
          placeholder="Reason, recorded with each decision below (at least 10 characters)"
          maxLength={500}
          value={reason}
          onChange={(event) => setReason(event.target.value)}
        />
      </div>

      {structure !== null && (
        <div className="space-y-2">
          <p className="font-medium">Parts of the file</p>
          <p className="text-muted-foreground">
            Check each page range against the document, correct it if needed, then confirm. Cover and contents
            lines will be kept out of AI use.
          </p>
          <div className="overflow-auto">
            <table className="w-full text-left">
              <thead>
                <tr className="text-xs text-muted-foreground">
                  <th className="p-1">Part of the file</th>
                  <th className="p-1">SCC part</th>
                  <th className="p-1">First page</th>
                  <th className="p-1">Last page</th>
                  <th className="p-1">Heading read</th>
                  <th className="p-1" />
                </tr>
              </thead>
              <tbody>
                {sections.map((section, index) => (
                  <tr key={`${index}-${section.page_start}`} className="border-t">
                    <td className="p-1">
                      <select
                        aria-label={`Kind of section ${index + 1}`}
                        className="h-8 rounded-md border px-2"
                        value={section.kind}
                        onChange={(event) => editSection(index, { kind: event.target.value as ContractSectionKind })}
                      >
                        {KINDS.map((kind) => (
                          <option key={kind.value} value={kind.value}>
                            {kind.label}
                          </option>
                        ))}
                      </select>
                    </td>
                    <td className="p-1">
                      <input
                        aria-label={`SCC part of section ${index + 1}`}
                        className="h-8 w-16 rounded-md border px-2"
                        value={section.part ?? section.parent_part ?? ""}
                        onChange={(event) =>
                          editSection(
                            index,
                            section.kind === "special_conditions"
                              ? { part: event.target.value || null }
                              : { parent_part: event.target.value || null, parent_kind: "special_conditions" },
                          )
                        }
                      />
                    </td>
                    {(["page_start", "page_end"] as const).map((field) => (
                      <td className="p-1" key={field}>
                        <input
                          aria-label={`${field === "page_start" ? "First" : "Last"} page of section ${index + 1}`}
                          type="number"
                          min={1}
                          max={structure.page_count}
                          className="h-8 w-20 rounded-md border px-2"
                          value={section[field]}
                          onChange={(event) => editSection(index, { [field]: Number(event.target.value) })}
                        />
                      </td>
                    ))}
                    <td className="max-w-[18rem] truncate p-1" title={section.heading ?? ""}>
                      <button
                        type="button"
                        className="text-blue-600 hover:underline"
                        onClick={() => onOpenPage?.(section.page_start)}
                      >
                        {section.label || section.heading || `Page ${section.page_start}`}
                      </button>
                      {section.part_scope ? <span className="text-muted-foreground"> {section.part_scope}</span> : null}
                    </td>
                    <td className="p-1">
                      <button
                        type="button"
                        title="Remove this row"
                        className="rounded p-1 text-gray-500 hover:bg-gray-100"
                        onClick={() => setSections((current) => current.filter((_, i) => i !== index))}
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Button
              size="sm"
              variant="outline"
              className="gap-1"
              onClick={() =>
                setSections((current) => [
                  ...current,
                  { kind: "unclassified", page_start: structure.page_count, page_end: structure.page_count },
                ])
              }
            >
              <Plus className="h-3.5 w-3.5" /> Add a row
            </Button>
            <Button size="sm" disabled={!reasonOk || busy !== null || !sections.length} onClick={onConfirm}>
              {busy === "confirm" ? <Loader2 className="h-4 w-4 animate-spin" /> : null}
              {structure.status === "confirmed" ? "Confirm the corrected structure" : "Confirm structure"}
            </Button>
          </div>
          {gaps.map(([part, missing]) => (
            <p key={part} className="text-amber-700">
              SCC Part {part}: no heading was found for item {missing.join(", ")}. Check the document; nothing has
              been filled in for {missing.length === 1 ? "it" : "them"}.
            </p>
          ))}
        </div>
      )}

      {structure?.status === "confirmed" && structure.sections.some((s) => s.kind === "general_conditions") && (
        <div className="space-y-2 rounded-md border p-3 text-sm" data-testid="gcc-rebuild">
          <p className="font-medium">General Conditions clause text</p>
          <p className="text-muted-foreground">
            Where the General Conditions are printed with titles in the margin, the clause records can be rebuilt
            from the page layout of the PDF, so that margin titles stay out of the wording. Earlier records of
            those pages are retired, not deleted. Nothing is authorised for AI by this step. The reason above is
            recorded.
          </p>
          {structure.general_conditions_rebuild && !rebuilt && (
            <p>
              Rebuilt earlier: {structure.general_conditions_rebuild.clauses_read} clauses,{" "}
              {structure.general_conditions_rebuild.clauses_needing_start_review} needing a check of where they
              start.
            </p>
          )}
          <Button size="sm" variant="outline" disabled={!reasonOk || busy !== null} onClick={onRebuild}>
            {busy === "rebuild" ? <Loader2 className="h-4 w-4 animate-spin" /> : null}
            Rebuild General Conditions from the PDF
          </Button>
          {rebuilt && (
            <div className="space-y-1" data-testid="gcc-rebuild-result">
              <p>
                {rebuilt.clauses_read} clauses read on pages{" "}
                {rebuilt.pages.map(([from, to]) => `${from} to ${to}`).join(", ")}.{" "}
                {rebuilt.earlier_records_retired} earlier records retired
                {rebuilt.earlier_records_kept_human_reviewed
                  ? `, ${rebuilt.earlier_records_kept_human_reviewed} kept because a person had reviewed them`
                  : ""}
                .
              </p>
              {rebuilt.clauses_starting_mid_paragraph.length > 0 && (
                <p className="text-amber-700">
                  The page does not settle where these clauses start; check them against the printed page:{" "}
                  {rebuilt.clauses_starting_mid_paragraph.join(", ")}.
                </p>
              )}
              {rebuilt.clauses_with_lines_taken_from_above.length > 0 && (
                <p className="text-amber-700">
                  The number is printed below the first line of these clauses; their start was taken from the
                  lines above and should be checked: {rebuilt.clauses_with_lines_taken_from_above.join(", ")}.
                </p>
              )}
              {Object.keys(rebuilt.unplaced_words_by_page).length > 0 && (
                <p className="text-amber-700">
                  Words that could not be placed on page {Object.keys(rebuilt.unplaced_words_by_page).join(", ")}.
                </p>
              )}
            </div>
          )}
        </div>
      )}

      {structure?.status === "confirmed" && items.length > 0 && (
        <div className="space-y-2">
          <p className="font-medium">Special Conditions items</p>
          <p className="text-muted-foreground">
            Each item is used by the drafting assistant only after you verify what it does to the General
            Conditions clause. Open the page, check the wording, correct the effect if needed.
          </p>
          <div className="max-h-96 overflow-auto">
            <table className="w-full text-left">
              <thead>
                <tr className="text-xs text-muted-foreground">
                  <th className="p-1">Part</th>
                  <th className="p-1">Item</th>
                  <th className="p-1">GCC clause</th>
                  <th className="p-1">Title</th>
                  <th className="p-1">What it does</th>
                  <th className="p-1">Page</th>
                  <th className="p-1" />
                </tr>
              </thead>
              <tbody>
                {items.map((item) => (
                  <tr key={item.modification_id} className="border-t">
                    <td className="p-1">{item.special_conditions_part ?? "—"}</td>
                    <td className="p-1">{item.item_no}</td>
                    <td className="p-1 font-mono text-xs">{item.base_clause_no ?? "—"}</td>
                    <td className="max-w-[14rem] truncate p-1" title={item.effect_phrase || item.title || ""}>
                      {item.title}
                    </td>
                    <td className="p-1">
                      <select
                        aria-label={`Effect of Part ${item.special_conditions_part ?? ""} item ${item.item_no}`}
                        className="h-8 rounded-md border px-2"
                        value={effects[item.modification_id] ?? item.effect}
                        onChange={(event) =>
                          setEffects((current) => ({ ...current, [item.modification_id]: event.target.value }))
                        }
                      >
                        {EFFECTS.map((effect) => (
                          <option key={effect.value} value={effect.value}>
                            {effect.label}
                          </option>
                        ))}
                      </select>
                    </td>
                    <td className="p-1">
                      {item.page_start ? (
                        <button
                          type="button"
                          className="text-blue-600 hover:underline"
                          onClick={() => onOpenPage?.(item.page_start as number)}
                        >
                          {item.page_start}
                        </button>
                      ) : (
                        "—"
                      )}
                    </td>
                    <td className="p-1 text-right">
                      <button
                        type="button"
                        className="mr-2 text-xs text-blue-600 hover:underline"
                        aria-label={`Classify or correct Part ${item.special_conditions_part ?? ""} item ${item.item_no}`}
                        onClick={() =>
                          setOpenItem((current) => (current === item.modification_id ? null : item.modification_id))
                        }
                      >
                        {openItem === item.modification_id ? "Close" : "Classify or correct"}
                      </button>
                      {item.verified ? (
                        <Badge variant="success">Verified</Badge>
                      ) : (
                        <Button
                          size="sm"
                          variant="outline"
                          disabled={!reasonOk || busy !== null}
                          onClick={() => onVerify(item)}
                        >
                          Verify
                        </Button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <details className="rounded-md border p-2">
            <summary className="cursor-pointer text-sm font-medium">Add an item the reader did not find</summary>
            <div className="mt-2 grid gap-2 md:grid-cols-4">
              <input aria-label="Part of the missing item" className="h-8 rounded-md border px-2" placeholder="Part (1, 2 or blank)" value={missing.part} onChange={(e) => setMissing({ ...missing, part: e.target.value })} />
              <input aria-label="Number of the missing item" className="h-8 rounded-md border px-2" placeholder="Item number" value={missing.item_no} onChange={(e) => setMissing({ ...missing, item_no: e.target.value })} />
              <input aria-label="Page of the missing item" className="h-8 rounded-md border px-2" placeholder="PDF page" inputMode="numeric" value={missing.page} onChange={(e) => setMissing({ ...missing, page: e.target.value })} />
              <input aria-label="Heading of the missing item" className="h-8 rounded-md border px-2" placeholder="Heading as printed" value={missing.title} onChange={(e) => setMissing({ ...missing, title: e.target.value })} />
            </div>
            <textarea aria-label="Wording of the missing item" className="mt-2 min-h-[6rem] w-full rounded-md border p-2" placeholder="Wording exactly as printed" value={missing.text} onChange={(e) => setMissing({ ...missing, text: e.target.value })} />
            <Button
              size="sm"
              variant="outline"
              className="mt-2"
              disabled={!reasonOk || busy !== null || !missing.item_no.trim() || !missing.text.trim() || !(Number(missing.page) >= 1)}
              onClick={onAddItem}
            >
              Add item
            </Button>
          </details>
          {items
            .filter((item) => item.modification_id === openItem)
            .map((item) => (
              <AmendmentClassificationEditor
                key={`${item.modification_id}:${item.record_revision ?? 0}`}
                item={item}
                canCorrect
                canReview
                onOpenPage={onOpenPage}
                onChanged={() => {
                  void load();
                  onChanged?.();
                }}
              />
            ))}
        </div>
      )}

      <div className="space-y-2">
        <p className="font-medium">
          Order of priority for this project{" "}
          {profile ? (
            <Badge variant={profile.confirmed ? "success" : "warning"}>
              {profile.confirmed ? "Confirmed" : "Not confirmed"}
            </Badge>
          ) : (
            <Badge variant="warning">Not recorded</Badge>
          )}
        </p>
        <p className="text-muted-foreground">
          Enter it exactly as this project's contract states it, highest first, with the contract's own letters.
          It applies to this project only.
        </p>
        <input
          aria-label="Where the contract states its order of priority"
          className="h-9 w-full rounded-md border px-3"
          placeholder="Where it is stated, for example: GCC Sub-Clause 1.5, Volume 2, page 13"
          value={sourceReference}
          onChange={(event) => setSourceReference(event.target.value)}
        />
        <textarea
          aria-label="Order of priority, one document per line"
          className="min-h-[8rem] w-full rounded-md border p-2 font-mono text-xs"
          placeholder={"(a) | Contract Agreement |\n(k) | Special Conditions of Contract | special_conditions\n(l) | General Conditions of Contract | general_conditions"}
          value={entriesText}
          onChange={(event) => setEntriesText(event.target.value)}
        />
        <textarea
          aria-label="Which part of the Special Conditions each kind of work reads, one per line"
          className="min-h-[4rem] w-full rounded-md border p-2 font-mono text-xs"
          placeholder={"civil | 1 | Civil works\ne&m | 2 | E&M, ECS and TVS works"}
          value={rulesText}
          onChange={(event) => setRulesText(event.target.value)}
        />
        <input
          aria-label="The contract's rule for a discrepancy"
          className="h-9 w-full rounded-md border px-3"
          placeholder="The contract's rule for a discrepancy between documents, in its own words"
          value={discrepancyRule}
          onChange={(event) => setDiscrepancyRule(event.target.value)}
        />
        <label className="flex items-center gap-2">
          <input
            type="checkbox"
            className="h-4 w-4"
            checked={profileConfirmed}
            onChange={(event) => setProfileConfirmed(event.target.checked)}
          />
          Confirm this order as the one in force for this project
        </label>
        <p className="text-muted-foreground">
          Verification of the executed Contract Agreement is recorded separately. Once the order is in force it is
          confirmed again or changed, with review, under Contract Master, Document precedence.
        </p>
        <Button
          size="sm"
          disabled={
            !reasonOk || busy !== null || !sourceReference.trim() || !textToEntries(entriesText).length ||
            Boolean(profile?.confirmed)
          }
          title={profile?.confirmed ? "In force: propose a change under Contract Master, Document precedence" : undefined}
          onClick={onSaveProfile}
        >
          {busy === "profile" ? <Loader2 className="h-4 w-4 animate-spin" /> : null}
          Save order of priority
        </Button>
      </div>
    </div>
  );
};

export default ContractStructurePanel;

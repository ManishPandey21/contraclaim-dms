import React, { useCallback, useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import Badge from "@/components/ui/badge";
import { toast } from "sonner";
import { Loader2, Plus, Trash2 } from "lucide-react";
import {
  confirmContractStructure,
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
  const [effects, setEffects] = useState<Record<string, string>>({});
  const [profile, setProfile] = useState<PrecedenceProfile | null>(null);
  const [sourceReference, setSourceReference] = useState("");
  const [entriesText, setEntriesText] = useState("");
  const [rulesText, setRulesText] = useState("");
  const [discrepancyRule, setDiscrepancyRule] = useState("");
  const [profileConfirmed, setProfileConfirmed] = useState(false);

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
          I have checked this order against the executed contract and its amendments
        </label>
        <Button
          size="sm"
          disabled={!reasonOk || busy !== null || !sourceReference.trim() || !textToEntries(entriesText).length}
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

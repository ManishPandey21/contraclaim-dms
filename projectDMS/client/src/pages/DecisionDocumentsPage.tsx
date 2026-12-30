import React, { useCallback, useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { Loader2, RefreshCw } from "lucide-react";
import { toast } from "sonner";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Textarea } from "@/components/ui/textarea";
import { requestErrorText } from "@/services/active-scope";
import { listDocuments, type DocumentItem } from "@/services/documents-api";
import {
  classifyDecisionDocument,
  confirmDecisionProposal,
  correctDecisionPassage,
  dismissDecisionProposal,
  linkDecisionPassage,
  listDecisionDocuments,
  listDecisionPassages,
  listDecisionProposals,
  listLinkTargets,
  listPassageCandidates,
  recordDecisionCharacter,
  recordDecisionPassage,
  recordSubsequentDecision,
  rejectDecisionPassage,
  unlinkDecisionPassage,
  verifyDecisionPassage,
  verifyDecisionSource,
  withdrawDecisionDocument,
  withdrawDecisionPassage,
  type DecisionDocument,
  type DecisionPassage,
  type DecisionProposal,
  type LinkTargetOption,
  type PassageCandidate,
} from "@/services/decision-documents-api";

/**
 * Administration and verification of decision documents and their passages.
 *
 * The screen offers every step and shows the server's answer; the server alone
 * decides who may take it. Nothing here sets a standing: "finding" and "may be
 * relied on" are read from the server, which computes them from the verified
 * source, the decision's legal status and the passage's own verification.
 */

type Option = { value: string; label: string };

const KINDS: Option[] = [
  { value: "arbitral_award", label: "Arbitral award" },
  { value: "court_judgment", label: "Court judgment" },
  { value: "court_order", label: "Court order" },
  { value: "binding_settlement", label: "Binding settlement" },
  { value: "engineers_determination", label: "Engineer's determination" },
];
const FINALITY: Option[] = [
  { value: "not_stated", label: "Not stated" },
  { value: "interim", label: "Interim" },
  { value: "final", label: "Final" },
];
const BINDING: Option[] = [
  { value: "not_stated", label: "Not stated" },
  { value: "binding", label: "Binding" },
  { value: "non_binding", label: "Not binding" },
];
const METHODS: Option[] = [
  { value: "certified_copy", label: "Compared with a certified copy" },
  { value: "signed_original", label: "Compared with the signed original" },
  { value: "court_or_tribunal_registry", label: "Checked with the court or tribunal registry" },
  { value: "counterparty_confirmation", label: "Confirmed by the other party" },
  { value: "other", label: "Other (describe in the note)" },
];
const EFFECTS: Option[] = [
  { value: "stayed", label: "Stayed" },
  { value: "stay_lifted", label: "Stay lifted" },
  { value: "challenged", label: "Challenged" },
  { value: "modified", label: "Modified" },
  { value: "superseded", label: "Superseded" },
  { value: "set_aside", label: "Set aside" },
  { value: "upheld", label: "Upheld" },
];
const PASSAGE_KINDS: Option[] = [
  { value: "party_submission", label: "Party's submission (recited)" },
  { value: "observation", label: "Observation" },
  { value: "reasoning", label: "Reasoning" },
  { value: "finding", label: "Finding" },
  { value: "operative_decision", label: "Operative decision" },
];
const OUTCOMES: Option[] = [
  { value: "not_stated", label: "Not stated" },
  { value: "allowed", label: "Allowed" },
  { value: "partly_allowed", label: "Partly allowed" },
  { value: "rejected", label: "Rejected" },
  { value: "declared", label: "Declared" },
  { value: "directed", label: "Directed" },
  { value: "recorded_as_agreed", label: "Recorded as agreed" },
  { value: "left_undecided", label: "Left undecided" },
];
const LINK_TARGETS: Option[] = [
  { value: "contract_clause", label: "Contract clause (authorised)" },
  { value: "document", label: "Letter or document" },
  { value: "claim", label: "Claim" },
  { value: "chronology_event", label: "Chronology event" },
  { value: "project_event", label: "Project event" },
  { value: "register_event", label: "Event of the register" },
  { value: "event_development", label: "Development of an event" },
  { value: "letter_statement", label: "Statement of a letter" },
  { value: "key_reply_point", label: "Key Reply Point" },
];
const STATUS_LABEL: Record<string, string> = {
  classified_unverified: "Source not yet verified",
  source_verified: "Source verified",
  withdrawn: "Withdrawn",
  recorded_unverified: "Awaiting verification",
  verified: "Verified",
  rejected: "Rejected",
};
const LEGAL_LABEL: Record<string, string> = {
  in_force: "In force",
  stayed: "Stayed",
  modified: "Modified",
  under_challenge: "Under challenge",
  set_aside: "Set aside",
  superseded: "Superseded",
};

const CAUTION_LABEL: Record<string, string> = {
  interim_decision: "The decision is interim, not final.",
  non_binding_decision: "The decision is recorded as not binding.",
  stayed: "The decision is stayed, so it is not relied on.",
  modified: "The decision was modified by a later decision.",
  under_challenge: "The decision is under challenge.",
  set_aside: "The decision was set aside, so it is not relied on.",
  superseded: "The decision was superseded, so it is not relied on.",
};

const label = (options: Option[], value?: string | null) =>
  options.find((option) => option.value === value)?.label ?? value ?? "-";

type Field = {
  name: string;
  label: string;
  kind?: "text" | "textarea" | "select" | "date" | "number" | "record";
  options?: Option[];
  /** For "record": the records to choose from, given the other values and the words typed. */
  search?: (values: Record<string, string>, words: string) => Promise<LinkTargetOption[]>;
  initial?: string;
  optional?: boolean;
  hint?: string;
};

type Step = {
  title: string;
  description: string;
  confirm: string;
  fields: Field[];
  run: (values: Record<string, string>) => Promise<unknown>;
  done: string;
};

const NOTE: Field = { name: "note", label: "Note (at least 10 characters)", kind: "textarea" };
const REASON: Field = { name: "reason", label: "Reason (at least 10 characters)", kind: "textarea" };
const DECISION_FIELDS: Field[] = [
  { name: "issuing_authority", label: "Issuing tribunal, court or authority" },
  { name: "case_reference", label: "Case or determination reference" },
  { name: "parties", label: "Parties (one per line, at least two)", kind: "textarea" },
  { name: "decision_date", label: "Date of the decision", kind: "date" },
  { name: "finality", label: "Interim or final", kind: "select", options: FINALITY, initial: "not_stated" },
  { name: "binding", label: "Binding", kind: "select", options: BINDING, initial: "not_stated" },
  REASON,
];

const lines = (value: string) => value.split("\n").map((item) => item.trim()).filter(Boolean);
const optional = (value: string) => (value.trim() ? value.trim() : null);

/** Choosing a record by searching for it. The server offers only records the person may link. */
const RecordPicker: React.FC<{
  id: string;
  field: Field;
  values: Record<string, string>;
  onChoose: (option: LinkTargetOption | null) => void;
}> = ({ id, field, values, onChoose }) => {
  const [words, setWords] = useState("");
  const [options, setOptions] = useState<LinkTargetOption[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const kind = values.target_type ?? "";

  useEffect(() => {
    setOptions(null);
    setProblem(null);
    setWords("");
  }, [kind]);

  if (!kind) return <p className="text-xs text-muted-foreground">Choose what it is linked to first.</p>;
  if (values[field.name]) {
    return (
      <div className="flex items-center justify-between gap-2 rounded border p-2 text-sm">
        <span>{values[`${field.name}_label`]}</span>
        <Button type="button" size="sm" variant="outline" onClick={() => onChoose(null)}>Change</Button>
      </div>
    );
  }
  const find = async () => {
    setBusy(true);
    setProblem(null);
    try {
      setOptions(await field.search!(values, words.trim()));
    } catch (err) {
      setOptions(null);
      setProblem(requestErrorText(err, "The records could not be listed.", "record"));
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="space-y-2">
      <div className="flex gap-2">
        <Input
          id={id}
          placeholder="Number, reference or words (leave empty for the latest)"
          value={words}
          onChange={(event) => setWords(event.target.value)}
          onKeyDown={(event) => event.key === "Enter" && void find()}
        />
        <Button type="button" variant="outline" onClick={() => void find()} disabled={busy}>
          {busy && <Loader2 className="mr-2 h-4 w-4 animate-spin" />} Find
        </Button>
      </div>
      {problem && <p role="alert" className="text-sm text-red-700">{problem}</p>}
      {options && options.length === 0 && <p className="text-sm text-muted-foreground">No record of this project matches.</p>}
      {options && options.length > 0 && (
        <ul className="max-h-48 divide-y overflow-y-auto rounded border text-sm">
          {options.map((option) => (
            <li key={`${option.target_id}-${option.index ?? ""}`}>
              <button type="button" className="w-full p-2 text-left hover:bg-muted" onClick={() => onChoose(option)}>
                <span className="font-medium">{option.label}</span>
                {option.detail && <span className="text-muted-foreground"> · {option.detail}</span>}
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
};

/** One dialog for every step: the fields a step needs, then the server's answer. */
const StepDialog: React.FC<{ step: Step | null; onClose: () => void; onDone: () => void }> = ({ step, onClose, onDone }) => {
  const [values, setValues] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setValues(Object.fromEntries((step?.fields ?? []).map((field) => [field.name, field.initial ?? ""])));
    setError(null);
  }, [step]);

  if (!step) return null;
  const missing = step.fields.some((field) => !field.optional && !(values[field.name] ?? "").trim());
  const set = (name: string, value: string) =>
    setValues((current) => ({
      ...current,
      [name]: value,
      // A record chosen for one kind of target is not a record of another kind.
      ...(name === "target_type" ? { target_id: "", target_id_label: "", index: "" } : {}),
    }));

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      await step.run(values);
      toast.success(step.done);
      onDone();
      onClose();
    } catch (err) {
      // Shown as the server gave it: a refusal says who may take the step.
      setError(requestErrorText(err, "The step could not be completed.", "decision document"));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open onOpenChange={(open) => !open && !busy && onClose()}>
      <DialogContent className="max-h-[90vh] max-w-xl overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{step.title}</DialogTitle>
          <DialogDescription>{step.description}</DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          {step.fields.map((field) => {
            const id = `step-${field.name}`;
            const value = values[field.name] ?? "";
            return (
              <div key={field.name} className="space-y-1">
                <Label htmlFor={id}>{field.label}</Label>
                {field.kind === "record" ? (
                  <RecordPicker
                    id={id}
                    field={field}
                    values={values}
                    onChoose={(option) => setValues((current) => ({
                      ...current,
                      [field.name]: option?.target_id ?? "",
                      [`${field.name}_label`]: option ? `${option.label}${option.detail ? ` · ${option.detail}` : ""}` : "",
                      index: option?.index != null ? String(option.index) : "",
                    }))}
                  />
                ) : field.kind === "textarea" ? (
                  <Textarea id={id} rows={3} value={value} onChange={(event) => set(field.name, event.target.value)} />
                ) : field.kind === "select" ? (
                  <select
                    id={id}
                    className="h-9 w-full rounded-md border border-input bg-background px-2 text-sm"
                    value={value}
                    onChange={(event) => set(field.name, event.target.value)}
                  >
                    {!field.initial && <option value="">Choose...</option>}
                    {(field.options ?? []).map((option) => (
                      <option key={option.value} value={option.value}>{option.label}</option>
                    ))}
                  </select>
                ) : (
                  <Input
                    id={id}
                    type={field.kind === "date" ? "date" : field.kind === "number" ? "number" : "text"}
                    min={field.kind === "number" ? 0 : undefined}
                    value={value}
                    onChange={(event) => set(field.name, event.target.value)}
                  />
                )}
                {field.hint && <p className="text-xs text-muted-foreground">{field.hint}</p>}
              </div>
            );
          })}
          {error && <p role="alert" className="text-sm text-red-700">{error}</p>}
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={onClose} disabled={busy}>Cancel</Button>
          <Button onClick={() => void submit()} disabled={busy || missing}>
            {busy && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
            {step.confirm}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
};

const decisionInput = (values: Record<string, string>) => ({
  issuing_authority: values.issuing_authority.trim(),
  case_reference: values.case_reference.trim(),
  parties: lines(values.parties),
  decision_date: values.decision_date,
  finality: values.finality as "interim" | "final" | "not_stated",
  binding: values.binding as "binding" | "non_binding" | "not_stated",
  reason: values.reason.trim(),
});

const passageInput = (values: Record<string, string>) => ({
  passage_kind: values.passage_kind as DecisionPassage["passage_kind"],
  text: values.text.trim(),
  page_start: Number(values.page_start),
  page_end: values.page_end?.trim() ? Number(values.page_end) : null,
  paragraph: optional(values.paragraph ?? ""),
  summary: optional(values.summary ?? ""),
  outcome: values.outcome || "not_stated",
  attributed_to: optional(values.attributed_to ?? ""),
});

type PassageDraft = Pick<DecisionPassage, "passage_kind" | "text" | "page_start"> &
  Partial<Pick<DecisionPassage, "page_end" | "paragraph" | "attributed_to" | "outcome" | "summary">>;

const passageFields = (passage?: PassageDraft): Field[] => [
  { name: "passage_kind", label: "Kind of passage", kind: "select", options: PASSAGE_KINDS, initial: passage?.passage_kind ?? "finding",
    hint: "A recited submission stays the party's position. Only a finding or an operative decision is the authority's own." },
  { name: "text", label: "The passage, in the decision's own words", kind: "textarea", initial: passage?.text },
  { name: "page_start", label: "Page", kind: "number", initial: passage ? String(passage.page_start) : "" },
  { name: "page_end", label: "Last page (if it runs on)", kind: "number", optional: true,
    initial: passage?.page_end ? String(passage.page_end) : "" },
  { name: "paragraph", label: "Paragraph", optional: true, initial: passage?.paragraph ?? "" },
  { name: "attributed_to", label: "Party whose submission it is (for a recited submission)", optional: true,
    initial: passage?.attributed_to ?? "" },
  { name: "outcome", label: "Outcome stated", kind: "select", options: OUTCOMES, initial: passage?.outcome ?? "not_stated" },
  { name: "summary", label: "Short summary", kind: "textarea", optional: true, initial: passage?.summary ?? "" },
];

const DecisionDocumentsPage: React.FC = () => {
  const [decisions, setDecisions] = useState<DecisionDocument[]>([]);
  const [proposals, setProposals] = useState<DecisionProposal[]>([]);
  const [passages, setPassages] = useState<DecisionPassage[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [showClosed, setShowClosed] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [step, setStep] = useState<Step | null>(null);
  const [search, setSearch] = useState("");
  const [found, setFound] = useState<DocumentItem[] | null>(null);
  const [searching, setSearching] = useState(false);
  const [candidates, setCandidates] = useState<PassageCandidate[] | null>(null);
  const [candidateNote, setCandidateNote] = useState<string | null>(null);
  const [reading, setReading] = useState(false);

  const selected = useMemo(
    () => decisions.find((decision) => decision.decision_id === selectedId) ?? null,
    [decisions, selectedId],
  );

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [rows, proposed] = await Promise.all([listDecisionDocuments(showClosed), listDecisionProposals()]);
      setDecisions(rows);
      setProposals(proposed);
    } catch (err) {
      setError(requestErrorText(err, "Decision documents could not be loaded.", "list of decision documents"));
    } finally {
      setLoading(false);
    }
  }, [showClosed]);

  const loadPassages = useCallback(async () => {
    if (!selectedId) {
      setPassages([]);
      return;
    }
    try {
      setPassages(await listDecisionPassages(selectedId, showClosed));
    } catch (err) {
      setPassages([]);
      toast.error(requestErrorText(err, "The passages could not be loaded.", "decision document"));
    }
  }, [selectedId, showClosed]);

  useEffect(() => {
    void load();
  }, [load]);
  useEffect(() => {
    void loadPassages();
  }, [loadPassages]);
  useEffect(() => {
    setCandidates(null);
    setCandidateNote(null);
  }, [selectedId]);

  const readCandidates = async (decisionId: string) => {
    setReading(true);
    try {
      const answer = await listPassageCandidates(decisionId);
      setCandidates(answer.candidates);
      setCandidateNote(answer.unavailable ?? null);
    } catch (err) {
      toast.error(requestErrorText(err, "The document could not be read for proposals.", "decision document"));
    } finally {
      setReading(false);
    }
  };

  const refresh = useCallback(() => {
    void load();
    void loadPassages();
  }, [load, loadPassages]);

  const findDocuments = async () => {
    setSearching(true);
    try {
      const result = await listDocuments({ q: search.trim(), limit: 10 });
      setFound(result.documents ?? []);
    } catch (err) {
      setFound([]);
      toast.error(requestErrorText(err, "The search failed.", "document"));
    } finally {
      setSearching(false);
    }
  };

  const classify = (document: DocumentItem) => {
    const documentId = String(document._id || document.id || "");
    setStep({
      title: "Classify as a decision document",
      description:
        `${document.letterNo || document.filename || documentId}. Classifying says what the document is; it does not say it is ` +
        "authentic. A second authorised person must verify the source before anything in it can be relied on.",
      confirm: "Classify",
      done: "Classified. Its source now needs verifying by another authorised person.",
      fields: [{ name: "kind", label: "Kind of decision", kind: "select", options: KINDS }, ...DECISION_FIELDS],
      run: (values) =>
        classifyDecisionDocument({ document_id: documentId, kind: values.kind as DecisionDocument["kind"], ...decisionInput(values) }),
    });
  };

  const decisionSteps = (decision: DecisionDocument): { label: string; step: Step }[] => {
    const others = decisions
      .filter((other) => other.decision_id !== decision.decision_id && other.status === "source_verified")
      .map((other) => ({ value: other.decision_id, label: `${other.kind_label}, ${other.case_reference} (${other.decision_date})` }));
    const steps: { label: string; step: Step }[] = [];
    if (decision.status === "classified_unverified") {
      steps.push({ label: "Verify the source", step: {
        title: "Verify the source",
        description: "Confirm that the file held is the decision it is said to be. The person who classified it cannot verify it.",
        confirm: "Verify source", done: "Source verified.",
        fields: [{ name: "method", label: "How it was checked", kind: "select", options: METHODS }, NOTE],
        run: (values) => verifyDecisionSource(decision.decision_id, values.method, values.note.trim()),
      } });
    }
    if (decision.status !== "withdrawn") {
      steps.push({ label: "Record interim or final, binding", step: {
        title: "Interim or final, binding or not",
        description: "Record only what the decision itself, or the Contract, states. The earlier entry stays in the history.",
        confirm: "Record", done: "Recorded.",
        fields: [
          { name: "finality", label: "Interim or final", kind: "select", options: FINALITY, initial: decision.finality },
          { name: "binding", label: "Binding", kind: "select", options: BINDING, initial: decision.binding },
          REASON,
        ],
        run: (values) => recordDecisionCharacter(
          decision.decision_id, values.finality as DecisionDocument["finality"], values.binding as DecisionDocument["binding"],
          values.reason.trim()),
      } });
      steps.push({ label: "Record a later decision's effect", step: {
        title: "A later decision affects this one",
        description: "Choose the later decision, itself classified and source-verified, and what it did. A stayed, set aside or " +
          "superseded decision is kept and shown, but is no longer relied on.",
        confirm: "Record effect", done: "Effect recorded.",
        fields: [
          { name: "by", label: "The later decision", kind: "select", options: others },
          { name: "effect", label: "What it did", kind: "select", options: EFFECTS },
          NOTE,
        ],
        run: (values) => recordSubsequentDecision(decision.decision_id, values.by, values.effect, values.note.trim()),
      } });
      steps.push({ label: "Withdraw classification", step: {
        title: "Withdraw the classification",
        description: "For a document classified by mistake. The document, its versions and the full history are kept.",
        confirm: "Withdraw", done: "Classification withdrawn.",
        fields: [REASON],
        run: (values) => withdrawDecisionDocument(decision.decision_id, values.reason.trim()),
      } });
    }
    return steps;
  };

  const passageSteps = (passage: DecisionPassage): { label: string; step: Step }[] => {
    const steps: { label: string; step: Step }[] = [];
    const open = passage.status === "recorded_unverified" || passage.status === "verified";
    if (passage.status === "recorded_unverified") {
      steps.push({ label: "Verify", step: {
        title: "Verify this passage",
        description: "Confirm that the wording, the page and the kind of passage match the decision. The person who recorded or " +
          "last corrected it cannot verify it.",
        confirm: "Verify passage", done: "Passage verified.", fields: [NOTE],
        run: (values) => verifyDecisionPassage(passage.finding_id, values.note.trim()),
      } });
      steps.push({ label: "Reject", step: {
        title: "Reject this passage", description: "For a reading that does not match the decision. It is kept with its history.",
        confirm: "Reject", done: "Passage rejected.", fields: [REASON],
        run: (values) => rejectDecisionPassage(passage.finding_id, values.reason.trim()),
      } });
    }
    if (open) {
      steps.push({ label: "Correct", step: {
        title: "Correct this passage",
        description: "A correction makes a new revision that must be verified again. The earlier wording is kept.",
        confirm: "Save correction", done: "Corrected. It now needs verifying again.",
        fields: [...passageFields(passage), REASON],
        run: (values) => correctDecisionPassage(passage.finding_id, values.reason.trim(), passageInput(values)),
      } });
      steps.push({ label: "Link", step: {
        title: "Link this passage",
        description: "A reference from the passage to a record of this project. It changes nothing in that record and gives it " +
          "no standing.",
        confirm: "Add link", done: "Link added.",
        fields: [
          { name: "target_type", label: "Linked to", kind: "select", options: LINK_TARGETS },
          { name: "target_id", label: "The record", kind: "record",
            search: (values, words) =>
              listLinkTargets(passage.finding_id, values.target_type as DecisionPassage["links"][number]["target_type"], words) },
          { name: "note", label: "Where the decision refers to it (at least 10 characters)", kind: "textarea" },
        ],
        run: (values) => linkDecisionPassage(passage.finding_id, {
          target_type: values.target_type as DecisionPassage["links"][number]["target_type"],
          target_id: values.target_id.trim(),
          index: values.index?.trim() ? Number(values.index) : null,
          note: values.note.trim(),
        }),
      } });
      steps.push({ label: "Withdraw", step: {
        title: "Withdraw this passage", description: "It is kept with its history and no longer shown as part of the decision.",
        confirm: "Withdraw", done: "Passage withdrawn.", fields: [REASON],
        run: (values) => withdrawDecisionPassage(passage.finding_id, values.reason.trim()),
      } });
    }
    return steps;
  };

  return (
    <div className="space-y-6 p-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="max-w-3xl">
          <h1 className="text-2xl font-semibold">Decision documents</h1>
          <p className="text-sm text-muted-foreground">
            Awards, judgments, orders, binding settlements and Engineer&apos;s determinations. A finding exists only as a
            verified passage of a source-verified decision, attributed to the authority that made it. Nobody can mark a
            party&apos;s assertion as established.
          </p>
        </div>
        <div className="flex items-center gap-3">
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" checked={showClosed} onChange={(event) => setShowClosed(event.target.checked)} />
            Show withdrawn and rejected
          </label>
          <Button variant="outline" size="sm" onClick={refresh} disabled={loading}>
            <RefreshCw className="mr-2 h-4 w-4" /> Refresh
          </Button>
        </div>
      </div>

      {error && <p role="alert" className="text-sm text-red-700">{error}</p>}

      {proposals.length > 0 && (
        <section aria-label="Proposed by the system" className="rounded-md border border-amber-200 bg-amber-50 p-4">
          <h2 className="font-semibold">Proposed by the system</h2>
          <p className="mb-3 text-sm text-muted-foreground">
            These letters read like an Engineer&apos;s determination. A proposal has no standing until an authorised
            administrator confirms it, and the source is then verified by another person.
          </p>
          <ul className="space-y-3">
            {proposals.map((proposal) => (
              <li key={proposal.proposal_id} className="rounded border bg-white p-3 text-sm">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <Link className="font-medium underline" to={`/documentviewer/${proposal.document_id}`}>Open the letter</Link>
                  <div className="flex gap-2">
                    <Button size="sm" onClick={() => setStep({
                      title: "Confirm as an Engineer's determination",
                      description: "Read the letter first. Confirming classifies it; its source still needs verifying by another person.",
                      confirm: "Confirm", done: "Confirmed as an Engineer's determination.", fields: DECISION_FIELDS,
                      run: (values) => confirmDecisionProposal(proposal.proposal_id, decisionInput(values)),
                    })}>Confirm</Button>
                    <Button size="sm" variant="outline" onClick={() => setStep({
                      title: "Dismiss this proposal", description: "The letter stays an ordinary letter: the Engineer's position.",
                      confirm: "Dismiss", done: "Proposal dismissed.", fields: [REASON],
                      run: (values) => dismissDecisionProposal(proposal.proposal_id, values.reason.trim()),
                    })}>Dismiss</Button>
                  </div>
                </div>
                {(proposal.signals ?? []).map((signal, index) => (
                  <p key={index} className="mt-1 text-xs text-muted-foreground">&ldquo;{signal.excerpt}&rdquo;</p>
                ))}
              </li>
            ))}
          </ul>
        </section>
      )}

      <section aria-label="Classify a document" className="rounded-md border p-4">
        <h2 className="font-semibold">Classify a document already uploaded</h2>
        <div className="mt-2 flex flex-wrap gap-2">
          <Input
            aria-label="Search documents"
            className="max-w-md"
            placeholder="Letter number, subject or file name"
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            onKeyDown={(event) => event.key === "Enter" && search.trim() && void findDocuments()}
          />
          <Button variant="outline" onClick={() => void findDocuments()} disabled={searching || !search.trim()}>
            {searching && <Loader2 className="mr-2 h-4 w-4 animate-spin" />} Search
          </Button>
        </div>
        {found && found.length === 0 && <p className="mt-2 text-sm text-muted-foreground">No document matches.</p>}
        {found && found.length > 0 && (
          <ul className="mt-2 divide-y text-sm">
            {found.map((document) => (
              <li key={String(document._id || document.id)} className="flex items-center justify-between gap-3 py-2">
                <span>
                  <span className="font-medium">{document.letterNo || document.filename || document.name}</span>
                  {document.subject && <span className="text-muted-foreground"> · {document.subject}</span>}
                </span>
                <Button size="sm" variant="outline" onClick={() => classify(document)}>Classify</Button>
              </li>
            ))}
          </ul>
        )}
      </section>

      <section aria-label="Decision documents">
        {loading ? (
          <div className="flex items-center gap-2 text-sm text-muted-foreground">
            <Loader2 className="h-4 w-4 animate-spin" /> Loading...
          </div>
        ) : decisions.length === 0 ? (
          !error && <p className="text-sm text-muted-foreground">No decision document has been classified for this project.</p>
        ) : (
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Decision</TableHead>
                <TableHead>Issued by</TableHead>
                <TableHead>Date</TableHead>
                <TableHead>Source</TableHead>
                <TableHead>Legal status</TableHead>
                <TableHead>Character</TableHead>
                <TableHead>Reliance</TableHead>
                <TableHead />
              </TableRow>
            </TableHeader>
            <TableBody>
              {decisions.map((decision) => (
                <TableRow key={decision.decision_id} data-state={decision.decision_id === selectedId ? "selected" : undefined}>
                  <TableCell>
                    <div className="font-medium">{decision.kind_label}</div>
                    <div className="text-xs text-muted-foreground">{decision.case_reference}</div>
                  </TableCell>
                  <TableCell className="text-sm">{decision.issuing_authority}</TableCell>
                  <TableCell className="text-sm">{decision.decision_date}</TableCell>
                  <TableCell>
                    <Badge variant={decision.status === "source_verified" ? "success" : decision.status === "withdrawn" ? "neutral" : "warning"}>
                      {STATUS_LABEL[decision.status] ?? decision.status}
                    </Badge>
                  </TableCell>
                  <TableCell>
                    <Badge variant={decision.legal_status === "in_force" ? "neutral" : "warning"}>
                      {LEGAL_LABEL[decision.legal_status] ?? decision.legal_status}
                    </Badge>
                  </TableCell>
                  <TableCell className="text-xs">
                    {label(FINALITY, decision.finality)} · {label(BINDING, decision.binding)}
                  </TableCell>
                  <TableCell className="text-xs">{decision.reliance_eligible ? "May be relied on" : "Not relied on"}</TableCell>
                  <TableCell>
                    <Button size="sm" variant="outline" onClick={() => setSelectedId(decision.decision_id)}>Open</Button>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </section>

      {selected && (
        <section aria-label="Selected decision" className="space-y-4 rounded-md border p-4">
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div>
              <h2 className="text-lg font-semibold">{selected.kind_label}, {selected.case_reference}</h2>
              <p className="text-sm text-muted-foreground">
                {selected.issuing_authority} · {selected.decision_date} · {selected.parties.join(" v ")}
              </p>
              <Link className="text-sm underline" to={`/documentviewer/${selected.document_id}`}>Open the document</Link>
            </div>
            <div className="flex flex-wrap gap-2">
              {decisionSteps(selected).map((item) => (
                <Button key={item.label} size="sm" variant="outline" onClick={() => setStep(item.step)}>{item.label}</Button>
              ))}
            </div>
          </div>

          {(selected.subsequent ?? []).length > 0 && (
            <div>
              <h3 className="text-sm font-semibold">Later decisions</h3>
              <ul className="text-sm">
                {(selected.subsequent ?? []).map((entry, index) => {
                  const later = decisions.find((decision) => decision.decision_id === entry.by_decision_id);
                  return (
                    <li key={index}>
                      {label(EFFECTS, entry.effect)} by {later ? `${later.kind_label}, ${later.case_reference}` : "a later decision"}
                      {entry.note ? `: ${entry.note}` : ""}
                    </li>
                  );
                })}
              </ul>
            </div>
          )}

          <div className="flex flex-wrap items-center justify-between gap-2">
            <h3 className="font-semibold">Passages</h3>
            {selected.status === "source_verified" ? (
              <div className="flex flex-wrap gap-2">
                <Button size="sm" variant="outline" disabled={reading} onClick={() => void readCandidates(selected.decision_id)}>
                  {reading && <Loader2 className="mr-2 h-4 w-4 animate-spin" />} Propose passages from the document
                </Button>
                <Button size="sm" onClick={() => setStep({
                  title: "Record a passage",
                  description: "Copy the passage in the decision's own words and give its page. Another authorised person must " +
                    "verify it before it can be relied on.",
                  confirm: "Record passage", done: "Recorded. It now needs verifying by another person.",
                  fields: passageFields(),
                  run: (values) => recordDecisionPassage(selected.decision_id, passageInput(values)),
                })}>Record a passage</Button>
              </div>
            ) : (
              <p className="text-sm text-muted-foreground">
                Passages can be recorded once the source is verified and the classification stands.
              </p>
            )}
          </div>

          {candidates && (
            <div aria-label="Proposed passages" role="group" className="rounded-md border border-amber-200 bg-amber-50 p-3">
              <h4 className="text-sm font-semibold">Proposed by the system ({candidates.length})</h4>
              <p className="text-xs text-muted-foreground">
                Picked out by written rules, not checked by anyone. A proposal is not a record and has no standing. Read
                each one against the page, correct its kind or wording, then record it. Another person must still verify it.
              </p>
              {candidateNote && <p className="mt-2 text-sm">{candidateNote}</p>}
              {!candidateNote && candidates.length === 0 && (
                <p className="mt-2 text-sm">Nothing further was picked out. Record passages from the document itself.</p>
              )}
              <ul className="mt-2 space-y-2">
                {candidates.map((candidate, index) => (
                  <li key={index} className="rounded border bg-white p-2 text-sm">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="text-xs text-muted-foreground">
                        Suggested kind: {label(PASSAGE_KINDS, candidate.passage_kind)} · page {candidate.page_start}
                        {candidate.paragraph ? `, paragraph ${candidate.paragraph}` : ""}
                      </span>
                      <Button size="sm" variant="outline" onClick={() => setStep({
                        title: "Review and record this passage",
                        description: "The system suggested this passage and its kind. Check both against the page before recording. " +
                          "Another authorised person must verify it before it can be relied on.",
                        confirm: "Record passage", done: "Recorded. It now needs verifying by another person.",
                        fields: passageFields(candidate),
                        run: async (values) => {
                          await recordDecisionPassage(selected.decision_id, { ...passageInput(values), proposal: candidate.proposal });
                          setCandidates((current) => (current ?? []).filter((item) => item !== candidate));
                        },
                      })}>Review and record</Button>
                    </div>
                    <p className="mt-1">{candidate.text}</p>
                  </li>
                ))}
              </ul>
            </div>
          )}

          {passages.length === 0 ? (
            <p className="text-sm text-muted-foreground">No passage has been recorded from this decision.</p>
          ) : (
            <ul className="space-y-3">
              {passages.map((passage) => (
                <li key={passage.finding_id} className="rounded border p-3" data-testid={`passage-${passage.finding_id}`}>
                  <div className="flex flex-wrap items-center gap-2">
                    <Badge variant="outline">{passage.passage_kind_label}</Badge>
                    <Badge variant={passage.standing.is_finding ? "primary" : "neutral"}>{passage.standing.label}</Badge>
                    <Badge variant={passage.status === "verified" ? "success" : passage.status === "recorded_unverified" ? "warning" : "neutral"}>
                      {STATUS_LABEL[passage.status] ?? passage.status}
                    </Badge>
                    <span className="text-xs text-muted-foreground">
                      Page {passage.page_start}{passage.page_end && passage.page_end !== passage.page_start ? `-${passage.page_end}` : ""}
                      {passage.paragraph ? `, paragraph ${passage.paragraph}` : ""} · revision {passage.revision}
                    </span>
                  </div>
                  <blockquote className="mt-2 border-l-2 pl-3 text-sm">{passage.text}</blockquote>
                  <p className="mt-2 text-xs">
                    Attributed to {passage.standing.attributed_to || "the issuing authority"}.{" "}
                    {passage.standing.ai_reliance ? "May be relied on by the AI." : "Not relied on by the AI."}
                  </p>
                  {passage.standing.cautions.map((caution) => (
                    <p key={caution} className="text-xs text-amber-800">{CAUTION_LABEL[caution] ?? caution}</p>
                  ))}
                  {passage.links.length > 0 && (
                    <ul className="mt-2 space-y-1 text-xs">
                      {passage.links.map((link) => (
                        <li key={link.link_id} className="flex flex-wrap items-center gap-2">
                          <span>
                            {label(LINK_TARGETS, link.target_type)}: {link.label || link.target_id}
                            {link.note ? ` (${link.note})` : ""}
                          </span>
                          <button
                            type="button"
                            className="underline"
                            onClick={() => setStep({
                              title: "Remove this link", description: "The history keeps that the link existed.",
                              confirm: "Remove link", done: "Link removed.", fields: [REASON],
                              run: (values) => unlinkDecisionPassage(passage.finding_id, link.link_id, values.reason.trim()),
                            })}
                          >
                            Remove
                          </button>
                        </li>
                      ))}
                    </ul>
                  )}
                  <div className="mt-2 flex flex-wrap gap-2">
                    {passageSteps(passage).map((item) => (
                      <Button key={item.label} size="sm" variant="outline" onClick={() => setStep(item.step)}>{item.label}</Button>
                    ))}
                  </div>
                </li>
              ))}
            </ul>
          )}
        </section>
      )}

      <StepDialog step={step} onClose={() => setStep(null)} onDone={refresh} />
    </div>
  );
};

export default DecisionDocumentsPage;

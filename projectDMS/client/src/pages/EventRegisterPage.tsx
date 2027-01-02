import React, { useCallback, useEffect, useState } from "react";
import { ChevronDown, ChevronRight, Download, Info, ListTree, Loader2, RefreshCw } from "lucide-react";
import { Link } from "react-router-dom";
import { toast } from "sonner";
import { StepDialog } from "@/components/event-register/StepDialog";
import { NOTE, REASON, SELECT, type Option, type Step } from "@/components/event-register/steps";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { requestErrorText } from "@/services/active-scope";
import {
  correctEvent,
  exportRegister,
  linkEventToRecord,
  listRegisterViews,
  mergeEvent,
  moveDevelopments,
  readRegisterView,
  rejectDevelopment,
  reviewDevelopment,
  reviewEvent,
  reviewRecordLink,
  splitEvent,
  verifyDevelopment,
  verifyEvent,
  verifyRecordLink,
  withdrawRecordLink,
  type Development,
  type PendingItem,
  type Reading,
  type RecordLink,
  type RegisterEvent,
  type ViewEntry,
  type ViewResult,
  type EventClassification,
} from "@/services/event-register-api";
import type { PartyRef, ReviewState } from "@/services/letter-statements-api";

/**
 * The Master Contractual Event Register: one register, read through one of
 * three readings and arranged by one of thirteen views.
 *
 * Every entry is shown as the statement of the party that made it, with the
 * standing the server computed for it. The screen offers each review step and
 * shows the server's answer; the server alone decides who may take it. There
 * is no control here, and no field on the server, that marks a statement as
 * true, admitted, established or decided.
 */

const READINGS: (Option<Reading> & { note: string })[] = [
  { value: "live_working", label: "Live working", note: "Everything read so far, including entries nobody has checked. Not for reliance." },
  { value: "reviewed", label: "Reviewed", note: "Entries one person has checked against the source. Not yet verified by a second person." },
  { value: "evidence_grade", label: "Evidence-grade", note: "Entries checked by one person and verified by a second, cited to a page of the current revision, with no open flag." },
];
const REVIEW: Record<ReviewState, string> = {
  unreviewed: "Not checked",
  reviewed: "Checked against the source",
  verified: "Checked by two people",
  rejected: "Rejected",
};
const RELATIONS: Option[] = [
  { value: "relates_to", label: "Relates to" },
  { value: "supports_claim", label: "Supports claim" },
  { value: "rebuts_claim", label: "Rebuts claim" },
  { value: "indicates_potential_cause_of_delay", label: "Indicates potential cause of delay" },
  { value: "indicates_potential_cause_of_variation", label: "Indicates potential cause of variation" },
  { value: "indicates_potential_breach", label: "Indicates potential breach" },
  { value: "indicates_potential_entitlement", label: "Indicates potential entitlement" },
];
const TARGETS: Option[] = [{ value: "claim", label: "Claim" }, { value: "variation", label: "Variation" }];
const FORMATS: Option<"xlsx" | "pdf" | "docx">[] = [
  { value: "xlsx", label: "Excel workbook" },
  { value: "pdf", label: "PDF" },
  { value: "docx", label: "Word" },
];
const PENDING: Record<PendingItem["kind"], string> = {
  open_request: "Request without a reply",
  open_instruction: "Instruction without a reply",
  deadline: "Deadline under the Contract",
};
const LINK_NOTE = "A link is a person's proposal that an event bears on a claim or a variation. It does not establish entitlement, causation or responsibility.";

const CLASSIFIED: [keyof EventClassification["fields"], string][] = [
  ["asset_type", "Asset type"], ["location", "Location"], ["work_type", "Work type"], ["issue_nature", "Issue nature"],
  ["claim_category", "Claim category"], ["reference_chain", "Place in the correspondence"],
];

const words = (value?: string | null) => (value ?? "").replace(/_/g, " ");
const party = (ref?: PartyRef | null) => {
  const role = words(ref?.party_role) || "not identified";
  return ref?.party_label ? `${ref.party_label} (${role})` : role.charAt(0).toUpperCase() + role.slice(1);
};
const relation = (value: string) => RELATIONS.find((item) => item.value === value)?.label ?? words(value);
const status = (error: unknown) => (error as { response?: { status?: number } })?.response?.status;
/** The register is behind a switch; while it is off the server answers 404 for every route. */
const switchedOff = (error: unknown) => status(error) === 404 && /not switched on/i.test(requestErrorText(error, ""));
const today = () => new Date().toISOString().slice(0, 10);

const EventRegisterPage: React.FC = () => {
  const [off, setOff] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [views, setViews] = useState<ViewEntry[]>([]);
  const [view, setView] = useState("master");
  const [reading, setReading] = useState<Reading>("live_working");
  const [asOf, setAsOf] = useState("");
  const [result, setResult] = useState<ViewResult | null>(null);
  const [open, setOpen] = useState<Record<string, boolean>>({});
  const [step, setStep] = useState<Step | null>(null);
  const [format, setFormat] = useState<"xlsx" | "pdf" | "docx">("xlsx");
  const [exporting, setExporting] = useState(false);

  const refresh = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [catalogue, read] = await Promise.all([
        listRegisterViews(),
        readRegisterView(view, { reading, as_of_date: asOf || undefined }),
      ]);
      setViews(catalogue.items);
      setResult(read);
      setOff(false);
    } catch (err) {
      if (switchedOff(err)) setOff(true);
      else setError(requestErrorText(err, "The register could not be loaded.", "event register"));
    } finally {
      setLoading(false);
    }
  }, [view, reading, asOf]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const download = async () => {
    setExporting(true);
    setError(null);
    try {
      const { blob, filename } = await exportRegister({ format, reading, as_of_date: asOf || undefined });
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = filename;
      anchor.click();
      URL.revokeObjectURL(url);
      toast.success(`${READINGS.find((item) => item.value === reading)?.label} reading exported. The export is recorded.`);
    } catch (err) {
      const code = status(err);
      setError(
        code === 403 ? "You do not have permission to export the register."
          : code === 422 && format === "docx" ? "Word export is not installed on this server. Use Excel or PDF."
            : "The export could not be made.",
      );
    } finally {
      setExporting(false);
    }
  };

  // Steps change today's records, so they are not offered while a past day is shown.
  const past = Boolean(asOf);

  const eventSteps = (event: RegisterEvent): { label: string; step: Step }[] => {
    if (past) return [];
    const code = event.event_code;
    const out: { label: string; step: Step }[] = [];
    if (event.review_state === "unreviewed") {
      out.push({ label: "Event checked", step: {
        title: `Record that ${code} was checked`,
        description: "This says the event's description matches its sources. It does not say what happened or who is right.",
        confirm: "Record check", done: "Check recorded.", fields: [NOTE],
        run: (values) => reviewEvent(code, values.note.trim() || null),
      } });
    }
    if (event.review_state === "reviewed") {
      out.push({ label: "Second check", step: {
        title: `Second check of ${code} by another person`,
        description: "A different person confirms the description. The person who made the first check cannot make this one.",
        confirm: "Record second check", done: "Second check recorded.", fields: [NOTE],
        run: (values) => verifyEvent(code, values.note.trim() || null),
      } });
    }
    out.push({ label: "Correct description", step: {
      title: `Correct how ${code} is described`,
      description: "Changes the title, category or location. Later automatic runs keep your wording. A responsibility, an entitlement or an outcome cannot be typed in.",
      confirm: "Save correction", done: "Correction saved.",
      fields: [
        { name: "title", label: "Title", initial: event.title },
        { name: "category", label: "Category", initial: event.category ?? "", optional: true },
        { name: "location", label: "Location", initial: event.location ?? "", optional: true },
        REASON,
      ],
      run: (values) => correctEvent(code, {
        reason: values.reason.trim(),
        expected_revision: event.revision,
        ...(values.title.trim() !== event.title ? { title: values.title.trim() } : {}),
        ...(values.category.trim() !== (event.category ?? "") ? { category: values.category.trim() } : {}),
        ...(values.location.trim() !== (event.location ?? "") ? { location: values.location.trim() } : {}),
      }),
    } });
    out.push({ label: "Merge into another event", step: {
      title: `Merge ${code} into another event`,
      description: "For two events that are the same matter. Both Event IDs keep working, every source is kept, and the merge can be undone. A merge is your assessment that they are the same matter.",
      confirm: "Merge", done: "Events merged.",
      fields: [{ name: "into", label: "Event ID of the event to keep" }, REASON],
      run: (values) => mergeEvent(code, values.into.trim(), values.reason.trim()),
    } });
    out.push({ label: "Link to a claim or variation", step: {
      title: `Link ${code} to a claim or a variation`,
      description: LINK_NOTE,
      confirm: "Propose link", done: "Link proposed. It needs checking.",
      fields: [
        { name: "target_type", label: "Kind of record", kind: "select", options: TARGETS },
        { name: "target_id", label: "Identifier of the claim or variation" },
        { name: "relation", label: "How the event bears on it", kind: "select", options: RELATIONS },
        NOTE,
      ],
      run: (values) => linkEventToRecord(code, {
        target_type: values.target_type as "claim" | "variation", target_id: values.target_id.trim(),
        relation: values.relation, note: values.note.trim() || null,
      }),
    } });
    return out;
  };

  const developmentSteps = (event: RegisterEvent, item: Development): { label: string; step: Step }[] => {
    if (past || item.state !== "active") return [];
    const id = item.development_id;
    const out: { label: string; step: Step }[] = [];
    if (item.review_state === "unreviewed") {
      out.push({ label: "Matches the source", step: {
        title: "Record that this entry matches its source",
        description: "This says the entry was read correctly and belongs to this event. It does not say the statement is true.",
        confirm: "Record check", done: "Check recorded.", fields: [NOTE],
        run: (values) => reviewDevelopment(id, values.note.trim() || null),
      } });
    }
    if (item.review_state === "reviewed") {
      out.push({ label: "Second check", step: {
        title: "Second check by another person",
        description: "A different person confirms the entry. The person who made the first check cannot make this one.",
        confirm: "Record second check", done: "Second check recorded.", fields: [NOTE],
        run: (values) => verifyDevelopment(id, values.note.trim() || null),
      } });
    }
    out.push({ label: "Reject", step: {
      title: "Reject this entry",
      description: "For an entry that does not belong in the register. It leaves every reading and is kept with its history; it can be restored.",
      confirm: "Reject", done: "Entry rejected.", fields: [REASON],
      run: (values) => rejectDevelopment(id, values.reason.trim()),
    } });
    out.push({ label: "Move to another event", step: {
      title: "Move this entry to another event",
      description: "For an entry placed on the wrong event. Only this entry moves; later automatic runs keep it where you put it.",
      confirm: "Move", done: "Entry moved.",
      fields: [{ name: "into", label: "Event ID of the event it belongs to" }, REASON],
      run: (values) => moveDevelopments(event.event_code, { into: values.into.trim(), development_ids: [id], reason: values.reason.trim() }),
    } });
    if (event.developments.length > 1) {
      out.push({ label: "Split into a new event", step: {
        title: "Open a new event from this entry",
        description: `For an entry about a different matter. ${event.event_code} keeps its Event ID and its other entries.`,
        confirm: "Split", done: "New event opened.",
        fields: [{ name: "title", label: "Title of the new event" }, REASON],
        run: (values) => splitEvent(event.event_code, { development_ids: [id], title: values.title.trim(), reason: values.reason.trim() }),
      } });
    }
    return out;
  };

  const linkSteps = (item: RecordLink): { label: string; step: Step }[] => {
    if (past) return [];
    const out: { label: string; step: Step }[] = [];
    if (item.review_state === "unreviewed") {
      out.push({ label: "Link checked", step: {
        title: "Record that this link was checked", description: LINK_NOTE,
        confirm: "Record check", done: "Check recorded.", fields: [NOTE],
        run: (values) => reviewRecordLink(item.link_id, values.note.trim() || null),
      } });
    }
    if (item.review_state === "reviewed") {
      out.push({ label: "Second check", step: {
        title: "Second check of this link by another person", description: LINK_NOTE,
        confirm: "Record second check", done: "Second check recorded.", fields: [NOTE],
        run: (values) => verifyRecordLink(item.link_id, values.note.trim() || null),
      } });
    }
    out.push({ label: "Withdraw link", step: {
      title: "Withdraw this link", description: "The link leaves every reading and is kept with its history.",
      confirm: "Withdraw", done: "Link withdrawn.", fields: [REASON],
      run: (values) => withdrawRecordLink(item.link_id, values.reason.trim()),
    } });
    return out;
  };

  const developmentRow = (event: RegisterEvent, item: Development) => (
    <li key={item.development_id} data-testid={`development-${item.development_id}`} className="rounded-md border p-2 text-sm sm:p-3">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-medium tabular-nums">{item.development_date ?? "Date not identified"}</span>
        <Badge variant="neutral">
          {item.decision_reliable ? `Recorded in a verified decision of ${party(item.asserted_by)}` : `Statement of ${party(item.asserted_by)}`}
        </Badge>
        {item.stance && <Badge variant="outline">{words(item.stance)}</Badge>}
        <Badge variant={item.review_state === "unreviewed" ? "outline" : "neutral"}>{REVIEW[item.review_state] ?? item.review_state}</Badge>
        {item.citation?.page_number != null && <span className="text-muted-foreground">Page {item.citation.page_number}</span>}
      </div>
      <p className="mt-2">{item.summary}</p>
      {item.label?.label && <p className="mt-1 text-muted-foreground">Standing today: {item.label.label}</p>}
      {(item.label?.open_flags ?? item.review_flags).length > 0 && (
        <ul className="mt-1 list-disc pl-5 text-amber-800">
          {(item.label?.open_flags ?? item.review_flags).map((flag) => <li key={flag}>{words(flag)}</li>)}
        </ul>
      )}
      <div className="mt-2 flex flex-wrap gap-2">
        {developmentSteps(event, item).map((entry) => (
          <Button key={entry.label} size="sm" variant="outline" className="h-auto min-h-9 max-w-full whitespace-normal text-left" onClick={() => setStep(entry.step)}>{entry.label}</Button>
        ))}
      </div>
    </li>
  );

  const classificationBlock = (event: RegisterEvent) => {
    const found = event.classification;
    if (!found || (found.letters.length === 0 && found.possibly_same_event.length === 0)) return null;
    const rows = CLASSIFIED.filter(([name]) => found.fields[name]);
    const alleged = found.letters.filter((letter) => letter.responsibility_as_read_from_letter?.value);
    return (
      <section data-testid={`classification-${event.event_code}`} aria-label={`Classification of ${event.event_code}`}
        className="space-y-2 rounded-md border border-blue-200 bg-blue-50 p-3 text-sm dark:border-blue-900 dark:bg-blue-950">
        <p className="flex items-start gap-2 font-medium">
          <Info className="mt-0.5 h-4 w-4 shrink-0" aria-hidden />
          Suggested from the details extracted from {found.letters.length} {found.letters.length === 1 ? "letter" : "letters"}. Not reviewed.
        </p>
        {rows.length > 0 && (
          <dl className="grid grid-cols-1 gap-x-4 gap-y-1 sm:grid-cols-2">
            {rows.map(([name, label]) => {
              const field = found.fields[name]!;
              return (
                <div key={name} className="flex flex-wrap gap-x-2">
                  <dt className="text-muted-foreground">{label}</dt>
                  <dd>
                    {field.value}
                    <span className="text-muted-foreground">
                      {" "}({field.letters_agreeing} of {field.letters_with_a_value} {field.letters_with_a_value === 1 ? "letter" : "letters"}
                      {field.basis === "corrected_by_person_on_letter" ? ", corrected on the letter" : ""}
                      {field.other_values.length > 0 ? `; other letters read: ${field.other_values.join(", ")}` : ""})
                    </span>
                  </dd>
                </div>
              );
            })}
          </dl>
        )}
        {alleged.length > 0 && (
          <div>
            <p className="text-muted-foreground">Responsibility as read from each letter. This is what the letter was read as alleging, not a finding.</p>
            <ul className="list-disc pl-5">
              {alleged.map((letter) => (
                <li key={letter.document_id}>
                  {letter.letter_no || "Letter without a number"}{letter.document_date ? `, ${letter.document_date}` : ""}
                  {letter.sender_as_recorded ? `, from ${letter.sender_as_recorded}` : ""}: {letter.responsibility_as_read_from_letter!.value}
                </li>
              ))}
            </ul>
          </div>
        )}
        {found.possibly_same_event.length > 0 && (
          <p>
            A letter was read as concerning {found.possibly_same_event.map((other) => `${other.event_code ?? "another event"} (${other.title ?? ""})`).join(", ")}.
            {" "}Nothing was merged. Check whether it is the same event.
          </p>
        )}
      </section>
    );
  };

  const eventCard = (event: RegisterEvent, groupKey: string) => {
    const key = `${groupKey}:${event.event_uuid}`;
    const shown = Boolean(open[key]);
    const dates = event.developments.map((item) => item.development_date).filter(Boolean).sort() as string[];
    const unchecked = event.unreviewed_developments ?? 0;
    return (
      <li key={key} data-testid={`event-${event.event_code}`} className="rounded-md border">
        <button type="button" aria-expanded={shown} className="flex w-full flex-wrap items-center gap-2 p-3 text-left hover:bg-muted"
          onClick={() => setOpen((current) => ({ ...current, [key]: !shown }))}>
          {shown ? <ChevronDown className="h-4 w-4" aria-hidden /> : <ChevronRight className="h-4 w-4" aria-hidden />}
          <span className="font-mono text-sm">{event.event_code}</span>
          <span className="font-medium">{event.title}</span>
          <span className="text-sm text-muted-foreground">
            {dates.length ? (dates[0] === dates[dates.length - 1] ? dates[0] : `${dates[0]} to ${dates[dates.length - 1]}`) : "No dated entry"}
          </span>
          <Badge variant="outline">{event.developments.length} {event.developments.length === 1 ? "entry" : "entries"}</Badge>
          {unchecked > 0 && <Badge variant="outline">{unchecked} not checked</Badge>}
          <Badge variant={event.review_state === "unreviewed" ? "outline" : "neutral"}>Event: {REVIEW[event.review_state] ?? event.review_state}</Badge>
        </button>
        {shown && (
          <div className="space-y-3 border-t p-2 sm:p-3">
            <div className="flex flex-wrap gap-2">
              {eventSteps(event).map((entry) => (
                <Button key={entry.label} size="sm" variant="outline" className="h-auto min-h-9 max-w-full whitespace-normal text-left" onClick={() => setStep(entry.step)}>{entry.label}</Button>
              ))}
            </div>
            {classificationBlock(event)}
            <ul className="space-y-2" aria-label={`Entries of ${event.event_code}`}>
              {[...event.developments].sort((a, b) => String(a.development_date ?? "").localeCompare(String(b.development_date ?? "")))
                .map((item) => developmentRow(event, item))}
            </ul>
            {(event.record_links ?? []).length > 0 && (
              <div>
                <h4 className="text-sm font-semibold">Links to claims and variations</h4>
                <p className="text-sm text-muted-foreground">{LINK_NOTE}</p>
                <ul className="mt-1 space-y-2">
                  {(event.record_links ?? []).map((item) => (
                    <li key={item.link_id} data-testid={`link-${item.link_id}`} className="rounded-md border p-2 text-sm">
                      <span className="font-medium">{relation(item.relation)}</span> {item.target_type} {item.target_id}{" "}
                      <Badge variant={item.review_state === "unreviewed" ? "outline" : "neutral"}>{REVIEW[item.review_state] ?? item.review_state}</Badge>
                      <span className="ml-2 inline-flex flex-wrap gap-2">
                        {linkSteps(item).map((entry) => (
                          <Button key={entry.label} size="sm" variant="outline" className="h-auto min-h-9 max-w-full whitespace-normal text-left" onClick={() => setStep(entry.step)}>{entry.label}</Button>
                        ))}
                      </span>
                    </li>
                  ))}
                </ul>
              </div>
            )}
            {(event.obligations ?? []).length > 0 && (
              <div>
                <h4 className="text-sm font-semibold">Provisions of the Contract with an occurrence here</h4>
                <ul className="mt-1 list-disc pl-5 text-sm">
                  {(event.obligations ?? []).map((item, index) => (
                    <li key={index}>
                      Clause {item.provision?.clause_no ?? "not identified"}: {item.provision?.required_action ?? "action not recorded"}.
                      {" "}State on the day: {words(item.computed?.state) || "not computed"}
                      {item.computed?.due_date ? `, due ${item.computed.due_date}` : ""}.
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        )}
      </li>
    );
  };

  const heading = (
    <div className="flex items-center gap-2">
      <ListTree className="h-6 w-6 shrink-0 text-blue-600" aria-hidden="true" />
      <div>
        <h1 className="text-xl font-bold sm:text-2xl">Event register</h1>
        <p className="text-sm text-muted-foreground">
          The matters this project's letters are about, each with what the parties have said on it, in date order.
        </p>
      </div>
    </div>
  );

  if (off) {
    return (
      <div className="container mx-auto space-y-6 p-4 sm:p-6">
        {heading}
        <div role="status" className="flex items-start gap-2 rounded-md border border-amber-300 bg-amber-50 p-3 text-sm text-amber-900">
          <Info className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
          <span>The event register is not switched on for this project.</span>
        </div>
      </div>
    );
  }

  const current = READINGS.find((item) => item.value === reading) ?? READINGS[0];
  const groups = result?.groups ?? [];
  const grouped = groups.length > 1 || (groups[0] && groups[0].key !== "all");

  return (
    <div className="container mx-auto space-y-6 p-4 sm:p-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        {heading}
        <Button type="button" variant="outline" onClick={() => void refresh()} disabled={loading}>
          {loading ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <RefreshCw className="mr-2 h-4 w-4" />} Refresh
        </Button>
      </div>

      <div role="note" className="flex items-start gap-2 rounded-md border border-blue-200 bg-blue-50 p-3 text-sm text-blue-900">
        <Info className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
        <span>
          Every entry is the statement of the party that made it. A check confirms that an entry matches its source.
          It does not make the statement true, and nobody can mark a statement as established here.{" "}
          <Link className="underline" to="/letter-statements">Statements read from each letter and party roles</Link>
        </span>
      </div>

      <Card>
        <CardHeader className="flex-col items-stretch justify-start space-y-3">
          <CardTitle className="text-base">Register</CardTitle>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
            <div>
              <Label htmlFor="register-reading">Reading</Label>
              <select id="register-reading" className={SELECT} value={reading} onChange={(event) => setReading(event.target.value as Reading)}>
                {READINGS.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
              </select>
            </div>
            <div>
              <Label htmlFor="register-view">View</Label>
              <select id="register-view" className={SELECT} value={view} onChange={(event) => setView(event.target.value)}>
                {(views.length ? views : [{ key: "master", title: "Master project chronology", reads: "", parameter: null }])
                  .filter((entry) => entry.parameter !== "reference")
                  .map((entry) => <option key={entry.key} value={entry.key}>{entry.title}</option>)}
              </select>
            </div>
            <div>
              <Label htmlFor="register-as-of">As it stood on (optional)</Label>
              <Input id="register-as-of" type="date" max={today()} value={asOf} onChange={(event) => setAsOf(event.target.value)} />
            </div>
            <div>
              <Label htmlFor="register-format">Export as</Label>
              <div className="flex gap-2">
                <select id="register-format" className={SELECT} value={format} onChange={(event) => setFormat(event.target.value as "xlsx" | "pdf" | "docx")}>
                  {FORMATS.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
                </select>
                <Button type="button" variant="outline" onClick={() => void download()} disabled={exporting}>
                  {exporting ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Download className="mr-2 h-4 w-4" />} Export
                </Button>
              </div>
            </div>
          </div>
          <p role="status" data-testid="reading-note" className="text-sm text-muted-foreground">
            <span className="font-medium text-foreground">{current.label} reading.</span> {current.note}
            {past && " Shown as it stood on the chosen day: entries cannot be changed from this view."}
          </p>
        </CardHeader>
        <CardContent>
      {error && <p role="alert" className="pb-3 text-sm text-destructive">{error}</p>}

      {loading && !result ? (
        <p className="py-10 text-center text-sm text-muted-foreground">
          <span className="inline-flex items-center gap-2"><Loader2 className="h-4 w-4 animate-spin" /> Loading register…</span>
        </p>
      ) : !result || result.total === 0 ? (
        <p className="py-10 text-center text-sm text-muted-foreground">
          {reading === "live_working" ? "Nothing is in this view yet." : `Nothing in this view has reached the ${current.label.toLowerCase()} reading yet.`}
        </p>
      ) : (
        <div className="space-y-5">
          <p className="text-sm text-muted-foreground">{result.total} in this view.</p>
          {groups.map((group) => (
            <section key={group.key} aria-label={group.label} className="space-y-2">
              {grouped && <h2 className="text-base font-semibold">{group.label} <span className="text-sm font-normal text-muted-foreground">({group.total})</span></h2>}
              {group.items ? (
                <div className="overflow-x-auto" role="region" aria-label="Pending actions table" tabIndex={0}>
                <Table className="min-w-[56rem]">
                  <TableHeader>
                    <TableRow>
                      <TableHead>What is open</TableHead><TableHead>Due</TableHead><TableHead>Date</TableHead>
                      <TableHead>Event</TableHead><TableHead>Stated by or clause</TableHead><TableHead>State on the day</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {group.items.map((item, index) => (
                      <TableRow key={`${item.event_uuid}-${index}`}>
                        <TableCell><span className="font-medium">{PENDING[item.kind] ?? words(item.kind)}</span><br />{item.summary}</TableCell>
                        <TableCell>{item.due_date ?? "Not computed"}</TableCell>
                        <TableCell>{item.date ?? ""}</TableCell>
                        <TableCell className="font-mono text-sm">{item.event_code}</TableCell>
                        <TableCell>{item.stated_by ? party(item.stated_by) : `Clause ${item.provision?.clause_no ?? "not identified"}`}</TableCell>
                        <TableCell>{words(item.computed?.state) || "Awaiting a reply"}</TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
                </div>
              ) : (
                <ul className="space-y-2">{(group.events ?? []).map((event) => eventCard(event, group.key))}</ul>
              )}
            </section>
          ))}
          {(result.subsequently_discovered ?? []).length > 0 && (
            <section aria-label="Subsequently discovered" className="space-y-2">
              <h2 className="text-base font-semibold">Subsequently discovered</h2>
              <p className="text-sm text-muted-foreground">
                Dated on or before the chosen day, but not in the system until later. Shown apart so the reading of that day stays as it was.
              </p>
              <ul className="space-y-2">
                {(result.subsequently_discovered ?? []).map((item) => (
                  <li key={item.development_id} className="rounded-md border p-3 text-sm">
                    <span className="font-medium tabular-nums">{item.development_date ?? "Date not identified"}</span>{" "}
                    <Badge variant="neutral">Statement of {party(item.asserted_by)}</Badge>
                    <p className="mt-1">{item.summary}</p>
                  </li>
                ))}
              </ul>
            </section>
          )}
        </div>
      )}
        </CardContent>
      </Card>

      <StepDialog step={step} onClose={() => setStep(null)} onDone={() => void refresh()} />
    </div>
  );
};

export default EventRegisterPage;

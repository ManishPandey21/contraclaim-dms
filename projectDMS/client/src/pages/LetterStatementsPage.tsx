import React, { useCallback, useEffect, useState } from "react";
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
  correctLetterStatement,
  getLetterStatement,
  listLetterStatements,
  listPartyRoles,
  proposePartyRoles,
  rejectLetterStatement,
  reviewLetterStatement,
  setPartyRole,
  takeLetterStatements,
  verifyLetterStatement,
  type LetterStatement,
  type PartyRef,
  type PartyRole,
  type PartyRoleEntry,
  type ReviewState,
  type Stance,
  type TakeResult,
} from "@/services/letter-statements-api";

/**
 * Review of the statements read from letters, and of the project's party roles.
 *
 * The screen offers every step and shows the server's answer; the server alone
 * decides who may take it. A review or a verification records that the entry
 * matches the page of the letter. There is no control here, and no field on the
 * server, that says a statement is true or established.
 */

type Option<T extends string = string> = { value: T; label: string };

const ROLES: Option<PartyRole>[] = [
  { value: "employer", label: "Employer" },
  { value: "engineer", label: "Engineer" },
  { value: "contractor", label: "Contractor" },
  { value: "subcontractor", label: "Subcontractor" },
  { value: "authority", label: "Authority" },
  { value: "other", label: "Other" },
  { value: "unidentified", label: "Not identified" },
];
const STANCES: Option<Stance>[] = [
  { value: "alleges", label: "Alleges" },
  { value: "admits", label: "Admits" },
  { value: "denies", label: "Denies" },
  { value: "disputes", label: "Disputes" },
  { value: "reserves", label: "Reserves rights" },
  { value: "requests", label: "Requests" },
  { value: "instructs", label: "Instructs" },
  { value: "undertakes", label: "Undertakes" },
  { value: "notifies", label: "Notifies" },
];
const REVIEW_STATES: Option<ReviewState | "">[] = [
  { value: "", label: "Any" },
  { value: "unreviewed", label: "Not checked" },
  { value: "reviewed", label: "Checked against the page" },
  { value: "verified", label: "Checked by two people" },
  { value: "rejected", label: "Rejected" },
];
const ORIGINS: Record<string, string> = { rule: "Read by rules", ai_model: "Proposed by the AI model", person: "Entered by a person" };
const FLAGS: Record<string, string> = {
  unidentified_party: "The sender is not in the party roles",
  ambiguous_party: "The sender matches more than one party",
  party_role_unreviewed: "The sender's role has not been reviewed",
  party_role_changed: "The party's role changed after this was checked",
  page_needs_review: "The page text needs review",
};
const SELECT = "h-9 w-full rounded-md border border-input bg-background px-3 text-sm";

const label = <T extends string>(options: Option<T>[], value?: string | null) =>
  options.find((option) => option.value === value)?.label ?? value ?? "";
const party = (ref?: PartyRef | null) => {
  const role = label(ROLES, ref?.party_role ?? "unidentified");
  return ref?.party_label ? `${ref.party_label} (${role})` : role;
};
const letterName = (item: DocumentItem) => item.letterNo || item.subject || item.name || item.filename || item._id || item.id || "";
/** The register is behind a switch; while it is off the server answers 404 for every route. */
const switchedOff = (error: unknown) =>
  (error as { response?: { status?: number } })?.response?.status === 404 &&
  /not switched on/i.test(requestErrorText(error, ""));

type Field = { name: string; label: string; kind?: "text" | "textarea" | "select"; options?: Option[]; initial?: string; optional?: boolean };
type Step = { title: string; description: string; confirm: string; done: string; fields: Field[]; run: (values: Record<string, string>) => Promise<unknown> };

const REASON: Field = { name: "reason", label: "Reason (at least 10 characters)", kind: "textarea" };
const NOTE: Field = { name: "note", label: "Note (optional)", kind: "textarea", optional: true };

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
      setError(requestErrorText(err, "The step could not be completed.", "statement"));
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
            const change = (value: string) => setValues((current) => ({ ...current, [field.name]: value }));
            return (
              <div key={field.name} className="space-y-1">
                <Label htmlFor={id}>{field.label}</Label>
                {field.kind === "textarea" ? (
                  <Textarea id={id} value={values[field.name] ?? ""} onChange={(event) => change(event.target.value)} />
                ) : field.kind === "select" ? (
                  <select id={id} className={SELECT} value={values[field.name] ?? ""} onChange={(event) => change(event.target.value)}>
                    <option value="">Choose</option>
                    {(field.options ?? []).map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
                  </select>
                ) : (
                  <Input id={id} value={values[field.name] ?? ""} onChange={(event) => change(event.target.value)} />
                )}
              </div>
            );
          })}
          {error && <p role="alert" className="text-sm text-red-700">{error}</p>}
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={onClose} disabled={busy}>Cancel</Button>
          <Button onClick={() => void submit()} disabled={busy || missing}>
            {busy && <Loader2 className="mr-2 h-4 w-4 animate-spin" />} {step.confirm}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
};

const LetterStatementsPage: React.FC = () => {
  const [off, setOff] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [roles, setRoles] = useState<PartyRoleEntry[]>([]);
  const [statements, setStatements] = useState<LetterStatement[]>([]);
  const [total, setTotal] = useState(0);
  const [reviewState, setReviewState] = useState<ReviewState | "">("");
  const [letter, setLetter] = useState<{ id: string; name: string } | null>(null);
  const [words, setWords] = useState("");
  const [found, setFound] = useState<DocumentItem[] | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [taken, setTaken] = useState<TakeResult | null>(null);
  const [quotes, setQuotes] = useState<Record<string, NonNullable<LetterStatement["source"]>>>({});
  const [step, setStep] = useState<Step | null>(null);

  const refresh = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [roleList, statementList] = await Promise.all([
        listPartyRoles(),
        listLetterStatements({ document_id: letter?.id, review_state: reviewState || undefined, limit: 200 }),
      ]);
      setRoles(roleList.items);
      setStatements(statementList.items);
      setTotal(statementList.total);
      setOff(false);
    } catch (err) {
      if (switchedOff(err)) setOff(true);
      else setError(requestErrorText(err, "The statements could not be loaded.", "statement"));
    } finally {
      setLoading(false);
    }
  }, [letter, reviewState]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const act = async (name: string, run: () => Promise<void>, fallback: string) => {
    setBusy(name);
    setError(null);
    try {
      await run();
    } catch (err) {
      setError(requestErrorText(err, fallback, "statement"));
    } finally {
      setBusy(null);
    }
  };

  const findLetters = () => act("find", async () => {
    setFound((await listDocuments({ q: words.trim(), limit: 10 })).documents ?? []);
  }, "The letters could not be listed.");

  const propose = () => act("propose", async () => {
    const result = await proposePartyRoles();
    toast.success(result.proposed ? `${result.proposed} parties listed. Set a role for each.` : "No new sender or recipient was found.");
    await refresh();
  }, "The senders and recipients could not be listed.");

  const take = () => act("take", async () => {
    if (!letter) return;
    setTaken(await takeLetterStatements(letter.id));
    await refresh();
  }, "The statements could not be read from this letter.");

  const showWords = (statement: LetterStatement) => act(`words-${statement.assertion_id}`, async () => {
    const full = await getLetterStatement(statement.assertion_id);
    setQuotes((current) => ({ ...current, [statement.assertion_id]: full.source ?? { quote: null, current: false, reason: "The words could not be read" } }));
  }, "The words could not be read from the page.");

  const roleStep = (entry: PartyRoleEntry): Step => ({
    title: `Role of ${entry.party_label}`,
    description: "The role under the Contract. It is not the party this organisation represents. Statements not yet checked " +
      "follow the change; checked ones are flagged for another look.",
    confirm: "Save role", done: "Role saved.",
    fields: [
      { name: "party_role", label: "Role under the Contract", kind: "select", options: ROLES, initial: entry.party_role },
      { name: "aliases", label: "Other names used in letters (one per line)", kind: "textarea", optional: true, initial: entry.aliases.join("\n") },
      REASON,
    ],
    run: (values) => setPartyRole(entry.party_key, {
      party_label: entry.party_label,
      party_role: values.party_role as PartyRole,
      aliases: values.aliases.split("\n").map((item) => item.trim()).filter(Boolean),
      reason: values.reason.trim(),
    }),
  });

  const steps = (statement: LetterStatement): { label: string; step: Step }[] => {
    if (statement.state !== "active") return [];
    const id = statement.assertion_id;
    const out: { label: string; step: Step }[] = [];
    if (statement.review_state === "unreviewed") {
      out.push({ label: "Matches the page", step: {
        title: "Record that this entry matches the page",
        description: "This says the entry was read correctly from the letter. It does not say the statement is true.",
        confirm: "Record check", done: "Check recorded.", fields: [NOTE],
        run: (values) => reviewLetterStatement(id, values.note.trim() || null),
      } });
    }
    if (statement.review_state === "reviewed") {
      out.push({ label: "Second check", step: {
        title: "Second check by another person",
        description: "A different person confirms the entry matches the page. The person who made the first check cannot make this one.",
        confirm: "Record second check", done: "Second check recorded.", fields: [NOTE],
        run: (values) => verifyLetterStatement(id, values.note.trim() || null),
      } });
    }
    if (statement.review_state !== "rejected") {
      out.push({ label: "Reject", step: {
        title: "Reject this entry",
        description: "For an entry that was not read correctly from the page. It is kept with its history.",
        confirm: "Reject", done: "Entry rejected.", fields: [REASON],
        run: (values) => rejectLetterStatement(id, values.reason.trim()),
      } });
    }
    out.push({ label: "Correct", step: {
      title: "Correct how this was read",
      description: "Your reading replaces the earlier one, which is kept. A correction changes how the letter was read, " +
        "not whether what it says is true.",
      confirm: "Save correction", done: "Correction saved. It needs checking again.",
      fields: [
        { name: "proposition", label: "What the letter says, in short", initial: statement.proposition },
        { name: "stance", label: "What the sender is doing", kind: "select", options: STANCES, initial: statement.stance ?? "", optional: true },
        { name: "party_key", label: "Whose statement it is", kind: "select", optional: true, initial: statement.asserted_by?.party_key ?? "",
          options: roles.map((entry) => ({ value: entry.party_key, label: party(entry) })) },
        REASON,
      ],
      run: (values) => correctLetterStatement(id, {
        reason: values.reason.trim(),
        ...(values.proposition.trim() !== statement.proposition ? { proposition: values.proposition.trim() } : {}),
        ...(values.stance && values.stance !== statement.stance ? { stance: values.stance as Stance } : {}),
        ...(values.party_key && values.party_key !== statement.asserted_by?.party_key ? { party_key: values.party_key } : {}),
      }),
    } });
    return out;
  };

  if (off) {
    return (
      <div className="space-y-3 p-6">
        <h1 className="text-2xl font-semibold">Letter statements</h1>
        <p role="status" className="max-w-2xl rounded-md border bg-muted p-4 text-sm">
          The event register is not switched on for this project, so no statements have been read from its letters.
        </p>
      </div>
    );
  }

  return (
    <div className="space-y-6 p-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="max-w-3xl">
          <h1 className="text-2xl font-semibold">Letter statements</h1>
          <p className="text-sm text-muted-foreground">
            What each letter says, recorded as the statement of the party that wrote it. A check confirms that an entry
            matches the page of the letter. It does not make the statement true, and nobody can mark a statement as
            established here.
          </p>
        </div>
        <Button variant="outline" size="sm" onClick={() => void refresh()} disabled={loading}>
          <RefreshCw className="mr-2 h-4 w-4" /> Refresh
        </Button>
      </div>

      {error && <p role="alert" className="text-sm text-red-700">{error}</p>}

      <section aria-label="Party roles" className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-lg font-semibold">Party roles</h2>
            <p className="text-sm text-muted-foreground">
              Who is the Employer, the Engineer and the Contractor under the Contract. The system lists names only; a
              person sets each role.
            </p>
          </div>
          <Button variant="outline" size="sm" onClick={() => void propose()} disabled={busy === "propose"}>
            {busy === "propose" && <Loader2 className="mr-2 h-4 w-4 animate-spin" />} List senders and recipients
          </Button>
        </div>
        {loading && roles.length === 0 ? (
          <p className="flex items-center text-sm text-muted-foreground"><Loader2 className="mr-2 h-4 w-4 animate-spin" /> Loading</p>
        ) : roles.length === 0 ? (
          <p className="text-sm text-muted-foreground">No party is listed yet. List the senders and recipients of the letters to begin.</p>
        ) : (
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Party</TableHead><TableHead>Role under the Contract</TableHead><TableHead>Other names</TableHead>
                <TableHead>State</TableHead><TableHead />
              </TableRow>
            </TableHeader>
            <TableBody>
              {roles.map((entry) => (
                <TableRow key={entry.party_key} data-testid={`party-${entry.party_key}`}>
                  <TableCell className="font-medium">{entry.party_label}</TableCell>
                  <TableCell>{label(ROLES, entry.party_role)}</TableCell>
                  <TableCell className="text-sm text-muted-foreground">{entry.aliases.filter((alias) => alias !== entry.party_label).join(", ")}</TableCell>
                  <TableCell>
                    <Badge variant={entry.review_state === "unreviewed" ? "outline" : "neutral"}>
                      {entry.review_state === "unreviewed" ? "Role not set by a person" : "Set by a person"}
                    </Badge>
                  </TableCell>
                  <TableCell className="text-right">
                    <Button size="sm" variant="outline" onClick={() => setStep(roleStep(entry))}>Set role</Button>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </section>

      <section aria-label="Statements" className="space-y-3">
        <h2 className="text-lg font-semibold">Statements</h2>
        <div className="flex flex-wrap items-end gap-3">
          <div className="space-y-1">
            <Label htmlFor="letter-words">Letter</Label>
            {letter ? (
              <div className="flex items-center gap-2 rounded border p-2 text-sm">
                <span>{letter.name}</span>
                <Button size="sm" variant="outline" onClick={() => { setLetter(null); setTaken(null); setFound(null); }}>All letters</Button>
              </div>
            ) : (
              <div className="flex gap-2">
                <Input id="letter-words" className="w-64" placeholder="Letter number or subject" value={words}
                  onChange={(event) => setWords(event.target.value)} onKeyDown={(event) => event.key === "Enter" && void findLetters()} />
                <Button variant="outline" onClick={() => void findLetters()} disabled={busy === "find"}>Find</Button>
              </div>
            )}
          </div>
          <div className="space-y-1">
            <Label htmlFor="review-state">Check</Label>
            <select id="review-state" className={SELECT} value={reviewState} onChange={(event) => setReviewState(event.target.value as ReviewState | "")}>
              {REVIEW_STATES.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
            </select>
          </div>
          {letter && (
            <Button onClick={() => void take()} disabled={busy === "take"}>
              {busy === "take" && <Loader2 className="mr-2 h-4 w-4 animate-spin" />} Read statements from this letter
            </Button>
          )}
        </div>
        {!letter && found && (
          found.length === 0 ? <p className="text-sm text-muted-foreground">No letter of this project matches.</p> : (
            <ul className="max-w-xl divide-y rounded border text-sm">
              {found.map((item) => {
                const id = String(item._id || item.id || "");
                return (
                  <li key={id}>
                    <button type="button" className="w-full p-2 text-left hover:bg-muted"
                      onClick={() => { setLetter({ id, name: letterName(item) }); setFound(null); }}>
                      <span className="font-medium">{letterName(item)}</span>
                      {item.subject && item.letterNo && <span className="text-muted-foreground"> · {item.subject}</span>}
                    </button>
                  </li>
                );
              })}
            </ul>
          )
        )}
        {taken && (
          <p role="status" className="rounded-md border bg-muted p-3 text-sm">
            {taken.unavailable ?? `${taken.recorded} new, ${taken.already_recorded} already recorded, ` +
              `${taken.carried_forward} kept their checks, ${taken.made_stale} no longer in the letter.`}
            {taken.model_proposals?.failed && ` The AI model step did not run: ${taken.model_proposals.failed}`}
            {taken.model_proposals && !taken.model_proposals.failed && ` The AI model proposed ${taken.model_proposals.kept} more.`}
          </p>
        )}
        {loading && statements.length === 0 ? (
          <p className="flex items-center text-sm text-muted-foreground"><Loader2 className="mr-2 h-4 w-4 animate-spin" /> Loading</p>
        ) : statements.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            {letter ? "No statement has been read from this letter yet." : "No statement has been read from this project's letters yet."}
          </p>
        ) : (
          <>
            <p className="text-sm text-muted-foreground">Showing {statements.length} of {total}.</p>
            <ul className="space-y-3">
              {statements.map((statement) => {
                const quote = quotes[statement.assertion_id];
                return (
                  <li key={statement.assertion_id} data-testid={`statement-${statement.assertion_id}`} className="rounded border p-3 text-sm">
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge variant="neutral">
                        {statement.kind === "position" ? `Statement of ${party(statement.asserted_by)}` : "Record of the letter itself"}
                      </Badge>
                      {statement.stance && <Badge variant="outline">{label(STANCES, statement.stance)}</Badge>}
                      <Badge variant="outline">{ORIGINS[statement.origin] ?? statement.origin}</Badge>
                      <Badge variant={statement.review_state === "unreviewed" ? "outline" : "neutral"}>{label(REVIEW_STATES, statement.review_state)}</Badge>
                      {statement.state === "stale" && <Badge variant="danger">No longer in the current text of the letter</Badge>}
                      <span className="text-muted-foreground">Page {statement.citation.page_number}</span>
                    </div>
                    <p className="mt-2">{statement.proposition}</p>
                    {statement.review_flags.length > 0 && (
                      <ul className="mt-1 list-disc pl-5 text-amber-800">
                        {statement.review_flags.map((flag) => <li key={flag}>{FLAGS[flag] ?? flag}</li>)}
                      </ul>
                    )}
                    {quote && (
                      <blockquote className="mt-2 border-l-2 pl-3 text-muted-foreground">
                        {quote.quote ?? quote.reason ?? "The words are not available."}
                      </blockquote>
                    )}
                    <div className="mt-2 flex flex-wrap gap-2">
                      <Button size="sm" variant="outline" onClick={() => void showWords(statement)} disabled={busy === `words-${statement.assertion_id}`}>
                        Show the words on the page
                      </Button>
                      {steps(statement).map((item) => (
                        <Button key={item.label} size="sm" variant="outline" onClick={() => setStep(item.step)}>{item.label}</Button>
                      ))}
                    </div>
                  </li>
                );
              })}
            </ul>
          </>
        )}
      </section>

      <StepDialog step={step} onClose={() => setStep(null)} onDone={() => void refresh()} />
    </div>
  );
};

export default LetterStatementsPage;

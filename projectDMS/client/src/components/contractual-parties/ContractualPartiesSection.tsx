import React, { useCallback, useEffect, useState } from "react";
import { Loader2, Plus, RefreshCw, Trash2 } from "lucide-react";
import { toast } from "sonner";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Textarea } from "@/components/ui/textarea";
import { SELECT } from "@/components/event-register/steps";
import { requestErrorText } from "@/services/active-scope";
import {
  CONTRACTUAL_ROLES,
  applyPartyReconciliation,
  changeContractualParty,
  confirmDocumentParty,
  listContractualParties,
  mergeContractualParty,
  previewPartyReconciliation,
  registerContractualParty,
  roleLabel,
  type ContractualParty,
  type ContractualPartyInput,
  type ContractualRole,
  type PartyAppointment,
  type PartyRepresentative,
  type ProjectRef,
  type ReconciliationPreview,
  type SpellingGroup,
} from "@/services/contractual-parties-api";

/**
 * The Contractual Parties of one project: who is the Employer, the Contractor,
 * the Engineer and every other participant under its Contract, the names each
 * is written under, and who wrote and received each letter.
 *
 * The screen offers each step; the server alone decides who may take it. A
 * role shown here is the role under the Contract of this project. It is not an
 * account's role and not the party this organisation represents.
 */

const APPOINTED = CONTRACTUAL_ROLES.filter((item) => item.value !== "unidentified");
const lines = (text: string) => text.split("\n").map((item) => item.trim()).filter(Boolean);
const day = (value?: string | null) => (value ? value.slice(0, 10) : "");

type Draft = Omit<ContractualPartyInput, "aliases" | "email_domains" | "letter_number_prefixes"> & {
  aliases: string; email_domains: string; letter_number_prefixes: string;
};

const emptyDraft = (): Draft => ({
  party_label: "", party_role: "unidentified", short_name: "", abbreviation: "", aliases: "", email_domains: "",
  letter_number_prefixes: "",
  appointments: [], representatives: [], active: true, reason: "",
});

const draftOf = (party: ContractualParty): Draft => ({
  party_label: party.party_label,
  party_role: party.party_role,
  short_name: party.short_name ?? "",
  abbreviation: party.abbreviation ?? "",
  aliases: (party.aliases ?? []).filter((alias) => alias !== party.party_label).join("\n"),
  email_domains: (party.email_domains ?? []).join("\n"),
  letter_number_prefixes: (party.letter_number_prefixes ?? []).join("\n"),
  appointments: (party.appointments ?? []).map((item) => ({ ...item, document_ids: item.document_ids ?? [] })),
  representatives: (party.representatives ?? []).map((item) => ({ ...item, document_ids: item.document_ids ?? [] })),
  active: party.active !== false,
  reason: "",
});

const PartyDialog: React.FC<{
  scope: ProjectRef;
  party: ContractualParty | null;
  open: boolean;
  onClose: () => void;
  onSaved: () => void;
}> = ({ scope, party, open, onClose, onSaved }) => {
  const [draft, setDraft] = useState<Draft>(emptyDraft());
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (open) {
      setDraft(party ? draftOf(party) : emptyDraft());
      setError(null);
    }
  }, [open, party]);

  const set = <K extends keyof Draft>(name: K, value: Draft[K]) => setDraft((current) => ({ ...current, [name]: value }));
  const setAppointment = (index: number, change: Partial<PartyAppointment>) =>
    set("appointments", draft.appointments.map((item, at) => (at === index ? { ...item, ...change } : item)));
  const setPerson = (index: number, change: Partial<PartyRepresentative>) =>
    set("representatives", draft.representatives.map((item, at) => (at === index ? { ...item, ...change } : item)));

  const ready = draft.party_label.trim() && draft.reason.trim().length >= 10
    && draft.representatives.every((item) => item.name.trim());

  const save = async () => {
    setBusy(true);
    setError(null);
    const body: ContractualPartyInput = {
      ...draft,
      party_label: draft.party_label.trim(),
      short_name: draft.short_name?.trim() || null,
      abbreviation: draft.abbreviation?.trim() || null,
      aliases: lines(draft.aliases),
      email_domains: lines(draft.email_domains),
      letter_number_prefixes: lines(draft.letter_number_prefixes),
      appointments: draft.appointments.map((item) => ({
        ...item, effective_from: item.effective_from || null, effective_to: item.effective_to || null,
        authority: item.authority?.trim() || null,
      })),
      representatives: draft.representatives.map((item) => ({
        ...item, name: item.name.trim(), designation: item.designation?.trim() || null, email: item.email?.trim() || null,
        authority: item.authority?.trim() || null, effective_from: item.effective_from || null,
        effective_to: item.effective_to || null,
      })),
      reason: draft.reason.trim(),
    };
    try {
      if (party) await changeContractualParty(scope, party.party_key, body);
      else await registerContractualParty(scope, body);
      toast.success(party ? "Party updated" : "Party registered");
      onSaved();
      onClose();
    } catch (failure) {
      setError(requestErrorText(failure, "The party could not be saved", "party"));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={(next) => !next && !busy && onClose()}>
      <DialogContent className="max-h-[90vh] max-w-3xl overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{party ? `Change ${party.party_label}` : "Register a contractual party"}</DialogTitle>
          <DialogDescription>
            The role is the party's role under the Contract of this project. It is not an account's role in ContraClaim and it
            is not the party your organisation represents.
          </DialogDescription>
        </DialogHeader>
        <div className="grid gap-4 md:grid-cols-2">
          <div className="space-y-1 md:col-span-2">
            <Label htmlFor="party-name">Official organisation name</Label>
            <Input id="party-name" value={draft.party_label} onChange={(event) => set("party_label", event.target.value)} />
          </div>
          <div className="space-y-1">
            <Label htmlFor="party-role">Contractual role</Label>
            <select id="party-role" className={SELECT} value={draft.party_role}
              onChange={(event) => set("party_role", event.target.value as ContractualRole)}>
              {CONTRACTUAL_ROLES.map((item) => <option key={item.value} value={item.value}>{item.label}</option>)}
            </select>
          </div>
          <div className="space-y-1">
            <Label htmlFor="party-active">Status</Label>
            <select id="party-active" className={SELECT} value={draft.active ? "active" : "inactive"}
              onChange={(event) => set("active", event.target.value === "active")}>
              <option value="active">Active</option>
              <option value="inactive">Inactive</option>
            </select>
          </div>
          <div className="space-y-1">
            <Label htmlFor="party-short">Short name</Label>
            <Input id="party-short" value={draft.short_name ?? ""} onChange={(event) => set("short_name", event.target.value)} />
          </div>
          <div className="space-y-1">
            <Label htmlFor="party-abbreviation">Abbreviation</Label>
            <Input id="party-abbreviation" value={draft.abbreviation ?? ""} onChange={(event) => set("abbreviation", event.target.value)} />
          </div>
          <div className="space-y-1">
            <Label htmlFor="party-aliases">Alternative names and spellings, one per line</Label>
            <Textarea id="party-aliases" rows={4} value={draft.aliases} onChange={(event) => set("aliases", event.target.value)} />
          </div>
          <div className="space-y-1">
            <Label htmlFor="party-domains">Official email domains, one per line</Label>
            <Textarea id="party-domains" rows={4} placeholder="example.com" value={draft.email_domains}
              onChange={(event) => set("email_domains", event.target.value)} />
            <p className="text-xs text-muted-foreground">A domain can suggest a party. It never decides one.</p>
          </div>
          <div className="space-y-1">
            <Label htmlFor="party-letter-prefixes">How this party's letter numbers begin, one per line</Label>
            <Textarea id="party-letter-prefixes" rows={2} value={draft.letter_number_prefixes}
              onChange={(event) => set("letter_number_prefixes", event.target.value)} />
            <p className="text-xs text-muted-foreground">
              A letter whose number begins like another party's is left for a person to decide.
            </p>
          </div>
        </div>

        <section aria-label="Appointments" className="space-y-2">
          <div className="flex items-center justify-between">
            <div>
              <h3 className="text-sm font-semibold">Appointments and delegated authority</h3>
              <p className="text-xs text-muted-foreground">
                Add one where a role holds only for a period or under a delegation, for example a General Consultant appointed
                Engineer&apos;s Representative.
              </p>
            </div>
            <Button type="button" variant="outline" size="sm" onClick={() => set("appointments", [
              ...draft.appointments, { role: "engineers_representative", document_ids: [], active: true }])}>
              <Plus className="mr-1 h-4 w-4" />Add appointment
            </Button>
          </div>
          {draft.appointments.map((item, index) => (
            <div key={item.appointment_id ?? `new-${index}`} className="grid gap-2 rounded-md border p-3 md:grid-cols-4">
              <div className="space-y-1">
                <Label htmlFor={`appointment-role-${index}`}>Role</Label>
                <select id={`appointment-role-${index}`} className={SELECT} value={item.role}
                  onChange={(event) => setAppointment(index, { role: event.target.value as ContractualRole })}>
                  {APPOINTED.map((role) => <option key={role.value} value={role.value}>{role.label}</option>)}
                </select>
              </div>
              <div className="space-y-1">
                <Label htmlFor={`appointment-from-${index}`}>Effective from</Label>
                <Input id={`appointment-from-${index}`} type="date" value={day(item.effective_from)}
                  onChange={(event) => setAppointment(index, { effective_from: event.target.value })} />
              </div>
              <div className="space-y-1">
                <Label htmlFor={`appointment-to-${index}`}>Effective to</Label>
                <Input id={`appointment-to-${index}`} type="date" value={day(item.effective_to)}
                  onChange={(event) => setAppointment(index, { effective_to: event.target.value })} />
              </div>
              <div className="flex items-end justify-end">
                <Button type="button" variant="ghost" size="sm" aria-label={`Remove appointment ${index + 1}`}
                  onClick={() => set("appointments", draft.appointments.filter((_, at) => at !== index))}>
                  <Trash2 className="h-4 w-4" />
                </Button>
              </div>
              <div className="space-y-1 md:col-span-2">
                <Label htmlFor={`appointment-authority-${index}`}>Authority delegated, in the words of the appointment</Label>
                <Textarea id={`appointment-authority-${index}`} rows={2} value={item.authority ?? ""}
                  onChange={(event) => setAppointment(index, { authority: event.target.value })} />
              </div>
              <div className="space-y-1 md:col-span-2">
                <Label htmlFor={`appointment-documents-${index}`}>Supporting document ids, one per line</Label>
                <Textarea id={`appointment-documents-${index}`} rows={2} value={item.document_ids.join("\n")}
                  onChange={(event) => setAppointment(index, { document_ids: lines(event.target.value) })} />
              </div>
            </div>
          ))}
        </section>

        <section aria-label="Authorised representatives" className="space-y-2">
          <div className="flex items-center justify-between">
            <div>
              <h3 className="text-sm font-semibold">Authorised representatives</h3>
              <p className="text-xs text-muted-foreground">People who sign or act for this party. They are not user accounts.</p>
            </div>
            <Button type="button" variant="outline" size="sm" onClick={() => set("representatives", [
              ...draft.representatives, { name: "", document_ids: [], active: true }])}>
              <Plus className="mr-1 h-4 w-4" />Add representative
            </Button>
          </div>
          {draft.representatives.map((item, index) => (
            <div key={item.representative_id ?? `new-${index}`} className="grid gap-2 rounded-md border p-3 md:grid-cols-4">
              <div className="space-y-1">
                <Label htmlFor={`person-name-${index}`}>Name</Label>
                <Input id={`person-name-${index}`} value={item.name} onChange={(event) => setPerson(index, { name: event.target.value })} />
              </div>
              <div className="space-y-1">
                <Label htmlFor={`person-designation-${index}`}>Designation</Label>
                <Input id={`person-designation-${index}`} value={item.designation ?? ""}
                  onChange={(event) => setPerson(index, { designation: event.target.value })} />
              </div>
              <div className="space-y-1">
                <Label htmlFor={`person-email-${index}`}>Email</Label>
                <Input id={`person-email-${index}`} type="email" value={item.email ?? ""}
                  onChange={(event) => setPerson(index, { email: event.target.value })} />
              </div>
              <div className="flex items-end justify-between gap-2">
                <select aria-label={`Status of representative ${index + 1}`} className={SELECT} value={item.active ? "active" : "inactive"}
                  onChange={(event) => setPerson(index, { active: event.target.value === "active" })}>
                  <option value="active">Active</option>
                  <option value="inactive">Inactive</option>
                </select>
                <Button type="button" variant="ghost" size="sm" aria-label={`Remove representative ${index + 1}`}
                  onClick={() => set("representatives", draft.representatives.filter((_, at) => at !== index))}>
                  <Trash2 className="h-4 w-4" />
                </Button>
              </div>
              <div className="space-y-1">
                <Label htmlFor={`person-from-${index}`}>Effective from</Label>
                <Input id={`person-from-${index}`} type="date" value={day(item.effective_from)}
                  onChange={(event) => setPerson(index, { effective_from: event.target.value })} />
              </div>
              <div className="space-y-1">
                <Label htmlFor={`person-to-${index}`}>Effective to</Label>
                <Input id={`person-to-${index}`} type="date" value={day(item.effective_to)}
                  onChange={(event) => setPerson(index, { effective_to: event.target.value })} />
              </div>
              <div className="space-y-1 md:col-span-2">
                <Label htmlFor={`person-authority-${index}`}>Authority, in the words of the delegation</Label>
                <Input id={`person-authority-${index}`} value={item.authority ?? ""}
                  onChange={(event) => setPerson(index, { authority: event.target.value })} />
              </div>
            </div>
          ))}
        </section>

        <div className="space-y-1">
          <Label htmlFor="party-reason">Reason for this entry (at least 10 characters)</Label>
          <Textarea id="party-reason" rows={2} placeholder="For example: as stated in the Contract Agreement"
            value={draft.reason} onChange={(event) => set("reason", event.target.value)} />
        </div>
        {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
        <DialogFooter>
          <Button variant="outline" onClick={onClose} disabled={busy}>Cancel</Button>
          <Button onClick={save} disabled={!ready || busy}>
            {busy && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}{party ? "Save changes" : "Register party"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
};

/** One question with a reason: merge a record, confirm a spelling, apply a reconciliation. */
const ReasonDialog: React.FC<{
  title: string;
  description: string;
  action: string;
  choices?: { label: string; options: { value: string; label: string }[] };
  /** Which letter the answer is for, when it is for one letter. */
  letters?: { value: string; label: string }[];
  /** The roles the chosen party is registered in; asked only when there is more than one. */
  capacities?: (choice: string) => { value: string; label: string }[];
  tick?: string;
  open: boolean;
  onClose: () => void;
  run: (values: { reason: string; choice: string; ticked: boolean; letter: string; capacity: string }) => Promise<unknown>;
  onDone: () => void;
}> = ({ title, description, action, choices, letters, capacities, tick, open, onClose, run, onDone }) => {
  const [letter, setLetter] = useState("");
  const [capacity, setCapacity] = useState("");
  const [reason, setReason] = useState("");
  const [choice, setChoice] = useState("");
  const [ticked, setTicked] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (open) {
      setReason("");
      setChoice(choices?.options[0]?.value ?? "");
      setLetter(letters?.[0]?.value ?? "");
      setCapacity("");
      setTicked(false);
      setError(null);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      await run({ reason: reason.trim(), choice, ticked, letter, capacity: roles.length > 1 ? capacity : "" });
      onDone();
      onClose();
    } catch (failure) {
      setError(requestErrorText(failure, "This could not be done", "party"));
    } finally {
      setBusy(false);
    }
  };

  const roles = capacities ? capacities(choice) : [];

  return (
    <Dialog open={open} onOpenChange={(next) => !next && !busy && onClose()}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>{description}</DialogDescription>
        </DialogHeader>
        {letters && letters.length > 0 && (
          <div className="space-y-1">
            <Label htmlFor="reason-letter">Letter</Label>
            <select id="reason-letter" className={SELECT} value={letter} onChange={(event) => setLetter(event.target.value)}>
              {letters.map((item) => <option key={item.value} value={item.value}>{item.label}</option>)}
            </select>
          </div>
        )}
        {choices && (
          <div className="space-y-1">
            <Label htmlFor="reason-choice">{choices.label}</Label>
            <select id="reason-choice" className={SELECT} value={choice}
              onChange={(event) => { setChoice(event.target.value); setCapacity(""); }}>
              {choices.options.map((item) => <option key={item.value} value={item.value}>{item.label}</option>)}
            </select>
          </div>
        )}
        {roles.length > 1 && (
          <div className="space-y-1">
            <Label htmlFor="reason-capacity">Capacity on this letter</Label>
            <select id="reason-capacity" className={SELECT} value={capacity} onChange={(event) => setCapacity(event.target.value)}>
              <option value="">As registered for the letter's date</option>
              {roles.map((item) => <option key={item.value} value={item.value}>{item.label}</option>)}
            </select>
            <p className="text-xs text-muted-foreground">
              This party is registered in more than one role. The choice applies to this letter only.
            </p>
          </div>
        )}
        {tick && (
          <label className="flex items-start gap-2 text-sm">
            <input type="checkbox" className="mt-1" checked={ticked} onChange={(event) => setTicked(event.target.checked)} />
            <span>{tick}</span>
          </label>
        )}
        <div className="space-y-1">
          <Label htmlFor="reason-text">Reason (at least 10 characters)</Label>
          <Textarea id="reason-text" rows={2} value={reason} onChange={(event) => setReason(event.target.value)} />
        </div>
        {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
        <DialogFooter>
          <Button variant="outline" onClick={onClose} disabled={busy}>Cancel</Button>
          <Button onClick={submit} disabled={busy || reason.trim().length < 10 || (choices ? !choice : false)}>
            {busy && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}{action}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
};

const confirmLetters = (group: SpellingGroup) =>
  (group.letters_sample ?? group.example_document_ids.map((id) => ({ document_id: id, letter_no: null, date: null })))
    .map((item) => ({ value: item.document_id, label: `${item.letter_no || "No letter number"}${item.date ? `, ${item.date}` : ""}` }));

const written = (group: SpellingGroup) =>
  group.as_written.map((item) => `${item.text || "(nothing written)"}${item.letters > 1 ? ` (${item.letters})` : ""}`).join("; ");

type Ask =
  | { kind: "merge"; party: ContractualParty }
  | { kind: "confirm"; group: SpellingGroup }
  | { kind: "apply" }
  | null;

export const ContractualPartiesSection: React.FC<{
  organizationId: string;
  projectId: string;
  /** Hides the buttons for an account that may not change the list. The server decides either way. */
  canManage?: boolean;
}> = ({ organizationId, projectId, canManage = true }) => {
  const [parties, setParties] = useState<ContractualParty[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [editing, setEditing] = useState<ContractualParty | null>(null);
  const [dialogOpen, setDialogOpen] = useState(false);
  const [preview, setPreview] = useState<ReconciliationPreview | null>(null);
  const [previewing, setPreviewing] = useState(false);
  const [ask, setAsk] = useState<Ask>(null);

  const load = useCallback(async () => {
    if (!organizationId || !projectId) return;
    setLoading(true);
    setError(null);
    try {
      setParties((await listContractualParties({ organization_id: organizationId, project_id: projectId })).items);
    } catch (failure) {
      setParties([]);
      setError(requestErrorText(failure, "The contractual parties could not be loaded", "project"));
    } finally {
      setLoading(false);
    }
  }, [organizationId, projectId]);

  useEffect(() => {
    setPreview(null);
    void load();
  }, [load]);

  if (!organizationId || !projectId) return null;
  const scope: ProjectRef = { organization_id: organizationId, project_id: projectId };

  const runPreview = async () => {
    setPreviewing(true);
    try {
      setPreview(await previewPartyReconciliation(scope));
    } catch (failure) {
      toast.error(requestErrorText(failure, "The preview could not be prepared", "project"));
    } finally {
      setPreviewing(false);
    }
  };
  const refresh = async () => {
    await load();
    if (preview) await runPreview();
  };

  const groupRows = (rows: SpellingGroup[], withAction: boolean) => (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>On the letter as</TableHead><TableHead>Written on the letters</TableHead><TableHead>Letters</TableHead>
          <TableHead>{withAction ? "Closest registered party" : "Party"}</TableHead>{withAction && <TableHead />}
        </TableRow>
      </TableHeader>
      <TableBody>
        {rows.map((group) => (
          <TableRow key={`${group.side}-${group.normalised}-${group.state}-${group.party_key ?? ""}`}>
            <TableCell className="capitalize">{group.side}</TableCell>
            <TableCell className="max-w-md text-sm">{written(group)}</TableCell>
            <TableCell>{group.letters}</TableCell>
            <TableCell className="text-sm">
              {group.party_key
                ? `${group.party_label} (${roleLabel(group.party_role)})`
                : group.candidates.length
                  ? group.candidates.map((item) => `${item.party_label} (${Math.round(item.score * 100)}%)`).join("; ")
                  : "None"}
              {group.state === "confirmed" && <Badge variant="outline" className="ml-2">Confirmed by a person</Badge>}
            </TableCell>
            {withAction && (
              <TableCell className="text-right">
                {canManage && parties.length > 0 && (
                  <Button size="sm" variant="outline" onClick={() => setAsk({ kind: "confirm", group })}>
                    {group.state === "matched" || group.state === "confirmed" ? "Set for a letter" : "Confirm party"}
                  </Button>
                )}
              </TableCell>
            )}
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );

  return (
    <Card data-testid="contractual-parties">
      <CardHeader className="flex flex-row items-start justify-between gap-4">
        <div>
          <CardTitle>Contractual Parties</CardTitle>
          <CardDescription>
            Who is the Employer, the Contractor, the Engineer and every other participant under the Contract of this project,
            and the names each is written under. Roles differ from project to project and are set here, never taken from a name.
          </CardDescription>
        </div>
        <div className="flex shrink-0 gap-2">
          <Button variant="outline" size="sm" onClick={() => void load()} disabled={loading} aria-label="Reload contractual parties">
            <RefreshCw className={`h-4 w-4 ${loading ? "animate-spin" : ""}`} />
          </Button>
          {canManage && (
            <Button size="sm" onClick={() => { setEditing(null); setDialogOpen(true); }}>
              <Plus className="mr-1 h-4 w-4" />Add party
            </Button>
          )}
        </div>
      </CardHeader>
      <CardContent className="space-y-6">
        {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
        {!error && !loading && parties.length === 0 && (
          <p className="text-sm text-muted-foreground">
            No contractual party is registered for this project yet. Until one is, the sender and recipient of its letters are
            not identified.
          </p>
        )}
        {parties.length > 0 && (
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Party</TableHead><TableHead>Contractual role</TableHead><TableHead>Other names</TableHead>
                <TableHead>Representatives</TableHead><TableHead>Status</TableHead><TableHead />
              </TableRow>
            </TableHeader>
            <TableBody>
              {parties.map((party) => (
                <TableRow key={party.party_key} data-testid={`contractual-party-${party.party_key}`}>
                  <TableCell>
                    <div className="font-medium">{party.party_label}</div>
                    <div className="text-xs text-muted-foreground">
                      {[party.short_name, party.abbreviation].filter(Boolean).join(" · ")}
                    </div>
                  </TableCell>
                  <TableCell>
                    <div>{roleLabel(party.party_role)}</div>
                    {(party.appointments ?? []).filter((item) => item.active !== false).map((item) => (
                      <div key={item.appointment_id} className="text-xs text-muted-foreground">
                        {roleLabel(item.role)}
                        {item.effective_from || item.effective_to ? `, ${day(item.effective_from) || "start"} to ${day(item.effective_to) || "open"}` : ""}
                      </div>
                    ))}
                  </TableCell>
                  <TableCell className="max-w-xs text-sm text-muted-foreground">
                    {(party.aliases ?? []).filter((alias) => alias !== party.party_label).join("; ")}
                  </TableCell>
                  <TableCell className="text-sm">
                    {(party.representatives ?? []).map((item) => (
                      <div key={item.representative_id}>{item.name}{item.designation ? `, ${item.designation}` : ""}</div>
                    ))}
                  </TableCell>
                  <TableCell>
                    <Badge variant={party.active ? "success" : "neutral"}>{party.active ? "Active" : "Inactive"}</Badge>
                    {party.review_state === "unreviewed" && <Badge variant="outline" className="ml-1">Role not reviewed</Badge>}
                  </TableCell>
                  <TableCell className="space-x-2 text-right">
                    {canManage && (
                      <>
                        <Button size="sm" variant="outline" onClick={() => { setEditing(party); setDialogOpen(true); }}>Edit</Button>
                        {parties.length > 1 && (
                          <Button size="sm" variant="ghost" onClick={() => setAsk({ kind: "merge", party })}>Merge into…</Button>
                        )}
                      </>
                    )}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}

        <section aria-label="Letters matched to parties" className="space-y-3 border-t pt-4">
          <div className="flex items-start justify-between gap-4">
            <div>
              <h3 className="text-sm font-semibold">Senders and recipients of this project&apos;s letters</h3>
              <p className="text-sm text-muted-foreground">
                The preview changes nothing. The text on each letter is always kept as written; the party is stored beside it.
              </p>
            </div>
            <Button variant="outline" size="sm" onClick={() => void runPreview()} disabled={previewing}>
              {previewing && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}Preview matching
            </Button>
          </div>
          {preview && (
            <div className="space-y-4" data-testid="party-reconciliation-preview">
              <p className="text-sm">
                {preview.letters} letters. Matched: {preview.sides_by_state.matched + preview.sides_by_state.confirmed}. Needing
                confirmation: {preview.sides_by_state.proposed}. Unresolved: {preview.sides_by_state.unresolved}. Letters that
                applying would update: {preview.letters_that_would_change}.
              </p>
              {preview.proposed_for_confirmation.length > 0 && (
                <div>
                  <h4 className="text-sm font-medium">Close spellings for a person to confirm</h4>
                  {groupRows(preview.proposed_for_confirmation, true)}
                </div>
              )}
              {preview.unresolved.length > 0 && (
                <div>
                  <h4 className="text-sm font-medium">Unresolved names</h4>
                  {groupRows(preview.unresolved, true)}
                </div>
              )}
              {preview.mappings.length > 0 && (
                <div>
                  <h4 className="text-sm font-medium">Proposed mappings</h4>
                  {groupRows(preview.mappings, true)}
                </div>
              )}
              {canManage && (
                <Button onClick={() => setAsk({ kind: "apply" })} disabled={preview.letters_that_would_change === 0}>
                  Apply to {preview.letters_that_would_change} letters
                </Button>
              )}
            </div>
          )}
        </section>
      </CardContent>

      <PartyDialog scope={scope} party={editing} open={dialogOpen} onClose={() => setDialogOpen(false)} onSaved={() => void refresh()} />
      <ReasonDialog
        open={ask?.kind === "merge"}
        title={ask?.kind === "merge" ? `Merge ${ask.party.party_label} into another party` : ""}
        description="Use this when two entries are the same party under two spellings. This entry's names become names of the party you choose, and this entry is kept only as history."
        action="Merge"
        choices={{ label: "The party it is", options: parties.filter((item) => ask?.kind === "merge" && item.party_key !== ask.party.party_key)
          .map((item) => ({ value: item.party_key, label: `${item.party_label} (${roleLabel(item.party_role)})` })) }}
        onClose={() => setAsk(null)}
        run={({ reason, choice }) => mergeContractualParty(scope, ask?.kind === "merge" ? ask.party.party_key : "", { into_party_key: choice, reason })}
        onDone={() => { toast.success("Entries merged"); void refresh(); }}
      />
      <ReasonDialog
        open={ask?.kind === "confirm"}
        title="Confirm who this is"
        description={ask?.kind === "confirm" ? `Written on ${ask.group.letters} letter(s) as ${ask.group.side}: ${written(ask.group)}` : ""}
        action="Confirm"
        choices={{ label: "The party", options: [
          ...(ask?.kind === "confirm" ? ask.group.candidates : []).map((item) => ({ value: item.party_key,
            label: `${item.party_label} (${ask?.kind === "confirm" && ask.group.party_key === item.party_key ? "as matched" : "closest"})` })),
          ...parties.filter((item) => !(ask?.kind === "confirm" && ask.group.candidates.some((candidate) => candidate.party_key === item.party_key)))
            .map((item) => ({ value: item.party_key, label: `${item.party_label} (${roleLabel(item.party_role)})` })),
        ] }}
        letters={ask?.kind === "confirm" ? confirmLetters(ask.group) : undefined}
        capacities={(choice) => {
          const party = parties.find((item) => item.party_key === choice);
          if (!party) return [];
          const held = new Set<string>([party.party_role,
            ...(party.appointments ?? []).filter((item) => item.active !== false).map((item) => item.role)]);
          held.delete("unidentified");
          return [...held].map((value) => ({ value, label: roleLabel(value as ContractualRole) }));
        }}
        tick={ask?.kind === "confirm" && ask.group.normalised && (ask.group.state === "proposed" || ask.group.state === "unresolved")
          ? "Also save this spelling as a name of the party, so every letter written this way resolves to it. Leave this off when the name belongs to one letter only, such as a member company of a joint venture."
          : undefined}
        onClose={() => setAsk(null)}
        run={({ reason, choice, ticked, letter, capacity }) => confirmDocumentParty(
          scope, letter || (ask?.kind === "confirm" ? ask.group.example_document_ids[0] : ""), {
            side: ask?.kind === "confirm" ? ask.group.side : "sender", party_key: choice, save_as_alias: ticked, reason,
            capacity: (capacity || null) as ContractualRole | null })}
        onDone={() => { toast.success("Confirmed"); void refresh(); }}
      />
      <ReasonDialog
        open={ask?.kind === "apply"}
        title="Apply the previewed matching"
        description={`Writes the resolved party beside the sender and recipient of ${preview?.letters_that_would_change ?? 0} letters. The text on the letters is not changed. If anything changed since the preview, nothing is written and you are asked to preview again.`}
        action="Apply"
        onClose={() => setAsk(null)}
        run={({ reason }) => applyPartyReconciliation(scope, { fingerprint: preview?.fingerprint ?? "", reason })}
        onDone={() => { toast.success("Matching applied"); void refresh(); }}
      />
    </Card>
  );
};

export default ContractualPartiesSection;

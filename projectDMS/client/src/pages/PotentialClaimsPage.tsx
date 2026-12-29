import React, { useCallback, useEffect, useState } from "react";
import { ClipboardList, Info, Loader2, PlusCircle, RefreshCw } from "lucide-react";
import { Link } from "react-router-dom";
import { StepDialog } from "@/components/event-register/StepDialog";
import { NOTE, REASON, type Field, type Step } from "@/components/event-register/steps";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { requestErrorText } from "@/services/active-scope";
import {
  changePotentialClaim,
  createPotentialClaim,
  linkSubmittedClaim,
  listPotentialClaims,
  reviewPotentialClaim,
  withdrawPotentialClaim,
  type Exposure,
  type PotentialClaim,
  type PotentialClaimInput,
  type PotentialClaimList,
} from "@/services/event-register-api";

/**
 * The Potential Claims Register: assessments this organisation prepares for
 * the party it represents on the project.
 *
 * It is that party's own working paper. It is read under the claims
 * permission, appears in no shared reading, export or search of the event
 * register, and is not a submitted, determined, settled or adjudicated claim.
 * An entry has no field for an outcome: exposure is recorded as the author's
 * assessment, and a review is by a different person from the author.
 */

const PERSPECTIVE: Record<PotentialClaim["perspective"], string> = {
  contractor_claim: "Contractor's potential claim",
  employer_counterclaim: "Employer's potential counterclaim",
};
const REVIEW: Record<string, string> = { unreviewed: "Not reviewed", reviewed: "Reviewed by a second person", verified: "Reviewed by a second person" };

const lines = (value: string) => value.split("\n").map((item) => item.trim()).filter(Boolean);
const status = (error: unknown) => (error as { response?: { status?: number } })?.response?.status;
const switchedOff = (error: unknown) => status(error) === 404 && /not switched on/i.test(requestErrorText(error, ""));
const exposure = (items: Exposure[]) => items.map((item) => `${item.value} ${item.unit}${item.note ? ` (${item.note})` : ""}`).join("; ");
/** "45 days" or "1250000 INR": a number, then its unit. Anything else is left for the server to refuse. */
const quantity = (value: string) => {
  const match = /^\s*([0-9]+(?:\.[0-9]+)?)\s+(\S.*)$/.exec(value);
  return match ? [{ value: Number(match[1]), unit: match[2].trim() }] : [];
};

const ASSESSMENT: Field[] = [
  { name: "events", label: "Event IDs it rests on (one per line)", kind: "textarea", optional: true },
  { name: "time", label: "Potential time exposure, as a number and its unit (for example: 45 days)", optional: true },
  { name: "cost", label: "Potential cost exposure, as a number and its unit (for example: 1250000 INR)", optional: true },
  { name: "gaps", label: "Gaps in the evidence (one per line)", kind: "textarea", optional: true },
  { name: "actions", label: "Recommended actions (one per line)", kind: "textarea", optional: true },
];
const assessment = (values: Record<string, string>): PotentialClaimInput => ({
  ...(values.events.trim() ? { event_references: lines(values.events) } : {}),
  ...(values.time.trim() ? { potential_time_exposure: quantity(values.time) } : {}),
  ...(values.cost.trim() ? { potential_cost_exposure: quantity(values.cost) } : {}),
  ...(values.gaps.trim() ? { evidence_gaps: lines(values.gaps) } : {}),
  ...(values.actions.trim() ? { recommended_actions: lines(values.actions) } : {}),
});

const PotentialClaimsPage: React.FC = () => {
  const [off, setOff] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [list, setList] = useState<PotentialClaimList | null>(null);
  const [earlier, setEarlier] = useState(false);
  const [step, setStep] = useState<Step | null>(null);

  const refresh = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setList(await listPotentialClaims(earlier));
      setOff(false);
    } catch (err) {
      if (switchedOff(err)) setOff(true);
      else setError(requestErrorText(err, "The Potential Claims Register could not be loaded.", "potential claim"));
    } finally {
      setLoading(false);
    }
  }, [earlier]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const create: Step = {
    title: "Prepare a potential claim",
    description: "An assessment for the party this organisation represents. Its perspective follows the project's record of the represented party and cannot be typed in. It is not a submitted claim.",
    confirm: "Save assessment", done: "Assessment saved. It needs review by a second person.",
    fields: [{ name: "title", label: "Title" }, ...ASSESSMENT],
    run: (values) => createPotentialClaim({ title: values.title.trim(), ...assessment(values) }),
  };

  const steps = (item: PotentialClaim): { label: string; step: Step }[] => {
    if (!item.prepared_under_current_record) return [];
    const id = item.potential_claim_uuid;
    const out: { label: string; step: Step }[] = [];
    if (item.review_state === "unreviewed") {
      out.push({ label: "Review", step: {
        title: "Review this assessment",
        description: "By a different person from the author. A review records that the assessment was read against its sources; it decides nothing.",
        confirm: "Record review", done: "Review recorded.", fields: [NOTE],
        run: (values) => reviewPotentialClaim(id, values.note.trim() || null),
      } });
    }
    out.push({ label: "Change", step: {
      title: "Change this assessment",
      description: "What you fill in replaces the earlier entry for that field; the earlier assessment is kept in the history. A change returns it to not reviewed.",
      confirm: "Save change", done: "Change saved. It needs review again.",
      fields: [{ name: "title", label: "Title", initial: item.title }, ...ASSESSMENT, REASON],
      run: (values) => changePotentialClaim(id, {
        reason: values.reason.trim(),
        ...(values.title.trim() !== item.title ? { title: values.title.trim() } : {}),
        ...assessment(values),
      }),
    } });
    if (!item.linked_claim_id) {
      out.push({ label: "Point to the submitted claim", step: {
        title: "Point to the claim that was submitted",
        description: "For when a claim has actually been submitted and registered. The claim itself is not changed, and this entry stays an assessment.",
        confirm: "Save", done: "Submitted claim recorded.",
        fields: [{ name: "claim_id", label: "Identifier of the submitted claim" }, REASON],
        run: (values) => linkSubmittedClaim(id, values.claim_id.trim(), values.reason.trim()),
      } });
    }
    out.push({ label: "Withdraw", step: {
      title: "Withdraw this assessment",
      description: "It leaves the register and is kept with its history.",
      confirm: "Withdraw", done: "Assessment withdrawn.", fields: [REASON],
      run: (values) => withdrawPotentialClaim(id, values.reason.trim()),
    } });
    return out;
  };

  const heading = (
    <div className="flex items-center gap-2">
      <ClipboardList className="h-6 w-6 shrink-0 text-blue-600" aria-hidden="true" />
      <div>
        <h1 className="text-xl font-bold sm:text-2xl">Potential Claims Register</h1>
        <p className="text-sm text-muted-foreground">
          Assessments prepared for the party this organisation represents on the project.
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

  return (
    <div className="container mx-auto space-y-6 p-4 sm:p-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        {heading}
        <div className="flex flex-wrap gap-2">
          <Button type="button" variant="outline" onClick={() => void refresh()} disabled={loading}>
            {loading ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <RefreshCw className="mr-2 h-4 w-4" />} Refresh
          </Button>
          {list?.represented_party_recorded && (
            <Button type="button" onClick={() => setStep(create)}><PlusCircle className="mr-2 h-4 w-4" /> Prepare a potential claim</Button>
          )}
        </div>
      </div>

      <div role="note" className="flex items-start gap-2 rounded-md border border-blue-200 bg-blue-50 p-3 text-sm text-blue-900">
        <Info className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
        <span>
          These are that party's own working papers: they appear in no shared chronology, export or search, and are not
          submitted, determined, settled or adjudicated claims.{" "}
          <Link className="underline" to="/event-register">Event register</Link>
        </span>
      </div>

      <Card>
        <CardHeader className="flex-col items-stretch justify-start space-y-3">
          <CardTitle className="text-base">Register</CardTitle>
          {list?.represented_party_recorded && (
            <p role="status" data-testid="register-notice" className="text-sm text-muted-foreground">
              Prepared for the <span className="font-medium text-foreground">{list.represented_party}</span>. {list.notice}
            </p>
          )}
          {list?.represented_party_recorded && (list.prepared_under_an_earlier_record ?? 0) > 0 && (
            <label className="flex items-center gap-2 text-sm">
              <input type="checkbox" checked={earlier} onChange={(event) => setEarlier(event.target.checked)} />
              Also show {list.prepared_under_an_earlier_record} prepared while the organisation represented a different party (read only)
            </label>
          )}
        </CardHeader>
        <CardContent>
      {error && <p role="alert" className="pb-3 text-sm text-destructive">{error}</p>}

      {loading && !list ? (
        <p className="py-10 text-center text-sm text-muted-foreground">
          <span className="inline-flex items-center gap-2"><Loader2 className="h-4 w-4 animate-spin" /> Loading register…</span>
        </p>
      ) : list && !list.represented_party_recorded ? (
        <p role="status" className="py-10 text-center text-sm text-muted-foreground">
          The project does not yet record which party this organisation represents. An administrator records that on the
          project; until then no potential claim can be prepared or read.
        </p>
      ) : list ? (
        <>
          {list.items.length === 0 ? (
            <p className="py-10 text-center text-sm text-muted-foreground">No potential claim has been prepared yet.</p>
          ) : (
            <ul className="space-y-3">
              {list.items.map((item) => (
                <li key={item.potential_claim_uuid} data-testid={`potential-${item.potential_claim_uuid}`} className="rounded-md border p-3 text-sm">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-medium">{item.title}</span>
                    <Badge variant="neutral">{PERSPECTIVE[item.perspective] ?? item.perspective}</Badge>
                    <Badge variant={item.review_state === "unreviewed" ? "outline" : "neutral"}>{REVIEW[item.review_state] ?? item.review_state}</Badge>
                    {!item.prepared_under_current_record && <Badge variant="outline">Prepared for a different represented party</Badge>}
                    {item.linked_claim_id && <Badge variant="outline">Submitted as claim {item.linked_claim_id}</Badge>}
                  </div>
                  <p className="mt-1 text-muted-foreground">{item.what_this_is}</p>
                  <dl className="mt-2 grid gap-x-6 gap-y-1 sm:grid-cols-2">
                    <div><dt className="font-medium">Events it rests on</dt><dd>{item.event_uuids.length || "None named"}</dd></div>
                    <div><dt className="font-medium">Supporting and contrary entries</dt>
                      <dd>{item.supporting_development_ids.length} supporting, {item.contrary_development_ids.length} contrary</dd></div>
                    <div><dt className="font-medium">Potential time exposure, as assessed</dt><dd>{exposure(item.potential_time_exposure) || "Not assessed"}</dd></div>
                    <div><dt className="font-medium">Potential cost exposure, as assessed</dt><dd>{exposure(item.potential_cost_exposure) || "Not assessed"}</dd></div>
                  </dl>
                  {item.evidence_gaps.length > 0 && (
                    <div className="mt-2"><span className="font-medium">Gaps in the evidence</span>
                      <ul className="list-disc pl-5">{item.evidence_gaps.map((gap) => <li key={gap}>{gap}</li>)}</ul></div>
                  )}
                  {item.recommended_actions.length > 0 && (
                    <div className="mt-2"><span className="font-medium">Recommended actions</span>
                      <ul className="list-disc pl-5">{item.recommended_actions.map((action) => <li key={action}>{action}</li>)}</ul></div>
                  )}
                  <div className="mt-2 flex flex-wrap gap-2">
                    {steps(item).map((entry) => (
                      <Button key={entry.label} size="sm" variant="outline" className="h-auto min-h-9 max-w-full whitespace-normal text-left" onClick={() => setStep(entry.step)}>{entry.label}</Button>
                    ))}
                  </div>
                </li>
              ))}
            </ul>
          )}
        </>
      ) : null}
        </CardContent>
      </Card>

      <StepDialog step={step} onClose={() => setStep(null)} onDone={() => void refresh()} />
    </div>
  );
};

export default PotentialClaimsPage;

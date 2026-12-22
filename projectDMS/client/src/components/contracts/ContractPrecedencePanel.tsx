import React, { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Button } from "@/components/ui/button";
import Badge from "@/components/ui/badge";
import { toast } from "sonner";
import { Loader2 } from "lucide-react";
import {
  confirmPrecedence,
  decidePrecedenceChange,
  getPrecedenceOverview,
  linkPrecedenceDocuments,
  listContractUploads,
  proposePrecedenceChange,
  unlinkPrecedenceDocument,
  updateContractAgreementVerification,
  withdrawPrecedenceChange,
  type ContractUpload,
  type PrecedenceOrder,
  type PrecedenceOverview,
} from "@/services/contracts-api";
import { extractErrorMessage } from "@/lib/error-logger";
import { entriesToText, rulesToText, textToEntries, textToRules } from "./contract-structure-format";
import {
  AGREEMENT_STATUS,
  EFFECT_ON_ORDER,
  historyEventLabel,
  orderDifference,
  whenText,
} from "./contract-precedence-format";

const MIN_REASON = 10;
const MIN_JUSTIFICATION = 20;

type Effect = "none" | "changes_order" | "not_assessed";

const OrderList: React.FC<{ order: PrecedenceOrder | null | undefined; label: string }> = ({ order, label }) => (
  <ol aria-label={label} className="space-y-0.5">
    {(order?.entries ?? []).map((entry, index) => (
      <li key={`${entry.label}-${index}`} className="flex gap-2">
        <span className="w-6 shrink-0 text-right text-muted-foreground">{index + 1}.</span>
        <span className="w-10 shrink-0 font-mono">{entry.label}</span>
        <span>{entry.name}</span>
      </li>
    ))}
  </ol>
);

const field = "w-full rounded-md border px-3 py-2 text-sm";

/**
 * The selected project's order of priority between its contract documents:
 * confirm it, propose and review a change, link supporting documents, record
 * where verification of the executed Contract Agreement stands, and read the
 * history. Acts on the project selected in the top bar.
 */
const ContractPrecedencePanel: React.FC = () => {
  const [view, setView] = useState<PrecedenceOverview | null>(null);
  const [documents, setDocuments] = useState<ContractUpload[]>([]);
  const [loading, setLoading] = useState(true);
  const [failed, setFailed] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  const [confirmReason, setConfirmReason] = useState("");
  const [decisionReason, setDecisionReason] = useState("");
  const [proposing, setProposing] = useState(false);
  const [draft, setDraft] = useState({
    source: "", entries: "", rules: "", discrepancy: "", reference: "", justification: "", documents: [] as string[],
  });
  const [linkDocument, setLinkDocument] = useState("");
  const [linkNote, setLinkNote] = useState("");
  const [agreementDocument, setAgreementDocument] = useState("");
  const [agreementStatement, setAgreementStatement] = useState("");
  const [agreementEffect, setAgreementEffect] = useState<Effect>("not_assessed");
  const [agreementReason, setAgreementReason] = useState("");
  const [openHistory, setOpenHistory] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [overview, uploads] = await Promise.all([
        getPrecedenceOverview(),
        listContractUploads({ limit: 200 }).catch(() => [] as ContractUpload[]),
      ]);
      setView(overview);
      setDocuments(uploads);
      setFailed(null);
    } catch (err) {
      setFailed(extractErrorMessage(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const run = async (key: string, done: string, action: () => Promise<unknown>) => {
    setBusy(key);
    try {
      await action();
      toast.success(done);
      await load();
      return true;
    } catch (err) {
      toast.error("Not done", { description: extractErrorMessage(err) });
      return false;
    } finally {
      setBusy(null);
    }
  };

  if (loading && !view) {
    return (
      <div className="flex items-center gap-2 text-sm text-muted-foreground">
        <Loader2 className="h-4 w-4 animate-spin" /> Loading the order of priority…
      </div>
    );
  }
  if (failed || !view) {
    return <p className="text-sm text-red-700">The order of priority could not be loaded: {failed}</p>;
  }

  const { profile, pending_change: pending, agreement, history } = view;
  const linked = profile?.supporting_documents ?? [];
  const documentName = (id: string) => documents.find((d) => d.document_id === id)?.filename || id;

  const startProposal = () => {
    setDraft({
      source: profile?.source_reference ?? "",
      entries: entriesToText(profile),
      rules: rulesToText(profile),
      discrepancy: profile?.discrepancy_rule ?? "",
      reference: "",
      justification: "",
      documents: [],
    });
    setProposing(true);
  };

  const proposalReady =
    draft.source.trim().length >= 3 &&
    textToEntries(draft.entries).length > 0 &&
    draft.reference.trim().length >= 5 &&
    draft.justification.trim().length >= MIN_JUSTIFICATION;

  const onPropose = async () => {
    const ok = await run("propose", "Change proposed. It takes effect only when it is approved.", () =>
      proposePrecedenceChange({
        contract_id: profile?.contract_id ?? "primary",
        source_reference: draft.source.trim(),
        entries: textToEntries(draft.entries),
        discrepancy_rule: draft.discrepancy.trim(),
        discipline_rules: textToRules(draft.rules),
        contractual_reference: draft.reference.trim(),
        justification: draft.justification.trim(),
        supporting_document_ids: draft.documents,
      }),
    );
    if (ok) setProposing(false);
  };

  const agreementAction = (action: "link_document" | "verify_reviewed" | "confirm_provisions" | "withdraw", done: string) =>
    run(`agreement-${action}`, done, async () => {
      const result = await updateContractAgreementVerification({
        contract_id: profile?.contract_id ?? "primary",
        action,
        document_id: agreementDocument || undefined,
        statement: agreementStatement.trim(),
        effect_on_order: agreementEffect,
        reason: agreementReason.trim(),
      });
      if (result.next_step) toast.message(result.next_step);
      setAgreementStatement("");
      setAgreementReason("");
    });

  const reasonOk = (text: string) => text.trim().length >= MIN_REASON;
  const difference = pending ? orderDifference(profile, pending.proposed) : [];

  return (
    <div className="space-y-6 text-sm">
      {/* The order in force */}
      <section aria-label="Order of priority" className="space-y-2">
        <p className="flex flex-wrap items-center gap-2 font-medium">
          Order of priority between the contract documents
          {!profile ? (
            <Badge variant="warning">Not recorded</Badge>
          ) : profile.confirmed ? (
            <Badge variant="success">In force, revision {profile.revision ?? 1}</Badge>
          ) : (
            <Badge variant="warning">Recorded, not confirmed</Badge>
          )}
        </p>
        {profile ? (
          <>
            <p className="text-muted-foreground">
              As stated in {profile.source_reference}, highest first.
              {profile.confirmed && profile.confirmed_at
                ? ` Confirmed by ${profile.confirmed_by_name || "a reviewer"} on ${whenText(profile.confirmed_at)}.`
                : " Search and the drafting benches do not apply an order until it is confirmed."}
            </p>
            <OrderList order={profile} label="Order of priority in force" />
            {profile.discrepancy_rule ? (
              <p className="text-muted-foreground">Rule for a discrepancy: {profile.discrepancy_rule}</p>
            ) : null}
            {view.can_review ? (
              <div className="space-y-2 rounded-md border p-3">
                <p>
                  {profile.confirmed
                    ? "Confirm again after reading a new document, to record that the order still stands."
                    : "Confirm this order to put it in force for search, Letter Bench, Claim Bench and Arbitration Bench."}{" "}
                  This does not record anything about the executed Contract Agreement.
                </p>
                <textarea
                  aria-label="Reason for confirming the order"
                  className={field}
                  placeholder="Reason, for example: checked against GCC Sub-Clause 1.5 on PDF page 13"
                  value={confirmReason}
                  onChange={(event) => setConfirmReason(event.target.value)}
                />
                <Button
                  size="sm"
                  disabled={!reasonOk(confirmReason) || busy !== null}
                  onClick={async () => {
                    const ok = await run("confirm", "Order of priority confirmed", () =>
                      confirmPrecedence({
                        contract_id: profile.contract_id,
                        expected_revision: profile.revision ?? 1,
                        reason: confirmReason.trim(),
                      }),
                    );
                    if (ok) setConfirmReason("");
                  }}
                >
                  {profile.confirmed ? "Confirm again" : "Confirm this order"}
                </Button>
              </div>
            ) : null}
          </>
        ) : (
          <p className="text-muted-foreground">
            No order is recorded for this project. Propose one below; it comes into force when a reviewer approves it.
          </p>
        )}
      </section>

      {/* A change under review */}
      <section aria-label="Change to the order" className="space-y-2">
        <p className="font-medium">Change to the order</p>
        {pending ? (
          <div className="space-y-2 rounded-md border border-amber-300 bg-amber-50 p-3">
            <p>
              <Badge variant="warning">Awaiting review</Badge> Proposed by {pending.proposed_by_name || "a user"} on{" "}
              {whenText(pending.proposed_at)}. The order above stays in force until this is approved.
            </p>
            <p>
              <span className="font-medium">Contractual reference:</span> {pending.contractual_reference}
            </p>
            <p>
              <span className="font-medium">Justification:</span> {pending.justification}
            </p>
            <p className="font-medium">Proposed order ({pending.proposed.source_reference})</p>
            <OrderList order={pending.proposed} label="Proposed order of priority" />
            {difference.length ? (
              <ul aria-label="What changes" className="list-disc pl-5">
                {difference.map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </ul>
            ) : null}
            {pending.supporting_documents.length ? (
              <p>Supporting documents: {pending.supporting_documents.map((d) => d.name).join("; ")}</p>
            ) : (
              <p className="text-muted-foreground">No supporting document is linked to this proposal.</p>
            )}
            {pending.approver_hint ? <p className="text-muted-foreground">{pending.approver_hint}</p> : null}
            {pending.can_decide || pending.can_withdraw ? (
              <textarea
              aria-label="Reason for the decision"
              className={field}
              placeholder="Reason for approving, rejecting or withdrawing"
              value={decisionReason}
              onChange={(event) => setDecisionReason(event.target.value)}
            />
            ) : null}
            <div className="flex flex-wrap gap-2">
              {pending.can_decide ? (
                <>
                  <Button
                    size="sm"
                    disabled={!reasonOk(decisionReason) || busy !== null}
                    onClick={async () => {
                      const ok = await run("approve", "Change approved. The new order is in force.", () =>
                        decidePrecedenceChange(pending.change_id, { approve: true, reason: decisionReason.trim() }),
                      );
                      if (ok) setDecisionReason("");
                    }}
                  >
                    Approve and put in force
                  </Button>
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={!reasonOk(decisionReason) || busy !== null}
                    onClick={async () => {
                      const ok = await run("reject", "Change rejected. The order in force is unchanged.", () =>
                        decidePrecedenceChange(pending.change_id, { approve: false, reason: decisionReason.trim() }),
                      );
                      if (ok) setDecisionReason("");
                    }}
                  >
                    Reject
                  </Button>
                </>
              ) : null}
              {pending.can_withdraw ? (
              <Button
                size="sm"
                variant="outline"
                disabled={!reasonOk(decisionReason) || busy !== null}
                onClick={async () => {
                  const ok = await run("withdraw", "Proposal withdrawn", () =>
                    withdrawPrecedenceChange(pending.change_id, decisionReason.trim()),
                  );
                  if (ok) setDecisionReason("");
                }}
              >
                Withdraw
              </Button>
              ) : null}
            </div>
          </div>
        ) : proposing ? (
          <div className="space-y-2 rounded-md border p-3">
            <p className="text-muted-foreground">
              Enter the order exactly as the contract states it, highest first, one document per line: marker |
              document name | classes. Nothing changes until a reviewer approves the proposal.
            </p>
            <input
              aria-label="Where the changed order is stated"
              className={field}
              placeholder="Where the order is stated, for example: Contract Agreement, Article 3"
              value={draft.source}
              onChange={(event) => setDraft({ ...draft, source: event.target.value })}
            />
            <textarea
              aria-label="Proposed order, one document per line"
              className={`${field} min-h-[9rem] font-mono text-xs`}
              value={draft.entries}
              onChange={(event) => setDraft({ ...draft, entries: event.target.value })}
            />
            <textarea
              aria-label="Which part of the Special Conditions each kind of work reads"
              className={`${field} min-h-[4rem] font-mono text-xs`}
              placeholder={"civil | 1 | Civil works"}
              value={draft.rules}
              onChange={(event) => setDraft({ ...draft, rules: event.target.value })}
            />
            <input
              aria-label="The contract's rule for a discrepancy"
              className={field}
              placeholder="The contract's rule for a discrepancy, in its own words"
              value={draft.discrepancy}
              onChange={(event) => setDraft({ ...draft, discrepancy: event.target.value })}
            />
            <input
              aria-label="Contractual reference for the change"
              className={field}
              placeholder="Contractual reference: the agreement, amendment or clause that requires the change"
              value={draft.reference}
              onChange={(event) => setDraft({ ...draft, reference: event.target.value })}
            />
            <textarea
              aria-label="Justification for the change"
              className={field}
              placeholder="Justification: why the order has to change (at least 20 characters)"
              value={draft.justification}
              onChange={(event) => setDraft({ ...draft, justification: event.target.value })}
            />
            <fieldset className="space-y-1">
              <legend className="font-medium">Supporting documents held for this project</legend>
              {documents.length ? (
                documents.map((document) => (
                  <label key={document.document_id} className="flex items-center gap-2">
                    <input
                      type="checkbox"
                      className="h-4 w-4"
                      checked={draft.documents.includes(document.document_id)}
                      onChange={(event) =>
                        setDraft({
                          ...draft,
                          documents: event.target.checked
                            ? [...draft.documents, document.document_id]
                            : draft.documents.filter((id) => id !== document.document_id),
                        })
                      }
                    />
                    {document.filename || document.document_id}
                  </label>
                ))
              ) : (
                <p className="text-muted-foreground">No contract document is uploaded for this project yet.</p>
              )}
              <Link className="text-blue-700 underline" to="/contracts/upload">
                Upload a contract document
              </Link>
            </fieldset>
            <div className="flex gap-2">
              <Button size="sm" disabled={!proposalReady || busy !== null} onClick={onPropose}>
                Submit for review
              </Button>
              <Button size="sm" variant="outline" onClick={() => setProposing(false)}>
                Cancel
              </Button>
            </div>
          </div>
        ) : view.can_propose ? (
          <div className="space-y-1">
            <p className="text-muted-foreground">
              Where the executed Contract Agreement or a later amendment requires a different order, propose it here
              with its contractual reference. It takes effect only after review and approval.
            </p>
            <Button size="sm" variant="outline" onClick={startProposal}>
              {profile ? "Propose a change" : "Propose the order"}
            </Button>
          </div>
        ) : (
          <p className="text-muted-foreground">
            A change to the order can be proposed by a Super Admin, ContraClaim Staff, an Organisation Admin or a
            Project Admin of this project.
          </p>
        )}
      </section>

      {/* Supporting documents */}
      {profile ? (
        <section aria-label="Supporting documents" className="space-y-2">
          <p className="font-medium">Supporting contractual documents</p>
          {linked.length ? (
            <ul className="space-y-1">
              {linked.map((document) => (
                <li key={document.document_id} className="flex flex-wrap items-center gap-2">
                  <span className="font-medium">{document.name}</span>
                  <span className="text-muted-foreground">
                    {document.note} ({document.linked_by_name || "linked"}, {whenText(document.linked_at)})
                  </span>
                  {view.can_review ? (
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={!reasonOk(linkNote) || busy !== null}
                      title="Enter the reason in the note box first"
                      onClick={() =>
                        run("unlink", "Link removed; the history keeps it", () =>
                          unlinkPrecedenceDocument({
                            contract_id: profile.contract_id,
                            document_id: document.document_id,
                            reason: linkNote.trim(),
                          }),
                        )
                      }
                    >
                      Remove link
                    </Button>
                  ) : null}
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-muted-foreground">No document is linked to this order yet.</p>
          )}
          {view.can_manage ? (
            <div className="flex flex-wrap items-center gap-2">
              <select
                aria-label="Document to link"
                className="h-9 rounded-md border px-2"
                value={linkDocument}
                onChange={(event) => setLinkDocument(event.target.value)}
              >
                <option value="">Choose an uploaded document</option>
                {documents
                  .filter((document) => !linked.some((l) => l.document_id === document.document_id))
                  .map((document) => (
                    <option key={document.document_id} value={document.document_id}>
                      {document.filename || document.document_id}
                    </option>
                  ))}
              </select>
              <input
                aria-label="What the document shows"
                className="h-9 min-w-[16rem] flex-1 rounded-md border px-3"
                placeholder="What the document shows (or the reason for removing a link)"
                value={linkNote}
                onChange={(event) => setLinkNote(event.target.value)}
              />
              <Button
                size="sm"
                disabled={!linkDocument || !reasonOk(linkNote) || busy !== null}
                onClick={async () => {
                  const ok = await run("link", "Document linked", () =>
                    linkPrecedenceDocuments({
                      contract_id: profile.contract_id,
                      document_ids: [linkDocument],
                      note: linkNote.trim(),
                    }),
                  );
                  if (ok) {
                    setLinkDocument("");
                    setLinkNote("");
                  }
                }}
              >
                Link document
              </Button>
              <Link className="text-blue-700 underline" to="/contracts/upload">
                Upload a contract document
              </Link>
            </div>
          ) : null}
        </section>
      ) : null}

      {/* Executed Contract Agreement: its own record */}
      <section aria-label="Executed Contract Agreement" className="space-y-2">
        <p className="flex flex-wrap items-center gap-2 font-medium">
          Executed Contract Agreement
          <Badge variant={agreement.verified ? "success" : "warning"}>{AGREEMENT_STATUS[agreement.status]}</Badge>
        </p>
        <p className="text-muted-foreground">
          Recorded separately from the order of priority. The order above applies whether or not the agreement is
          verified, and confirming the order never marks the agreement as verified.
        </p>
        {agreement.document ? <p>Linked document: {agreement.document.name}</p> : null}
        {agreement.verified ? (
          <p>
            Verified by {agreement.verified_by_name || "a reviewer"} on {whenText(agreement.verified_at)} (
            {agreement.basis === "express_confirmation"
              ? "provisions expressly confirmed"
              : "uploaded document reviewed"}
            ). {agreement.statement} Effect on the order: {EFFECT_ON_ORDER[agreement.effect_on_order ?? "not_assessed"]}.
          </p>
        ) : null}
        {view.can_manage ? (
          <div className="space-y-2 rounded-md border p-3">
            <select
              aria-label="Uploaded Contract Agreement"
              className="h-9 w-full rounded-md border px-2"
              value={agreementDocument}
              onChange={(event) => setAgreementDocument(event.target.value)}
            >
              <option value="">
                {agreement.document ? `Keep ${agreement.document.name}` : "Choose the uploaded Contract Agreement"}
              </option>
              {documents.map((document) => (
                <option key={document.document_id} value={document.document_id}>
                  {documentName(document.document_id)}
                </option>
              ))}
            </select>
            {view.can_review ? (
              <>
                <textarea
                  aria-label="What was reviewed or confirmed"
                  className={field}
                  placeholder="What was reviewed and found, or the provisions you are confirming (at least 20 characters)"
                  value={agreementStatement}
                  onChange={(event) => setAgreementStatement(event.target.value)}
                />
                <select
                  aria-label="Effect of the agreement on the order of priority"
                  className="h-9 w-full rounded-md border px-2"
                  value={agreementEffect}
                  onChange={(event) => setAgreementEffect(event.target.value as Effect)}
                >
                  <option value="not_assessed">Does the agreement change the order of priority?</option>
                  <option value="none">No, it leaves the order as it is</option>
                  <option value="changes_order">Yes, it changes the order (a change must then be proposed)</option>
                </select>
              </>
            ) : null}
            <input
              aria-label="Reason for this step"
              className="h-9 w-full rounded-md border px-3"
              placeholder="Reason for this step"
              value={agreementReason}
              onChange={(event) => setAgreementReason(event.target.value)}
            />
            <div className="flex flex-wrap gap-2">
              <Button
                size="sm"
                variant="outline"
                disabled={!agreementDocument || !reasonOk(agreementReason) || agreement.verified || busy !== null}
                onClick={() => agreementAction("link_document", "Contract Agreement linked. It is not yet verified.")}
              >
                Link uploaded agreement
              </Button>
              {view.can_review ? (
                <>
                  <Button
                    size="sm"
                    disabled={
                      !(agreementDocument || agreement.document) ||
                      agreementStatement.trim().length < MIN_JUSTIFICATION ||
                      agreementEffect === "not_assessed" ||
                      !reasonOk(agreementReason) ||
                      busy !== null
                    }
                    onClick={() => agreementAction("verify_reviewed", "Contract Agreement marked as verified")}
                  >
                    Mark verified after review
                  </Button>
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={
                      agreementStatement.trim().length < MIN_JUSTIFICATION ||
                      agreementEffect === "not_assessed" ||
                      !reasonOk(agreementReason) ||
                      busy !== null
                    }
                    onClick={() => agreementAction("confirm_provisions", "Provisions confirmed and recorded")}
                  >
                    Confirm provisions without the document
                  </Button>
                  {agreement.verified ? (
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={!reasonOk(agreementReason) || busy !== null}
                      onClick={() => agreementAction("withdraw", "Verification withdrawn")}
                    >
                      Withdraw verification
                    </Button>
                  ) : null}
                </>
              ) : null}
            </div>
          </div>
        ) : null}
      </section>

      {/* History */}
      <section aria-label="History" className="space-y-2">
        <p className="font-medium">Revision history and audit trail</p>
        {history.length ? (
          <table className="w-full text-left">
            <thead className="text-muted-foreground">
              <tr>
                <th className="py-1 pr-3 font-normal">When</th>
                <th className="py-1 pr-3 font-normal">Step</th>
                <th className="py-1 pr-3 font-normal">By</th>
                <th className="py-1 font-normal">Reason</th>
              </tr>
            </thead>
            <tbody>
              {history.map((row) => (
                <React.Fragment key={row.history_id}>
                  <tr className="border-t align-top">
                    <td className="py-1 pr-3 whitespace-nowrap">{whenText(row.at)}</td>
                    <td className="py-1 pr-3">
                      <button
                        type="button"
                        className="text-left underline"
                        onClick={() => setOpenHistory(openHistory === row.history_id ? null : row.history_id)}
                      >
                        {historyEventLabel(row.event)}
                      </button>
                    </td>
                    <td className="py-1 pr-3">{row.actor_name || "Unknown"}</td>
                    <td className="py-1">{row.reason}</td>
                  </tr>
                  {openHistory === row.history_id && row.order ? (
                    <tr>
                      <td colSpan={4} className="bg-muted/40 p-2">
                        <p className="text-muted-foreground">
                          The order as it stood after this step (revision {row.order.revision ?? 0},{" "}
                          {row.order.confirmed ? "in force" : "not confirmed"}; {row.order.source_reference})
                        </p>
                        <OrderList order={row.order} label="Order at this step" />
                      </td>
                    </tr>
                  ) : null}
                </React.Fragment>
              ))}
            </tbody>
          </table>
        ) : (
          <p className="text-muted-foreground">Nothing has been recorded yet.</p>
        )}
      </section>
    </div>
  );
};

export default ContractPrecedencePanel;

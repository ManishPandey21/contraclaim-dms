import React from "react";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { NO_DECLARATION, type DecisionDeclaration } from "./decision-declaration";

/**
 * Declaring, at upload, that the file is a decision document.
 *
 * The declaration says what the document is, not that it is authentic. The
 * server decides whether this person may declare that kind, refuses the upload
 * before the file is stored when they may not, and records the classification
 * as unverified: a second authorised person must verify the source.
 */

const selectClass = "h-9 w-full rounded-md border border-input bg-background px-2 text-sm";

const DecisionDeclarationFields: React.FC<{
  value: DecisionDeclaration;
  onChange: (value: DecisionDeclaration) => void;
  disabled?: boolean;
}> = ({ value, onChange, disabled }) => {
  const set = (name: keyof DecisionDeclaration) =>
    (event: React.ChangeEvent<HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement>) =>
      onChange({ ...value, [name]: event.target.value });

  return (
    <fieldset className="space-y-3 rounded-md border p-3" disabled={disabled}>
      <legend className="px-1 text-sm font-medium">Decision document</legend>
      <div className="space-y-1">
        <Label htmlFor="decisionKind">Is this an award, judgment, order, settlement or determination?</Label>
        <select
          id="decisionKind"
          className={selectClass}
          value={value.kind}
          onChange={(event) => onChange(event.target.value ? { ...value, kind: event.target.value } : NO_DECLARATION)}
        >
          <option value="">No, an ordinary letter or document</option>
          <option value="arbitral_award">Arbitral award</option>
          <option value="court_judgment">Court judgment</option>
          <option value="court_order">Court order</option>
          <option value="binding_settlement">Binding settlement</option>
          <option value="engineers_determination">Engineer&apos;s determination</option>
        </select>
      </div>
      {value.kind && (
        <>
          <p className="text-xs text-muted-foreground">
            Declaring says what the document is, not that it is authentic. Awards, judgments, orders and settlements can
            be declared by an Organisation Admin or the Super Admin; an Engineer&apos;s determination also by a Project
            Admin. Another authorised person must verify the source before anything in it is relied on. One file per
            declaration.
          </p>
          <div className="space-y-1">
            <Label htmlFor="decisionAuthority">Issuing tribunal, court or authority</Label>
            <Input id="decisionAuthority" value={value.authority} onChange={set("authority")} />
          </div>
          <div className="space-y-1">
            <Label htmlFor="decisionReference">Case or determination reference</Label>
            <Input id="decisionReference" value={value.reference} onChange={set("reference")} />
          </div>
          <div className="space-y-1">
            <Label htmlFor="decisionParties">Parties (one per line, at least two)</Label>
            <Textarea id="decisionParties" rows={2} value={value.parties} onChange={set("parties")} />
          </div>
          <div className="space-y-1">
            <Label htmlFor="decisionDate">Date of the decision</Label>
            <Input id="decisionDate" type="date" value={value.date} onChange={set("date")} />
          </div>
          <div className="grid grid-cols-2 gap-3">
            <div className="space-y-1">
              <Label htmlFor="decisionFinality">Interim or final</Label>
              <select id="decisionFinality" className={selectClass} value={value.finality} onChange={set("finality")}>
                <option value="not_stated">Not stated</option>
                <option value="interim">Interim</option>
                <option value="final">Final</option>
              </select>
            </div>
            <div className="space-y-1">
              <Label htmlFor="decisionBinding">Binding</Label>
              <select id="decisionBinding" className={selectClass} value={value.binding} onChange={set("binding")}>
                <option value="not_stated">Not stated</option>
                <option value="binding">Binding</option>
                <option value="non_binding">Not binding</option>
              </select>
            </div>
          </div>
          <div className="space-y-1">
            <Label htmlFor="decisionReason">Reason for declaring (at least 10 characters)</Label>
            <Textarea id="decisionReason" rows={2} value={value.reason} onChange={set("reason")} />
          </div>
        </>
      )}
    </fieldset>
  );
};

export default DecisionDeclarationFields;

import React, { useEffect, useState } from "react";
import { Loader2 } from "lucide-react";
import { toast } from "sonner";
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
import { Textarea } from "@/components/ui/textarea";
import { requestErrorText } from "@/services/active-scope";
import { SELECT, type Step } from "./steps";

/**
 * One step a person takes on a record of the event register: a short form, a
 * confirmation, and the server's answer shown as it was given. The screen
 * offers the step; the server alone decides who may take it.
 */

export const StepDialog: React.FC<{ step: Step | null; onClose: () => void; onDone: () => void }> = ({ step, onClose, onDone }) => {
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

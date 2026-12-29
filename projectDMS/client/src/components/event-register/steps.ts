/**
 * What the screens of the event register share to describe one step a person
 * takes on a record: the form's fields and the two that most steps ask for.
 */

export type Option<T extends string = string> = { value: T; label: string };
export const SELECT = "h-9 w-full rounded-md border border-input bg-background px-3 text-sm";

export type Field = { name: string; label: string; kind?: "text" | "textarea" | "select"; options?: Option[]; initial?: string; optional?: boolean };
export type Step = { title: string; description: string; confirm: string; done: string; fields: Field[]; run: (values: Record<string, string>) => Promise<unknown> };

export const REASON: Field = { name: "reason", label: "Reason (at least 10 characters)", kind: "textarea" };
export const NOTE: Field = { name: "note", label: "Note (optional)", kind: "textarea", optional: true };

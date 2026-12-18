import type { ClauseRow, PrecedenceProfile } from "@/services/contracts-api";

/** One entry per line: marker | document name | classes, comma separated. */
export const entriesToText = (profile: PrecedenceProfile | null): string =>
  (profile?.entries ?? [])
    .map((entry) => [entry.label, entry.name, entry.document_classes.join(", ")].join(" | "))
    .join("\n");

export const textToEntries = (text: string): PrecedenceProfile["entries"] =>
  text
    .split("\n")
    .map((line) => line.split("|").map((cell) => cell.trim()))
    .filter((cells) => cells[0] && cells[1])
    .map(([label, name, classes]) => ({
      label,
      name,
      document_classes: (classes || "")
        .split(",")
        .map((value) => value.trim())
        .filter(Boolean),
    }));

export const rulesToText = (profile: PrecedenceProfile | null): string =>
  (profile?.discipline_rules ?? [])
    .map((rule) => [rule.discipline, rule.special_conditions_part, rule.description || ""].join(" | "))
    .join("\n");

export const textToRules = (text: string): PrecedenceProfile["discipline_rules"] =>
  text
    .split("\n")
    .map((line) => line.split("|").map((cell) => cell.trim()))
    .filter((cells) => cells[0] && cells[1])
    .map(([discipline, special_conditions_part, description]) => ({
      discipline,
      special_conditions_part,
      description: description || "",
    }));

const SECTION_LABELS: Record<string, string> = {
  cover: "Cover",
  contents: "Contents",
  general_conditions: "GCC",
  special_conditions: "SCC",
  schedule: "Schedule",
  unclassified: "Not classified",
};

/** "GCC", "SCC Part 1", "Schedule 2 (SCC Part 2)" ... or the upload category when unclassified. */
export const sectionLabel = (row: ClauseRow): string => {
  const section = row.contract_section;
  if (!section) return row.document_type || "\u2014";
  const name = SECTION_LABELS[section] ?? section;
  const part = row.special_conditions_part ? `SCC Part ${row.special_conditions_part}` : "";
  if (section === "special_conditions") return part || name;
  if (section === "schedule") return `${row.section_label || name}${part ? ` (${part})` : ""}`;
  return name;
};

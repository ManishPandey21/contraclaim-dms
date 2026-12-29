import { fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it } from "vitest";

import DecisionDeclarationFields from "../DecisionDeclarationFields";
import { NO_DECLARATION, declarationParties, declarationProblem, type DecisionDeclaration } from "../decision-declaration";

let latest: DecisionDeclaration = NO_DECLARATION;
const Harness = () => {
  const [value, setValue] = useState(NO_DECLARATION);
  latest = value;
  return <DecisionDeclarationFields value={value} onChange={setValue} />;
};

describe("DecisionDeclarationFields", () => {
  it("asks for nothing more while the file is an ordinary document", () => {
    render(<Harness />);
    expect(screen.queryByLabelText(/Issuing tribunal/)).not.toBeInTheDocument();
    expect(declarationProblem(latest)).toBeNull();
  });

  it("asks for the decision's particulars once a kind is chosen and says what is missing", () => {
    render(<Harness />);
    fireEvent.change(screen.getByLabelText(/Is this an award/), { target: { value: "arbitral_award" } });
    expect(screen.getByText(/not that it is authentic/)).toBeInTheDocument();
    expect(screen.getByText(/Another authorised person must verify the source/)).toBeInTheDocument();
    expect(declarationProblem(latest)).toMatch(/issuing tribunal/i);
    fireEvent.change(screen.getByLabelText(/Issuing tribunal/), { target: { value: "Arbitral Tribunal" } });
    fireEvent.change(screen.getByLabelText(/reference/), { target: { value: "ARB/12/2025" } });
    fireEvent.change(screen.getByLabelText(/Parties/), { target: { value: "Contractor" } });
    expect(declarationProblem(latest)).toMatch(/at least two/);
    fireEvent.change(screen.getByLabelText(/Parties/), { target: { value: "Contractor\n\n Employer " } });
    fireEvent.change(screen.getByLabelText(/Date of the decision/), { target: { value: "2026-11-20" } });
    fireEvent.change(screen.getByLabelText(/Reason for declaring/), { target: { value: "Final award received" } });
    expect(declarationProblem(latest)).toBeNull();
    expect(declarationParties(latest)).toEqual(["Contractor", "Employer"]);
    expect(latest.finality).toBe("not_stated");
  });

  it("clears every particular when the file is set back to an ordinary document", () => {
    render(<Harness />);
    fireEvent.change(screen.getByLabelText(/Is this an award/), { target: { value: "court_order" } });
    fireEvent.change(screen.getByLabelText(/Issuing tribunal/), { target: { value: "High Court" } });
    fireEvent.change(screen.getByLabelText(/Is this an award/), { target: { value: "" } });
    expect(latest).toEqual(NO_DECLARATION);
  });
});

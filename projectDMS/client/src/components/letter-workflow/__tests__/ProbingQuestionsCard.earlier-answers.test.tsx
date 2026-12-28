import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import ProbingQuestionsCard from "../ProbingQuestionsCard";

const questions = [
  { question_id: "deadline", question: "What deadline applies?", category: "deadline" as const },
  { question_id: "amount", question: "What about the amount?", category: "amount" as const },
];
const boxes = () => screen.getAllByRole("textbox") as HTMLTextAreaElement[];

describe("ProbingQuestionsCard with answers from an earlier run", () => {
  it("fills them in, says so, and records them when the drafter confirms", async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    render(
      <ProbingQuestionsCard
        questions={questions}
        earlierDirections={[
          { question_id: "deadline", answer: "14 days" },
          { question_id: "amount", answer: "Dispute it" },
          { question_id: "free_text", answer: "Stay firm" },
        ]}
        onSubmit={onSubmit}
      />
    );
    expect(boxes().map((box) => box.value)).toEqual(["14 days", "Dispute it", "Stay firm"]);
    expect(screen.getByRole("status")).toHaveTextContent("Your earlier answers are filled in");
    expect(onSubmit).not.toHaveBeenCalled();

    fireEvent.change(boxes()[1], { target: { value: "Reserve the position" } });
    fireEvent.click(screen.getByRole("button", { name: /record direction/i }));
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        [
          { question_id: "deadline", answer: "14 days" },
          { question_id: "amount", answer: "Reserve the position" },
        ],
        "Stay firm"
      )
    );
  });

  it("does not overwrite what is already typed when a new run arrives", () => {
    const { rerender } = render(<ProbingQuestionsCard questions={questions} onSubmit={vi.fn()} />);
    fireEvent.change(boxes()[0], { target: { value: "21 days" } });
    rerender(
      <ProbingQuestionsCard
        questions={questions}
        earlierDirections={[
          { question_id: "deadline", answer: "14 days" },
          { question_id: "amount", answer: "Dispute it" },
        ]}
        onSubmit={vi.fn()}
      />
    );
    expect(boxes().map((box) => box.value)).toEqual(["21 days", "Dispute it", ""]);
  });

  it("shows empty boxes and no notice when there are none", () => {
    render(<ProbingQuestionsCard questions={questions} onSubmit={vi.fn()} />);
    expect(boxes().map((box) => box.value)).toEqual(["", "", ""]);
    expect(screen.queryByRole("status")).toBeNull();
  });
});

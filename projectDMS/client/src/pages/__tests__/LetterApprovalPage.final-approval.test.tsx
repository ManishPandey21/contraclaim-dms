import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

const navigate = vi.fn();
vi.mock("react-router-dom", () => ({ useParams: () => ({ id: "letter-1" }), useNavigate: () => navigate }));
vi.mock("@/components/letter-bench/BenchRoutes", () => ({ BenchReviewLink: () => null }));
vi.mock("@/utils/letterWorkflowMapping", () => ({ mapLetterToUi: (letter: any) => ({ ...letter }) }));
vi.mock("@/components/letter-workflow/LetterApprovalComponent", () => ({
  default: ({ letter, onApproval }: any) => (
    <button onClick={() => onApproval({ ...letter, status: "Completed" })}>Approve letter</button>
  ),
}));
const toast = vi.fn();
vi.mock("@/hooks/use-toast", () => ({ useToast: () => ({ toast }) }));
const completeLetter = vi.fn();
const sendBackLetter = vi.fn();
vi.mock("@/hooks/useLetterWorkflow", () => ({
  useLetterWorkflow: () => ({
    letters: [{ id: "letter-1", title: "Reply to CTR/118" }],
    users: [],
    completeLetter,
    sendBackLetter,
  }),
}));
const post = vi.fn();
vi.mock("@/services/api", () => ({ api: { post: (...args: unknown[]) => post(...args) } }));

import LetterApprovalPage from "../LetterApprovalPage";
import { clearCachedStepUpToken } from "@/services/step-up";

const needsPassword = () =>
  Object.assign(new Error("Request failed with status code 403"), {
    response: { status: 403, data: { detail: "Step-up verification is required for this action" } },
  });

beforeEach(() => {
  clearCachedStepUpToken();
  navigate.mockReset();
  toast.mockReset();
  post.mockReset();
  completeLetter.mockReset();
});

describe("giving the final approval", () => {
  it("asks for the password when the server requires it, then approves with the proof", async () => {
    completeLetter.mockRejectedValueOnce(needsPassword()).mockResolvedValueOnce(undefined);
    post.mockResolvedValue({ data: { step_up_token: "proof-1", expires_in: 300 } });
    render(<LetterApprovalPage />);

    await userEvent.click(screen.getByRole("button", { name: "Approve letter" }));
    expect(await screen.findByText("Confirm final approval")).toBeInTheDocument();
    expect(navigate).not.toHaveBeenCalled();

    await userEvent.type(screen.getByLabelText(/password/i), "the-password");
    await userEvent.click(screen.getByRole("button", { name: /confirm|continue|verify/i }));

    await waitFor(() => expect(completeLetter).toHaveBeenCalledTimes(2));
    expect(post).toHaveBeenCalledWith("/step-up", { action: "letters.final_approve", password: "the-password" });
    expect(completeLetter).toHaveBeenLastCalledWith("letter-1", { stepUpToken: "proof-1" });
    await waitFor(() => expect(navigate).toHaveBeenCalledWith("/letters/letter-1/completed"));
  });

  it("leaves the letter as it is, without an error, when the prompt is closed", async () => {
    completeLetter.mockRejectedValueOnce(needsPassword());
    render(<LetterApprovalPage />);

    await userEvent.click(screen.getByRole("button", { name: "Approve letter" }));
    await screen.findByText("Confirm final approval");
    await userEvent.click(screen.getByRole("button", { name: /cancel/i }));

    await waitFor(() => expect(screen.queryByText("Confirm final approval")).not.toBeInTheDocument());
    expect(completeLetter).toHaveBeenCalledTimes(1);
    expect(navigate).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });

  it("shows any other refusal as before and asks for no password", async () => {
    completeLetter.mockRejectedValueOnce(new Error("You cannot approve your own letter"));
    render(<LetterApprovalPage />);

    await userEvent.click(screen.getByRole("button", { name: "Approve letter" }));
    await waitFor(() => expect(toast).toHaveBeenCalledTimes(1));
    expect(toast.mock.calls[0][0].title).toBe("Completion failed");
    expect(screen.queryByText("Confirm final approval")).not.toBeInTheDocument();
  });
});

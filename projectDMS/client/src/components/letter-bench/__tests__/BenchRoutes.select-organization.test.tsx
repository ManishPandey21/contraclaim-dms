import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";

const api = vi.hoisted(() => ({ fetchBenchAvailability: vi.fn(), fetchBench: vi.fn() }));
const tenant = vi.hoisted(() => ({ selectedOrganizationId: "" }));
vi.mock("@/services/letter-bench-api", async (original) => ({ ...(await original<object>()), ...api }));
vi.mock("@/contexts/TenantContext", async (original) => ({
  ...(await original<object>()),
  useOptionalTenant: () => tenant,
}));

import { LegacyOrBench } from "../BenchRoutes";

const show = () =>
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/letters/l1/draft"]}>
        <Routes>
          <Route path="/letters/:id/draft" element={<LegacyOrBench><p>Earlier screen</p></LegacyOrBench>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>
  );

describe("LegacyOrBench with no organisation selected", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    tenant.selectedOrganizationId = "";
    api.fetchBench.mockRejectedValue(new Error("404"));
  });

  it("says that selecting one switches the Letter Bench on", async () => {
    api.fetchBenchAvailability.mockResolvedValue({ enabled: false, rollout_mode: "canary", select_organization: true });
    show();
    expect(await screen.findByRole("status")).toHaveTextContent("Select an organisation to use the Letter Bench");
    expect(screen.getByText("Earlier screen")).toBeInTheDocument();
  });

  it("stays quiet for a user the Letter Bench is not on for", async () => {
    api.fetchBenchAvailability.mockResolvedValue({ enabled: false, rollout_mode: "canary", select_organization: false });
    show();
    await waitFor(() => expect(screen.getByText("Earlier screen")).toBeInTheDocument());
    expect(screen.queryByRole("status")).toBeNull();
  });
});

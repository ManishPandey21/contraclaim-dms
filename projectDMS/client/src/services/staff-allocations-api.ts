import { api } from "./api";

// Staff and Expert Allocation management. One allocation ties one ContraClaim
// Staff account to one organisation and either one project or the whole
// organisation. The server decides everything: who may manage, what an
// allocation may carry and whether it gives access. Changes are step-up gated
// (action `expert_allocation.manage`).

export const ALLOCATION_STEP_UP_ACTION = "expert_allocation.manage";

export type AllocationState =
  | "active"
  | "held"
  | "scheduled"
  | "suspended"
  | "expired"
  | "revoked"
  | "unreadable_dates";

export interface StaffAllocation {
  id: string;
  expert_user_id: string;
  expert_name: string | null;
  expert_email: string | null;
  organization_id: string;
  organization_name: string | null;
  project_id: string | null;
  project_name: string | null;
  covers: "organization" | "project";
  assignment_role: string;
  permissions_granted: string[];
  status: string;
  state: AllocationState;
  start_date: string | null;
  end_date: string | null;
  allocation_reason: string | null;
  work_order_reference: string | null;
  status_reason?: string | null;
  stage_signing_conflict: string[];
  updated_at?: string | null;
}

export interface AllocationStaffOption {
  id: string;
  name: string;
  email: string;
  disabled: boolean;
  role_permissions: string[];
}

export interface AllocationOrganisationOption {
  id: string;
  name: string;
  projects: { id: string; name: string }[];
}

export interface AllocationRoleOption {
  value: string;
  label: string;
  description: string;
  default_permissions: string[];
}

export interface AllocationPermissionOption {
  name: string;
  label: string;
  group: string;
}

export interface AllocationOptions {
  staff: AllocationStaffOption[];
  organizations: AllocationOrganisationOption[];
  roles: AllocationRoleOption[];
  permissions: AllocationPermissionOption[];
  states: AllocationState[];
}

export interface AllocationHistoryEntry {
  action: string;
  at: string | null;
  actor_id: string | null;
  actor_name: string | null;
  reason: string | null;
  changes: { field: string; before: unknown; after: unknown }[];
  from_record?: boolean;
}

export interface AllocationCreatePayload {
  expert_user_id: string;
  organization_id: string;
  project_id: string | null;
  assignment_role: string;
  permissions_granted: string[];
  start_date: string | null;
  end_date: string | null;
  allocation_reason: string | null;
  work_order_reference: string | null;
}

export type AllocationUpdatePayload = Partial<
  Pick<
    AllocationCreatePayload,
    | "assignment_role"
    | "permissions_granted"
    | "start_date"
    | "end_date"
    | "allocation_reason"
    | "work_order_reference"
  >
> & { status?: "active" | "inactive" | "revoked"; change_reason?: string };

const BASE = "/rbac-monetization/expert-allocations";
const PAGE = 500;
const stepHeaders = (token: string) => ({ "X-Step-Up-Token": token });

/** Every allocation the caller may manage, read page by page. */
export async function listStaffAllocations(): Promise<StaffAllocation[]> {
  const rows: StaffAllocation[] = [];
  for (let skip = 0; ; skip += PAGE) {
    const { data } = await api.get(BASE, { params: { limit: PAGE, skip } });
    const page: StaffAllocation[] = Array.isArray(data) ? data : [];
    rows.push(...page);
    if (page.length < PAGE) break;
  }
  return rows;
}

export async function getAllocationOptions(): Promise<AllocationOptions> {
  const { data } = await api.get(`${BASE}/options`);
  return data as AllocationOptions;
}

export async function getAllocationHistory(id: string): Promise<AllocationHistoryEntry[]> {
  const { data } = await api.get(`${BASE}/${encodeURIComponent(id)}/history`);
  return Array.isArray(data) ? data : [];
}

export async function createStaffAllocation(
  payload: AllocationCreatePayload,
  stepUpToken: string,
): Promise<StaffAllocation> {
  const { data } = await api.post(BASE, payload, { headers: stepHeaders(stepUpToken) });
  return data as StaffAllocation;
}

export async function updateStaffAllocation(
  id: string,
  payload: AllocationUpdatePayload,
  stepUpToken: string,
): Promise<StaffAllocation> {
  const { data } = await api.put(`${BASE}/${encodeURIComponent(id)}`, payload, {
    headers: stepHeaders(stepUpToken),
  });
  return data as StaffAllocation;
}

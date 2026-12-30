import React, { useCallback, useEffect, useMemo, useState } from "react";
import { toast } from "sonner";
import { AlertTriangle, History, Loader2, Pencil, Plus, UserCheck } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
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
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import { useStepUp } from "@/hooks/useStepUp";
import {
  ALLOCATION_STEP_UP_ACTION,
  AllocationHistoryEntry,
  AllocationOptions,
  AllocationState,
  StaffAllocation,
  createStaffAllocation,
  getAllocationHistory,
  getAllocationOptions,
  listStaffAllocations,
  updateStaffAllocation,
} from "@/services/staff-allocations-api";

// The server decides who may manage allocations, what one may carry and whether
// it gives access. This page only shows what the server holds and sends what the
// administrator chose; nothing here is an authorization check.

const STATE_LABELS: Record<AllocationState, string> = {
  active: "Active",
  held: "Held for conflict-of-interest review, no access",
  scheduled: "Not started",
  suspended: "Suspended",
  expired: "Expired",
  revoked: "Revoked",
  unreadable_dates: "Dates unreadable, no access",
};

const STATE_VARIANTS: Record<AllocationState, "success" | "primary" | "warning" | "neutral" | "danger"> = {
  active: "success",
  held: "warning",
  scheduled: "primary",
  suspended: "warning",
  expired: "neutral",
  revoked: "danger",
  unreadable_dates: "danger",
};

const SIGNING_LABELS: Record<string, string> = {
  "drafting.draft.submit_for_review": "submit a draft for review",
  "drafting.review.approve": "approve a review",
  "drafting.final.approve": "give final approval",
};

const FIELD_LABELS: Record<string, string> = {
  assignment_role: "Role",
  permissions_granted: "Permissions",
  status: "Status",
  start_date: "Start date",
  end_date: "End date",
  allocation_reason: "Reason",
  work_order_reference: "Work order",
};

const selectClass =
  "h-9 w-full rounded-md border border-input bg-background px-2 text-sm focus:outline-none focus:ring-2 focus:ring-ring";

const errorText = (error: any, fallback: string): string => {
  const detail = error?.response?.data?.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) return detail.map((item) => item?.msg ?? String(item)).join("; ");
  return error?.message || fallback;
};

const wasCancelled = (error: any) => String(error?.message || "").toLowerCase().includes("cancelled");

const showDate = (value: string | null | undefined): string => {
  if (!value) return "";
  // The server keeps naive UTC instants; read them as UTC.
  const parsed = new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(value) ? value : `${value}Z`);
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleDateString();
};

const dateInputValue = (value: string | null | undefined): string => {
  if (!value) return "";
  const parsed = new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(value) ? value : `${value}Z`);
  if (Number.isNaN(parsed.getTime())) return "";
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${parsed.getFullYear()}-${pad(parsed.getMonth() + 1)}-${pad(parsed.getDate())}`;
};

/** A day picked in the form as an instant: the start of that day, or its last moment. */
const dayToInstant = (day: string, end: boolean): string | null => {
  if (!day) return null;
  const [year, month, date] = day.split("-").map(Number);
  const local = end ? new Date(year, month - 1, date, 23, 59, 59, 999) : new Date(year, month - 1, date);
  return local.toISOString();
};

const period = (row: StaffAllocation): string => {
  const start = showDate(row.start_date);
  const end = showDate(row.end_date);
  if (!start && !end) return "No end date";
  if (start && end) return `${start} to ${end}`;
  return start ? `From ${start}` : `Until ${end}`;
};

const StateBadge = ({ state }: { state: AllocationState }) => (
  <Badge variant={STATE_VARIANTS[state] ?? "neutral"}>{STATE_LABELS[state] ?? state}</Badge>
);

type FormState = {
  staffId: string;
  organisationId: string;
  wholeOrganisation: boolean;
  projectIds: string[];
  role: string;
  permissions: string[];
  startDay: string;
  endDay: string;
  reason: string;
  workOrder: string;
};

const EMPTY_FORM: FormState = {
  staffId: "",
  organisationId: "",
  wholeOrganisation: false,
  projectIds: [],
  role: "",
  permissions: [],
  startDay: "",
  endDay: "",
  reason: "",
  workOrder: "",
};

type StatusChange = { row: StaffAllocation; to: "inactive" | "revoked" };

const StaffAllocationsPage = () => {
  const { requestToken, StepUpDialog } = useStepUp();
  const [allocations, setAllocations] = useState<StaffAllocation[]>([]);
  const [options, setOptions] = useState<AllocationOptions | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [saving, setSaving] = useState(false);

  const [search, setSearch] = useState("");
  const [staffFilter, setStaffFilter] = useState("");
  const [organisationFilter, setOrganisationFilter] = useState("");
  const [projectFilter, setProjectFilter] = useState("");
  const [roleFilter, setRoleFilter] = useState("");
  const [stateFilter, setStateFilter] = useState("");

  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<StaffAllocation | null>(null);
  const [form, setForm] = useState<FormState>(EMPTY_FORM);
  const [formError, setFormError] = useState("");
  const [statusChange, setStatusChange] = useState<StatusChange | null>(null);
  const [statusReason, setStatusReason] = useState("");
  const [historyOf, setHistoryOf] = useState<StaffAllocation | null>(null);
  const [history, setHistory] = useState<AllocationHistoryEntry[] | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setLoadError("");
    try {
      const [rows, choices] = await Promise.all([listStaffAllocations(), getAllocationOptions()]);
      setAllocations(rows);
      setOptions(choices);
    } catch (error: any) {
      // Fail visibly: an empty table would read as "nobody is allocated".
      setLoadError(errorText(error, "The allocations could not be loaded."));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const roleLabel = useCallback(
    (value: string) => options?.roles.find((role) => role.value === value)?.label ?? value,
    [options],
  );
  const permissionLabel = useCallback(
    (name: string) => options?.permissions.find((permission) => permission.name === name)?.label ?? name,
    [options],
  );
  const filterProjects = useMemo(
    () => options?.organizations.find((org) => org.id === organisationFilter)?.projects ?? [],
    [options, organisationFilter],
  );

  const visible = useMemo(() => {
    const needle = search.trim().toLowerCase();
    return allocations.filter((row) => {
      if (staffFilter && row.expert_user_id !== staffFilter) return false;
      if (organisationFilter && row.organization_id !== organisationFilter) return false;
      // An allocation for the whole organisation covers each of its projects.
      if (projectFilter && row.project_id && row.project_id !== projectFilter) return false;
      if (roleFilter && row.assignment_role !== roleFilter) return false;
      if (stateFilter && row.state !== stateFilter) return false;
      if (!needle) return true;
      return [row.expert_name, row.expert_email, row.organization_name, row.project_name,
        roleLabel(row.assignment_role), row.work_order_reference]
        .some((value) => String(value ?? "").toLowerCase().includes(needle));
    });
  }, [allocations, search, staffFilter, organisationFilter, projectFilter, roleFilter, stateFilter, roleLabel]);

  const byStaff = useMemo(() => {
    const groups = new Map<string, { name: string; email: string; rows: StaffAllocation[] }>();
    for (const row of visible) {
      const group = groups.get(row.expert_user_id) ?? {
        name: row.expert_name || row.expert_user_id,
        email: row.expert_email || "",
        rows: [],
      };
      group.rows.push(row);
      groups.set(row.expert_user_id, group);
    }
    return [...groups.entries()]
      .map(([id, group]) => ({ id, ...group }))
      .sort((a, b) => a.name.localeCompare(b.name));
  }, [visible]);

  const filtering = Boolean(search.trim() || staffFilter || organisationFilter || projectFilter || roleFilter || stateFilter);
  const unallocatedStaff = useMemo(() => {
    if (!options || filtering) return [];
    const allocated = new Set(allocations.map((row) => row.expert_user_id));
    return options.staff.filter((person) => !allocated.has(person.id));
  }, [options, allocations, filtering]);

  const byProject = useMemo(() => {
    type Group = { key: string; organisation: string; project: string; rows: { row: StaffAllocation; viaOrganisation: boolean }[] };
    const groups = new Map<string, Group>();
    const add = (organisationId: string, organisation: string, projectId: string | null, project: string,
      row: StaffAllocation, viaOrganisation: boolean) => {
      const key = `${organisationId}::${projectId ?? ""}`;
      const group = groups.get(key) ?? { key, organisation, project, rows: [] };
      group.rows.push({ row, viaOrganisation });
      groups.set(key, group);
    };
    for (const row of visible) {
      const organisation = row.organization_name || row.organization_id;
      if (row.project_id) {
        add(row.organization_id, organisation, row.project_id, row.project_name || row.project_id, row, false);
        continue;
      }
      add(row.organization_id, organisation, null, "Whole organisation", row, false);
      const projects = options?.organizations.find((org) => org.id === row.organization_id)?.projects ?? [];
      for (const project of projects) {
        if (projectFilter && project.id !== projectFilter) continue;
        add(row.organization_id, organisation, project.id, project.name, row, true);
      }
    }
    return [...groups.values()].sort(
      (a, b) => a.organisation.localeCompare(b.organisation) || a.project.localeCompare(b.project),
    );
  }, [visible, options, projectFilter]);

  // ---------------------------------------------------------------- form
  const formStaff = options?.staff.find((person) => person.id === form.staffId);
  const formProjects = options?.organizations.find((org) => org.id === form.organisationId)?.projects ?? [];
  const notHeldByRole = useMemo(() => {
    if (!formStaff) return [];
    const held = new Set(formStaff.role_permissions);
    return form.permissions.filter((name) => !held.has(name));
  }, [formStaff, form.permissions]);
  const signing = form.permissions.filter((name) => name in SIGNING_LABELS);
  const permissionGroups = useMemo(() => {
    const groups = new Map<string, { name: string; label: string }[]>();
    for (const permission of options?.permissions ?? []) {
      groups.set(permission.group, [...(groups.get(permission.group) ?? []), permission]);
    }
    return [...groups.entries()];
  }, [options]);

  const openCreate = (staffId = "") => {
    setEditing(null);
    setForm({ ...EMPTY_FORM, staffId });
    setFormError("");
    setFormOpen(true);
  };

  const openEdit = (row: StaffAllocation) => {
    setEditing(row);
    setForm({
      staffId: row.expert_user_id,
      organisationId: row.organization_id,
      wholeOrganisation: !row.project_id,
      projectIds: row.project_id ? [row.project_id] : [],
      role: row.assignment_role,
      permissions: [...(row.permissions_granted ?? [])],
      startDay: dateInputValue(row.start_date),
      endDay: dateInputValue(row.end_date),
      reason: row.allocation_reason ?? "",
      workOrder: row.work_order_reference ?? "",
    });
    setFormError("");
    setFormOpen(true);
  };

  const setField = <K extends keyof FormState>(key: K, value: FormState[K]) =>
    setForm((current) => ({ ...current, [key]: value }));

  const chooseRole = (value: string) => {
    const preset = options?.roles.find((role) => role.value === value);
    // Picking a role fills in its usual permissions; the list stays editable.
    setForm((current) => ({ ...current, role: value, permissions: preset ? [...preset.default_permissions] : current.permissions }));
  };

  const toggle = (list: string[], value: string) =>
    list.includes(value) ? list.filter((item) => item !== value) : [...list, value];

  const validate = (): string => {
    if (!editing) {
      if (!form.staffId) return "Choose a staff member.";
      if (!form.organisationId) return "Choose an organisation.";
      if (!form.wholeOrganisation && form.projectIds.length === 0)
        return "Choose at least one project, or allocate the whole organisation.";
    }
    if (!form.role) return "Choose a role.";
    if (form.permissions.length === 0) return "Choose at least one permission.";
    if (form.startDay && form.endDay && form.endDay < form.startDay) return "The end date is before the start date.";
    return "";
  };

  const submitForm = async () => {
    const problem = validate();
    setFormError(problem);
    if (problem) return;
    const shared = {
      assignment_role: form.role,
      permissions_granted: form.permissions,
      start_date: dayToInstant(form.startDay, false),
      end_date: dayToInstant(form.endDay, true),
      allocation_reason: form.reason.trim() || null,
      work_order_reference: form.workOrder.trim() || null,
    };
    setSaving(true);
    try {
      const token = await requestToken(
        ALLOCATION_STEP_UP_ACTION,
        "Confirm allocation change",
        "Enter your password to change staff allocations.",
      );
      if (editing) {
        await updateStaffAllocation(editing.id, shared, token);
        toast.success("Allocation updated");
      } else {
        const targets: (string | null)[] = form.wholeOrganisation ? [null] : form.projectIds;
        const failures: string[] = [];
        let made = 0;
        // One allocation per project, so each can later be changed or ended on its own.
        for (const projectId of targets) {
          try {
            await createStaffAllocation(
              { ...shared, expert_user_id: form.staffId, organization_id: form.organisationId, project_id: projectId },
              token,
            );
            made += 1;
          } catch (error: any) {
            const name = projectId ? formProjects.find((p) => p.id === projectId)?.name ?? projectId : "Whole organisation";
            failures.push(`${name}: ${errorText(error, "not created")}`);
          }
        }
        if (made) toast.success(made === 1 ? "Allocation created" : `${made} allocations created`);
        if (failures.length) {
          setFormError(failures.join(" "));
          await load();
          return;
        }
      }
      setFormOpen(false);
      await load();
    } catch (error: any) {
      if (!wasCancelled(error)) setFormError(errorText(error, "The allocation could not be saved."));
    } finally {
      setSaving(false);
    }
  };

  // ------------------------------------------------------ status changes
  const changeStatus = async (row: StaffAllocation, status: "active" | "inactive" | "revoked", reason?: string) => {
    setSaving(true);
    try {
      const token = await requestToken(
        ALLOCATION_STEP_UP_ACTION,
        "Confirm allocation change",
        "Enter your password to change staff allocations.",
      );
      await updateStaffAllocation(row.id, { status, ...(reason ? { change_reason: reason } : {}) }, token);
      toast.success(status === "active" ? "Allocation resumed" : status === "inactive" ? "Allocation suspended" : "Allocation revoked");
      setStatusChange(null);
      setStatusReason("");
      await load();
    } catch (error: any) {
      if (!wasCancelled(error)) toast.error(errorText(error, "The allocation could not be changed."));
    } finally {
      setSaving(false);
    }
  };

  const openHistory = async (row: StaffAllocation) => {
    setHistoryOf(row);
    setHistory(null);
    try {
      setHistory(await getAllocationHistory(row.id));
    } catch (error: any) {
      toast.error(errorText(error, "The history could not be loaded."));
      setHistoryOf(null);
    }
  };

  const actions = (row: StaffAllocation) => (
    <div className="flex flex-wrap justify-end gap-1">
      {row.status !== "revoked" && (
        <Button variant="ghost" size="sm" onClick={() => openEdit(row)} aria-label={`Edit allocation of ${row.expert_name ?? row.expert_user_id}`}>
          <Pencil className="mr-1 h-3.5 w-3.5" /> Edit
        </Button>
      )}
      {row.status === "active" && (
        <Button variant="ghost" size="sm" onClick={() => { setStatusReason(""); setStatusChange({ row, to: "inactive" }); }}>
          Suspend
        </Button>
      )}
      {row.status !== "active" && row.status !== "revoked" && (
        <Button variant="ghost" size="sm" disabled={saving} onClick={() => void changeStatus(row, "active")}>
          Resume
        </Button>
      )}
      {row.status !== "revoked" && (
        <Button variant="ghost" size="sm" className="text-red-700" onClick={() => { setStatusReason(""); setStatusChange({ row, to: "revoked" }); }}>
          Revoke
        </Button>
      )}
      <Button variant="ghost" size="sm" onClick={() => void openHistory(row)}>
        <History className="mr-1 h-3.5 w-3.5" /> History
      </Button>
    </div>
  );

  const permissionSummary = (row: StaffAllocation) => (
    <span title={(row.permissions_granted ?? []).map(permissionLabel).join("\n")}>
      {(row.permissions_granted ?? []).length} permissions
      {row.stage_signing_conflict?.length > 1 && (
        <AlertTriangle className="ml-1 inline h-3.5 w-3.5 text-amber-600" aria-label="Signs more than one stage" />
      )}
    </span>
  );

  if (loading) {
    return (
      <div className="flex items-center justify-center py-24 text-muted-foreground">
        <Loader2 className="mr-2 h-5 w-5 animate-spin" /> Loading allocations…
      </div>
    );
  }

  if (loadError) {
    return (
      <div className="container mx-auto p-6">
        <Card>
          <CardContent className="space-y-3 p-6">
            <p role="alert" className="text-sm text-red-700">{loadError}</p>
            <Button variant="outline" onClick={() => void load()}>Try again</Button>
          </CardContent>
        </Card>
      </div>
    );
  }

  return (
    <div className="container mx-auto space-y-6 p-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="flex items-center gap-2 text-2xl font-semibold">
            <UserCheck className="h-6 w-6" /> Staff &amp; Expert Allocations
          </h1>
          <p className="text-sm text-muted-foreground">
            Allocate ContraClaim Staff to organisations and projects. Each allocation carries its own role,
            permissions and dates, and gives access only where it is made.
          </p>
        </div>
        <Button onClick={() => openCreate()}>
          <Plus className="mr-1 h-4 w-4" /> New allocation
        </Button>
      </div>

      <Card>
        <CardContent className="grid gap-3 p-4 md:grid-cols-3 lg:grid-cols-6">
          <div>
            <Label htmlFor="alloc-search">Search</Label>
            <Input id="alloc-search" value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Name, project, work order" />
          </div>
          <div>
            <Label htmlFor="alloc-filter-staff">Staff</Label>
            <select id="alloc-filter-staff" className={selectClass} value={staffFilter} onChange={(e) => setStaffFilter(e.target.value)}>
              <option value="">All staff</option>
              {options?.staff.map((person) => <option key={person.id} value={person.id}>{person.name}</option>)}
            </select>
          </div>
          <div>
            <Label htmlFor="alloc-filter-org">Organisation</Label>
            <select id="alloc-filter-org" className={selectClass} value={organisationFilter}
              onChange={(e) => { setOrganisationFilter(e.target.value); setProjectFilter(""); }}>
              <option value="">All organisations</option>
              {options?.organizations.map((org) => <option key={org.id} value={org.id}>{org.name}</option>)}
            </select>
          </div>
          <div>
            <Label htmlFor="alloc-filter-project">Project</Label>
            <select id="alloc-filter-project" className={selectClass} value={projectFilter} disabled={!organisationFilter}
              onChange={(e) => setProjectFilter(e.target.value)}>
              <option value="">All projects</option>
              {filterProjects.map((project) => <option key={project.id} value={project.id}>{project.name}</option>)}
            </select>
          </div>
          <div>
            <Label htmlFor="alloc-filter-role">Role</Label>
            <select id="alloc-filter-role" className={selectClass} value={roleFilter} onChange={(e) => setRoleFilter(e.target.value)}>
              <option value="">All roles</option>
              {options?.roles.map((role) => <option key={role.value} value={role.value}>{role.label}</option>)}
            </select>
          </div>
          <div>
            <Label htmlFor="alloc-filter-state">Status</Label>
            <select id="alloc-filter-state" className={selectClass} value={stateFilter} onChange={(e) => setStateFilter(e.target.value)}>
              <option value="">All statuses</option>
              {(options?.states ?? []).map((state) => <option key={state} value={state}>{STATE_LABELS[state] ?? state}</option>)}
            </select>
          </div>
        </CardContent>
      </Card>

      <Tabs defaultValue="staff">
        <TabsList>
          <TabsTrigger value="staff">By staff ({byStaff.length})</TabsTrigger>
          <TabsTrigger value="project">By project ({byProject.length})</TabsTrigger>
        </TabsList>

        <TabsContent value="staff" className="space-y-4">
          {byStaff.length === 0 && (
            <p className="py-8 text-center text-sm text-muted-foreground">
              {filtering ? "No allocation matches these filters." : "No staff member has an allocation yet."}
            </p>
          )}
          {byStaff.map((group) => (
            <Card key={group.id} data-testid={`staff-group-${group.id}`}>
              <CardHeader className="flex flex-row items-center justify-between gap-3 pb-2">
                <CardTitle className="text-base">
                  {group.name} <span className="ml-2 text-sm font-normal text-muted-foreground">{group.email}</span>
                </CardTitle>
                <Button variant="outline" size="sm" onClick={() => openCreate(group.id)}>
                  <Plus className="mr-1 h-3.5 w-3.5" /> Allocate
                </Button>
              </CardHeader>
              <CardContent>
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Organisation</TableHead><TableHead>Project</TableHead><TableHead>Role</TableHead>
                      <TableHead>Permissions</TableHead><TableHead>Period</TableHead><TableHead>Status</TableHead>
                      <TableHead className="text-right">Actions</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {group.rows.map((row) => (
                      <TableRow key={row.id}>
                        <TableCell>{row.organization_name || row.organization_id}</TableCell>
                        <TableCell>{row.project_id ? row.project_name || row.project_id : <em>Whole organisation</em>}</TableCell>
                        <TableCell>{roleLabel(row.assignment_role)}</TableCell>
                        <TableCell>{permissionSummary(row)}</TableCell>
                        <TableCell>{period(row)}</TableCell>
                        <TableCell><StateBadge state={row.state} /></TableCell>
                        <TableCell>{actions(row)}</TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </CardContent>
            </Card>
          ))}
          {unallocatedStaff.length > 0 && (
            <Card>
              <CardHeader className="pb-2"><CardTitle className="text-base">Staff with no allocation</CardTitle></CardHeader>
              <CardContent className="flex flex-wrap gap-2">
                {unallocatedStaff.map((person) => (
                  <Button key={person.id} variant="outline" size="sm" disabled={person.disabled} onClick={() => openCreate(person.id)}>
                    <Plus className="mr-1 h-3.5 w-3.5" /> {person.name}{person.disabled ? " (disabled)" : ""}
                  </Button>
                ))}
              </CardContent>
            </Card>
          )}
        </TabsContent>

        <TabsContent value="project" className="space-y-4">
          {byProject.length === 0 && (
            <p className="py-8 text-center text-sm text-muted-foreground">
              {filtering ? "No allocation matches these filters." : "No project has staff allocated yet."}
            </p>
          )}
          {byProject.map((group) => (
            <Card key={group.key} data-testid={`project-group-${group.key}`}>
              <CardHeader className="pb-2">
                <CardTitle className="text-base">
                  {group.project} <span className="ml-2 text-sm font-normal text-muted-foreground">{group.organisation}</span>
                </CardTitle>
              </CardHeader>
              <CardContent>
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Staff</TableHead><TableHead>Role</TableHead><TableHead>Permissions</TableHead>
                      <TableHead>Period</TableHead><TableHead>Status</TableHead>
                      <TableHead className="text-right">Actions</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {group.rows.map(({ row, viaOrganisation }) => (
                      <TableRow key={`${row.id}-${viaOrganisation}`}>
                        <TableCell>
                          {row.expert_name || row.expert_user_id}
                          {viaOrganisation && <span className="ml-2 text-xs text-muted-foreground">through the whole organisation</span>}
                        </TableCell>
                        <TableCell>{roleLabel(row.assignment_role)}</TableCell>
                        <TableCell>{permissionSummary(row)}</TableCell>
                        <TableCell>{period(row)}</TableCell>
                        <TableCell><StateBadge state={row.state} /></TableCell>
                        <TableCell>{viaOrganisation ? null : actions(row)}</TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </CardContent>
            </Card>
          ))}
        </TabsContent>
      </Tabs>

      {/* Create / edit */}
      <Dialog open={formOpen} onOpenChange={(open) => !saving && setFormOpen(open)}>
        <DialogContent className="max-h-[90vh] max-w-3xl overflow-y-auto">
          <DialogHeader>
            <DialogTitle>{editing ? "Edit allocation" : "New allocation"}</DialogTitle>
            <DialogDescription>
              {editing
                ? "The staff member, organisation and project of an allocation are fixed. To move someone, revoke this allocation and create another."
                : "Choosing several projects creates one allocation for each, with the same role and permissions."}
            </DialogDescription>
          </DialogHeader>

          <div className="space-y-4">
            <div className="grid gap-3 md:grid-cols-2">
              <div>
                <Label htmlFor="alloc-staff">Staff member</Label>
                <select id="alloc-staff" className={selectClass} value={form.staffId} disabled={Boolean(editing)}
                  onChange={(e) => setField("staffId", e.target.value)}>
                  <option value="">Choose…</option>
                  {options?.staff.map((person) => (
                    <option key={person.id} value={person.id} disabled={person.disabled}>
                      {person.name} ({person.email}){person.disabled ? " disabled" : ""}
                    </option>
                  ))}
                </select>
              </div>
              <div>
                <Label htmlFor="alloc-org">Organisation</Label>
                <select id="alloc-org" className={selectClass} value={form.organisationId} disabled={Boolean(editing)}
                  onChange={(e) => setForm((current) => ({ ...current, organisationId: e.target.value, projectIds: [] }))}>
                  <option value="">Choose…</option>
                  {options?.organizations.map((org) => <option key={org.id} value={org.id}>{org.name}</option>)}
                </select>
              </div>
            </div>

            <fieldset className="space-y-2" disabled={Boolean(editing) || !form.organisationId}>
              <legend className="text-sm font-medium">Covers</legend>
              <label className="flex items-center gap-2 text-sm">
                <input type="radio" name="alloc-covers" checked={!form.wholeOrganisation} onChange={() => setField("wholeOrganisation", false)} />
                Selected projects
              </label>
              {!form.wholeOrganisation && (
                <div className="ml-6 grid gap-1 md:grid-cols-2">
                  {formProjects.length === 0 && <span className="text-sm text-muted-foreground">Choose an organisation to see its projects.</span>}
                  {formProjects.map((project) => (
                    <label key={project.id} className="flex items-center gap-2 text-sm">
                      <input type="checkbox" checked={form.projectIds.includes(project.id)}
                        onChange={() => setField("projectIds", toggle(form.projectIds, project.id))} />
                      {project.name}
                    </label>
                  ))}
                </div>
              )}
              <label className="flex items-center gap-2 text-sm">
                <input type="radio" name="alloc-covers" checked={form.wholeOrganisation} onChange={() => setField("wholeOrganisation", true)} />
                Whole organisation (every project of it, present and future)
              </label>
            </fieldset>

            <div>
              <Label htmlFor="alloc-role">Role</Label>
              <select id="alloc-role" className={selectClass} value={form.role} onChange={(e) => chooseRole(e.target.value)}>
                <option value="">Choose…</option>
                {options?.roles.map((role) => <option key={role.value} value={role.value}>{role.label}</option>)}
              </select>
              {form.role && (
                <p className="mt-1 text-xs text-muted-foreground">
                  {options?.roles.find((role) => role.value === form.role)?.description} Choosing a role fills in its usual
                  permissions; what is ticked below is what this allocation grants.
                </p>
              )}
            </div>

            <div>
              <p className="text-sm font-medium">Permissions for this allocation ({form.permissions.length})</p>
              <div className="mt-2 max-h-64 space-y-3 overflow-y-auto rounded-md border p-3">
                {permissionGroups.map(([group, permissions]) => (
                  <div key={group}>
                    <p className="text-xs font-semibold uppercase text-muted-foreground">{group}</p>
                    <div className="grid gap-1 md:grid-cols-2">
                      {permissions.map((permission) => (
                        <label key={permission.name} className="flex items-center gap-2 text-sm" title={permission.name}>
                          <input type="checkbox" checked={form.permissions.includes(permission.name)}
                            onChange={() => setField("permissions", toggle(form.permissions, permission.name))} />
                          {permission.label}
                        </label>
                      ))}
                    </div>
                  </div>
                ))}
              </div>
              {notHeldByRole.length > 0 && (
                <p className="mt-2 flex gap-1 text-xs text-amber-700" data-testid="role-gap-warning">
                  <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                  {formStaff?.name}&apos;s account role does not hold: {notHeldByRole.map(permissionLabel).join(", ")}. An allocation
                  cannot add what the account role lacks, so these will have no effect until the role is changed.
                </p>
              )}
              {signing.length > 1 && (
                <p className="mt-2 flex gap-1 text-xs text-amber-700" data-testid="signing-warning">
                  <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                  This allocation lets one person {signing.map((name) => SIGNING_LABELS[name]).join(" and ")}. The same person
                  still cannot sign more than one stage of the same letter.
                </p>
              )}
            </div>

            <div className="grid gap-3 md:grid-cols-2">
              <div>
                <Label htmlFor="alloc-start">Start date (optional)</Label>
                <Input id="alloc-start" type="date" value={form.startDay} onChange={(e) => setField("startDay", e.target.value)} />
              </div>
              <div>
                <Label htmlFor="alloc-end">End date (optional)</Label>
                <Input id="alloc-end" type="date" value={form.endDay} onChange={(e) => setField("endDay", e.target.value)} />
              </div>
              <div>
                <Label htmlFor="alloc-work-order">Work order reference</Label>
                <Input id="alloc-work-order" value={form.workOrder} onChange={(e) => setField("workOrder", e.target.value)} />
              </div>
              <div>
                <Label htmlFor="alloc-reason">Reason</Label>
                <Input id="alloc-reason" value={form.reason} onChange={(e) => setField("reason", e.target.value)} />
              </div>
            </div>

            {formError && <p role="alert" className="text-sm text-red-700">{formError}</p>}
          </div>

          <DialogFooter>
            <Button variant="outline" disabled={saving} onClick={() => setFormOpen(false)}>Cancel</Button>
            <Button disabled={saving} onClick={() => void submitForm()}>
              {saving && <Loader2 className="mr-1 h-4 w-4 animate-spin" />}
              {editing ? "Save changes" : "Create allocation"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Suspend / revoke */}
      <Dialog open={Boolean(statusChange)} onOpenChange={(open) => !open && !saving && setStatusChange(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{statusChange?.to === "revoked" ? "Revoke allocation" : "Suspend allocation"}</DialogTitle>
            <DialogDescription>
              {statusChange?.to === "revoked"
                ? "Access through this allocation ends now and the allocation cannot be brought back. A new one can be created later."
                : "Access through this allocation stops until it is resumed."}
            </DialogDescription>
          </DialogHeader>
          <div>
            <Label htmlFor="alloc-status-reason">Reason</Label>
            <Textarea id="alloc-status-reason" rows={3} value={statusReason} onChange={(e) => setStatusReason(e.target.value)} />
          </div>
          <DialogFooter>
            <Button variant="outline" disabled={saving} onClick={() => setStatusChange(null)}>Cancel</Button>
            <Button
              variant={statusChange?.to === "revoked" ? "destructive" : "default"}
              disabled={saving || statusReason.trim().length < 5}
              onClick={() => statusChange && void changeStatus(statusChange.row, statusChange.to, statusReason.trim())}
            >
              {statusChange?.to === "revoked" ? "Revoke" : "Suspend"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* History */}
      <Dialog open={Boolean(historyOf)} onOpenChange={(open) => !open && setHistoryOf(null)}>
        <DialogContent className="max-h-[85vh] max-w-2xl overflow-y-auto">
          <DialogHeader>
            <DialogTitle>Allocation history</DialogTitle>
            <DialogDescription>
              {historyOf?.expert_name} · {historyOf?.organization_name}
              {historyOf?.project_id ? ` · ${historyOf?.project_name}` : " · Whole organisation"}
            </DialogDescription>
          </DialogHeader>
          {history === null ? (
            <div className="flex items-center py-6 text-muted-foreground"><Loader2 className="mr-2 h-4 w-4 animate-spin" /> Loading…</div>
          ) : (
            <ol className="space-y-3">
              {history.map((entry, index) => (
                <li key={index} className="rounded-md border p-3 text-sm">
                  <p className="font-medium capitalize">
                    {entry.action}
                    <span className="ml-2 font-normal text-muted-foreground">
                      {entry.at ? new Date(/[zZ]$/.test(entry.at) ? entry.at : `${entry.at}Z`).toLocaleString() : "date not recorded"}
                      {" · "}
                      {entry.actor_name || entry.actor_id || "not recorded"}
                    </span>
                  </p>
                  {entry.reason && <p className="mt-1">Reason: {entry.reason}</p>}
                  {entry.changes.map((change) => (
                    <p key={change.field} className="mt-1 text-muted-foreground">
                      {FIELD_LABELS[change.field] ?? change.field}: {describe(change.before)} → {describe(change.after)}
                    </p>
                  ))}
                </li>
              ))}
            </ol>
          )}
        </DialogContent>
      </Dialog>

      {StepUpDialog}
    </div>
  );
};

function describe(value: unknown): string {
  if (value === null || value === undefined || value === "") return "none";
  if (Array.isArray(value)) return `${value.length} permissions`;
  if (typeof value === "string" && /^\d{4}-\d\d-\d\dT/.test(value)) return showDate(value);
  return String(value);
}

export default StaffAllocationsPage;

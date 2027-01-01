import React, { useEffect, useState } from "react";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Label } from "@/components/ui/label";
import { SELECT } from "@/components/event-register/steps";
import { listOrganizations, type Organization } from "@/services/organizations-api";
import { listProjects, type Project } from "@/services/projects-api";
import { ContractualPartiesSection } from "./ContractualPartiesSection";

/**
 * Project Settings: choose a project and keep its Contractual Parties.
 * Only the organisations and projects the account can already reach are offered.
 */
const ProjectContractualParties: React.FC = () => {
  const [organizations, setOrganizations] = useState<Organization[]>([]);
  const [projects, setProjects] = useState<Project[]>([]);
  const [organizationId, setOrganizationId] = useState("");
  const [projectId, setProjectId] = useState("");
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let live = true;
    listOrganizations()
      .then((answer) => {
        if (!live) return;
        const rows = answer ?? [];
        setOrganizations(rows);
        if (rows.length === 1) setOrganizationId(String(rows[0]._id));
      })
      .catch(() => live && setError("The organisations could not be loaded"));
    return () => { live = false; };
  }, []);

  useEffect(() => {
    let live = true;
    setProjects([]);
    setProjectId("");
    if (!organizationId) return;
    listProjects({ organization_id: organizationId })
      .then((rows) => {
        if (!live) return;
        const mine = rows.filter((row) => !row.organization_id || String(row.organization_id) === organizationId);
        setProjects(mine);
        if (mine.length === 1) setProjectId(String(mine[0]._id));
      })
      .catch(() => live && setError("The projects could not be loaded"));
    return () => { live = false; };
  }, [organizationId]);

  return (
    <div className="space-y-6">
      <Card>
        <CardHeader>
          <CardTitle>Contractual Parties of a project</CardTitle>
          <CardDescription>
            Each project has its own parties and roles. The same organisation may be the Contractor in one project and the
            Employer or a consultant in another.
          </CardDescription>
        </CardHeader>
        <CardContent className="grid gap-4 md:grid-cols-2">
          <div className="space-y-1">
            <Label htmlFor="parties-organisation">Organisation</Label>
            <select id="parties-organisation" className={SELECT} value={organizationId}
              onChange={(event) => setOrganizationId(event.target.value)}>
              <option value="">Select an organisation</option>
              {organizations.map((item) => <option key={String(item._id)} value={String(item._id)}>{item.name}</option>)}
            </select>
          </div>
          <div className="space-y-1">
            <Label htmlFor="parties-project">Project</Label>
            <select id="parties-project" className={SELECT} value={projectId} disabled={!organizationId}
              onChange={(event) => setProjectId(event.target.value)}>
              <option value="">Select a project</option>
              {projects.map((item) => (
                <option key={String(item._id)} value={String(item._id)}>
                  {item.projectCode ? `${item.projectCode} · ${item.name}` : item.name}
                </option>
              ))}
            </select>
          </div>
          {error && <p role="alert" className="text-sm text-destructive md:col-span-2">{error}</p>}
        </CardContent>
      </Card>
      {organizationId && projectId && <ContractualPartiesSection organizationId={organizationId} projectId={projectId} />}
    </div>
  );
};

export default ProjectContractualParties;

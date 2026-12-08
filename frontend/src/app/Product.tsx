import { useEffect, useState } from "react";
import { Link, Navigate, Route, Routes, useNavigate, useParams } from "react-router";
import { EmptyState, LoadPanel } from "../components/states";
import { allPages, ApiError, api, errorMessage, useMutation, useResource } from "./api";
import { ActivityPage, NotificationsPage, useInbox } from "./ActivityPages";
import { ImportDetail, ImportsPage } from "./ImportPages";
import { LiveContext, useTenantStream } from "./live";
import { WorkspaceShell } from "./WorkspaceShell";
import { ActionForm, DraftPage, Input, InventoryPage, TeamPage, text, WorkflowHistory, WorkflowPage } from "./SetupPages";
import { ApprovalInbox, NewRequest, QueuePage, RequestDetail } from "./RequestPages";
import { ReportsPage } from "./ReportsPage";
import type { Change, Identity, Membership, Version, Workflow } from "./productTypes";

function Auth({ change, onLogin, expired }: {
  change: Change; onLogin: (identity: Identity) => void; expired: boolean;
}) {
  const [register, setRegister] = useState(false);
  return <main className="ol"><div className="page entry-page">
    <h1>OpsLedger</h1>
    {expired && <p role="status">Your session ended. Sign in again to return to your workspace.</p>}
    <ActionForm key={String(register)} label={register ? "Register local account" : "Sign in"}
      button={register ? "Register" : "Sign in"}
      apply={async (data) => {
        onLogin(await change<Identity>(register ? "/auth/register" : "/auth/login", "POST", {
          email: text(data, "email"), password: text(data, "password"),
        }));
      }}>
      <Input name="email" label="Email" type="email" maxLength={254} />
      <Input name="password" label="Password" type="password" minLength={12} maxLength={128} />
    </ActionForm>
    <button type="button" onClick={() => setRegister(!register)}>{register ? "Use an existing account" : "Create a local account"}</button>
  </div></main>;
}

function Directory({ identity, change, setIdentity, signOut }: {
  identity: Identity; change: Change; setIdentity: (identity: Identity) => void; signOut: () => Promise<void>;
}) {
  const navigate = useNavigate();
  return <main className="ol"><div className="page entry-page">
    <h1>Workspaces</h1>
    <p>Signed in as {identity.user.email}</p>
    {identity.memberships.length > 0
      ? <ul className="panel state-panel record-list">{identity.memberships.map((membership) =>
        <li key={membership.tenant_id}><Link to={"/workspaces/" + membership.tenant_id + "/requests"}>
          {membership.tenant_name}
        </Link><span>{membership.role}</span></li>)}</ul>
      : <EmptyState title="No workspaces yet">Create one or ask a workspace owner to add your registered email.</EmptyState>}
    <ActionForm label="New workspace" button="Create workspace" apply={async (data) => {
      const workspace = await change<{ id: string }>("/tenants", "POST", { name: text(data, "name") });
      setIdentity(await api<Identity>("/me"));
      navigate("/workspaces/" + workspace.id + "/requests");
    }}>
      <Input name="name" label="Workspace name" maxLength={120} />
    </ActionForm>
    <SignOut action={signOut} />
  </div></main>;
}

function SignOut({ action }: { action: () => Promise<void> }) {
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);
  return <div className="account-control">
    <button type="button" disabled={pending} onClick={async () => {
      setPending(true);
      setError("");
      try { await action(); } catch (failure) { setError(errorMessage(failure)); }
      finally { setPending(false); }
    }}>Sign out</button>
    {error && <p role="alert">{error}</p>}
  </div>;
}

function Workspace({ identity, member, change, signOut, connection }: {
  identity: Identity; member: Membership; change: Change; signOut: () => Promise<void>;
  connection: string;
}) {
  const navigate = useNavigate();
  const id = member.tenant_id;
  const path = "/tenants/" + id, root = "/workspaces/" + id;
  const [inbox] = useInbox(path, null, 1);
  const [workflows, refresh] = useResource(path + "/workflows", async () => {
    const rows = await allPages<Workflow>(path + "/workflows");
    return Promise.all(rows.map(async (workflow) => ({
      ...workflow, versions: await allPages<Version>(path + "/workflows/" + workflow.id + "/versions"),
    })));
  });
  const props = { identity, member, path, root, change, workflows };
  const owner = member.role === "owner";
  if (inbox.kind === "forbidden") return <main className="ol"><div className="entry-page">
    <EmptyState title="Workspace unavailable">You need an active membership to open this workspace. <Link to="/">Go to workspaces</Link></EmptyState>
  </div></main>;
  return <WorkspaceShell role={member.role} tenant={{
    active: { id, label: member.tenant_name },
    choices: identity.memberships.map((entry) => ({ id: entry.tenant_id, label: entry.tenant_name })),
    onChange: (tenant) => navigate("/workspaces/" + tenant + "/requests"),
  }} links={{
    requests: root + "/requests", approvals: owner ? root + "/approvals" : undefined,
    inventory: root + "/inventory", workflows: root + "/workflows", activity: root + "/activity",
    reports: root + "/reports", settings: root + "/settings",
  }} notifications={{ to: root + "/notifications", unread: inbox.kind === "ready" ? inbox.data.unread_count : undefined }}
    account={<div className="actions account">
      <span className="live-state" role="status" aria-label="Live updates">{connection}</span>
      <Link to="/">All workspaces</Link><SignOut action={signOut} />
    </div>}>
    <Routes>
      <Route index element={<Navigate replace to="requests" />} />
      <Route path="requests" element={<QueuePage {...props} />} />
      {member.role !== "viewer" && <Route path="requests/new" element={<NewRequest {...props} />} />}
      <Route path="requests/:requestId" element={<RequestRoute {...props} />} />
      <Route path="imports" element={<ImportsPage {...props} />} />
      <Route path="imports/:importId" element={<ImportRoute {...props} />} />
      <Route path="notifications" element={<NotificationsPage {...props} />} />
      <Route path="activity" element={<ActivityPage {...props} />} />
      <Route path="reports" element={<ReportsPage path={path} />} />
      <Route path="inventory" element={<InventoryPage path={path} owner={owner} change={change} />} />
      <Route path="workflows" element={<WorkflowPage {...props} state={workflows} owner={owner} refresh={refresh} />} />
      <Route path="workflows/:workflowId" element={<DraftRoute {...props} refresh={refresh} />} />
      {owner && <Route path="approvals" element={<ApprovalInbox {...props} />} />}
      {owner && <Route path="settings" element={<TeamPage path={path} change={change} />} />}
      <Route path="*" element={<EmptyState title="Page unavailable"><Link to={root + "/requests"}>Go to requests</Link></EmptyState>} />
    </Routes>
  </WorkspaceShell>;
}

function LiveWorkspace(props: Omit<Parameters<typeof Workspace>[0], "connection">) {
  const live = useTenantStream("/tenants/" + props.member.tenant_id);
  return <LiveContext.Provider value={live.state}>
    <Workspace {...props} connection={live.label} />
  </LiveContext.Provider>;
}

function RequestRoute(props: Parameters<typeof QueuePage>[0]) {
  const { requestId } = useParams();
  return <RequestDetail key={requestId} {...props} id={requestId!} />;
}

function ImportRoute(props: Parameters<typeof QueuePage>[0]) {
  const { importId } = useParams();
  return <ImportDetail key={importId} {...props} id={importId!} />;
}

function DraftRoute({ workflows, path, root, member, change, refresh }: Parameters<typeof QueuePage>[0] & { refresh: () => void }) {
  const { workflowId } = useParams();
  return <LoadPanel state={workflows} resource="workflow">{(items) => {
    const workflow = items.find(({ id }) => id === workflowId);
    return workflow ? <div className="page">
      <Link to={root + "/workflows"}>Back to workflows</Link>
      {member.role === "owner"
        ? <DraftPage key={workflow.id} workflow={workflow} path={path} change={change} refresh={refresh} />
        : <h1>Workflow history</h1>}
      <WorkflowHistory workflow={workflow} />
    </div>
      : <EmptyState title="Workflow unavailable">Choose a workflow in this workspace.</EmptyState>;
  }}</LoadPanel>;
}

function WorkspaceRoute({ identity, change, signOut }: {
  identity: Identity; change: Change; signOut: () => Promise<void>;
}) {
  const { tenant } = useParams();
  const member = identity.memberships.find(({ tenant_id }) => tenant_id === tenant);
  if (!member) return <main className="ol"><div className="entry-page">
    <EmptyState title="Workspace unavailable">You need an active membership to open this workspace. <Link to="/">Go to workspaces</Link></EmptyState>
  </div></main>;
  return <LiveWorkspace key={member.tenant_id} identity={identity} member={member} change={change} signOut={signOut} />;
}

export function Product() {
  const change = useMutation();
  const navigate = useNavigate();
  const [identity, setIdentity] = useState<Identity | null>();
  const [expired, setExpired] = useState(false);
  const [state] = useResource("session", async () => {
    try {
      return await api<Identity>("/me");
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) return null;
      throw error;
    }
  });
  useEffect(() => {
    if (state.kind === "ready") setIdentity(state.data);
  }, [state]);
  useEffect(() => {
    function ended() {
      setIdentity((current) => {
        if (current) setExpired(true);
        return null;
      });
    }
    window.addEventListener("opsledger-session-ended", ended);
    return () => window.removeEventListener("opsledger-session-ended", ended);
  }, []);
  async function signOut() {
    await change("/auth/logout", "POST");
    setIdentity(null);
    setExpired(false);
    navigate("/");
  }
  if (identity === undefined) return <main className="ol"><div className="entry-page">
    <LoadPanel state={state} resource="session">{() => null}</LoadPanel>
  </div></main>;
  if (identity === null) return <Auth change={change} onLogin={setIdentity} expired={expired} />;
  return <Routes>
    <Route path="/" element={<Directory identity={identity} change={change} setIdentity={setIdentity} signOut={signOut} />} />
    <Route path="/workspaces/:tenant/*" element={<WorkspaceRoute identity={identity} change={change} signOut={signOut} />} />
    <Route path="*" element={<Navigate to="/" replace />} />
  </Routes>;
}

import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { Link, NavLink, useLocation, type To } from "react-router";

export type WorkspaceRole = "owner" | "editor" | "viewer";
export type Option = { id: string; label: string };
export type WorkspaceSection = "requests" | "approvals" | "inventory" | "workflows" | "activity" | "reports" | "settings";

const sections: ReadonlyArray<[WorkspaceSection, string]> = [
  ["requests", "Requests"],
  ["approvals", "Approvals"],
  ["inventory", "Inventory"],
  ["workflows", "Workflows"],
  ["activity", "Activity"],
  ["reports", "Reports"],
  ["settings", "Settings"],
];

type WorkspaceShellProps = {
  role: WorkspaceRole;
  links: Partial<Record<WorkspaceSection, To>>;
  tenant: { active: Option; choices?: readonly Option[]; onChange?: (id: string) => void };
  notifications?: { unread?: number; to: To };
  account?: ReactNode;
  children: ReactNode;
};

export function WorkspaceShell({ role, links, tenant, notifications, account, children }: WorkspaceShellProps) {
  const { pathname } = useLocation();
  const previousPath = useRef(pathname);
  const main = useRef<HTMLElement>(null);
  const menu = useRef<HTMLButtonElement>(null);
  const [expanded, setExpanded] = useState(false);
  const tenantId = useId();
  const navId = useId();
  const mainId = useId();

  useEffect(() => {
    if (previousPath.current !== pathname) {
      previousPath.current = pathname;
      setExpanded(false);
      main.current?.focus();
    }
  }, [pathname]);

  function closeNavigation() {
    setExpanded(false);
    if (menu.current?.getClientRects().length) menu.current.focus();
  }

  return (
    <div className="ol workspace">
      <a className="skip-link" href={`#${mainId}`} onClick={(event) => {
        event.preventDefault();
        main.current?.focus();
      }}>Skip to main content</a>
      <header className="workspace-header">
        <strong className="brand">OpsLedger</strong>
        {tenant.onChange && tenant.choices && tenant.choices.length > 1 ? (
          <div className="tenant-switcher">
            <label htmlFor={tenantId}>Workspace</label>
            <select id={tenantId} value={tenant.active.id} onChange={(event) => tenant.onChange?.(event.target.value)}>
              {tenant.choices.map(({ id, label }) => <option key={id} value={id}>{label}</option>)}
            </select>
          </div>
        ) : <span className="workspace-name">{tenant.active.label}</span>}
        {notifications && (
          <Link to={notifications.to}>Notifications {notifications.unread !== undefined &&
            <span>({notifications.unread} unread)</span>}</Link>
        )}
        {account}
        <button ref={menu} className="menu-toggle" type="button"
          aria-expanded={expanded} aria-controls={navId}
          onKeyDown={(event) => { if (expanded && event.key === "Escape") closeNavigation(); }}
          onClick={() => setExpanded(!expanded)}>
          {expanded ? "Close menu" : "Menu"}
        </button>
      </header>
      <nav id={navId} className="workspace-nav" aria-label="Workspace" data-expanded={expanded}
        onKeyDown={(event) => { if (expanded && event.key === "Escape") closeNavigation(); }}>
        {sections.map(([section, label]) => {
          const to = links[section];
          if (to === undefined || (section === "settings" && role !== "owner")) return null;
          return <NavLink key={section} to={to} onClick={(event) => {
            if (expanded && !event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey) {
              closeNavigation();
            }
          }}>{label}</NavLink>;
        })}
      </nav>
      <main id={mainId} ref={main} tabIndex={-1} className="workspace-main">
        {children}
      </main>
    </div>
  );
}

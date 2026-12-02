import type { ReactNode } from "react";

export type LoadState<T> =
  | { kind: "loading" }
  | { kind: "ready"; data: T }
  | { kind: "error"; message: string; retry?: () => void }
  | { kind: "forbidden"; message: string };

export function EmptyState({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="panel state-panel">
      <h2>{title}</h2>
      <div role="status">{children}</div>
    </section>
  );
}

export function LoadPanel<T>({ state, resource, children }: {
  state: LoadState<T>;
  resource: string;
  children: (data: T) => ReactNode;
}) {
  switch (state.kind) {
    case "loading":
      return <div className="panel state-panel" role="status">Loading {resource}…</div>;
    case "error":
      return (
        <section className="panel state-panel">
          <div role="alert">
            <h2>Couldn’t load {resource}</h2>
            <p>{state.message}</p>
          </div>
          {state.retry && <button type="button" onClick={state.retry}>Retry</button>}
        </section>
      );
    case "forbidden":
      return (
        <section className="panel state-panel" role="alert">
          <h2>Access restricted</h2>
          <p>{state.message}</p>
        </section>
      );
    case "ready":
      return children(state.data);
  }
}

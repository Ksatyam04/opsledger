import { createContext, useEffect, useState } from "react";

export const LiveContext = createContext({ connected: false, revision: 0 });

export function useTenantStream(path: string) {
  const [state, setState] = useState({ connected: false, revision: 0 });
  const [reconnecting, setReconnecting] = useState(false);
  useEffect(() => {
    let stream: EventSource;
    let lastId: bigint | undefined;
    let refreshTimer: number | undefined;
    let retryTimer: number | undefined;
    let retryDelay = 2000;

    function invalidate() {
      if (refreshTimer !== undefined) return;
      refreshTimer = window.setTimeout(() => {
        refreshTimer = undefined;
        setState((previous) => ({ ...previous, revision: previous.revision + 1 }));
      }, 100);
    }
    function ready(event: MessageEvent) {
      if (event.lastEventId) lastId = BigInt(event.lastEventId);
      retryDelay = 2000;
      setState((previous) => ({ ...previous, connected: true }));
      setReconnecting(false);
      invalidate();
    }
    function changed(event: MessageEvent) {
      const id = BigInt(event.lastEventId);
      if (lastId !== undefined && id <= lastId) return;
      lastId = id;
      invalidate();
    }
    function disconnected() {
      setState((previous) => ({ ...previous, connected: false }));
      setReconnecting(true);
    }
    function failed() {
      stream.close();
      disconnected();
      retryTimer = window.setTimeout(connect, retryDelay);
      retryDelay = Math.min(16_000, 2 * retryDelay);
    }
    function ended(event: MessageEvent) {
      stream.close();
      disconnected();
      if (JSON.parse(event.data).status === 401) window.dispatchEvent(new Event("opsledger-session-ended"));
      else invalidate();
    }
    function connect() {
      const cursor = lastId === undefined ? "" : "?after=" + lastId;
      stream = new EventSource("/api/v1" + path + "/events" + cursor);
      stream.addEventListener("ready", ready);
      stream.addEventListener("resync_required", ready);
      stream.addEventListener("change", changed);
      stream.addEventListener("access_ended", ended);
      stream.addEventListener("error", failed);
    }
    connect();
    window.addEventListener("opsledger-activity-changed", invalidate);
    return () => {
      stream.close();
      window.clearTimeout(refreshTimer);
      window.clearTimeout(retryTimer);
      window.removeEventListener("opsledger-activity-changed", invalidate);
    };
  }, [path]);
  return { state, label: state.connected ? "Live" : reconnecting ? "Reconnecting" : "Connecting" };
}

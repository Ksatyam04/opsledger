import { useContext, useEffect, useRef, useState } from "react";
import type { LoadState } from "../components/states";
import { LiveContext } from "./live";

export class ApiError extends Error {
  constructor(public status: number, public code: string, message: string) {
    super(message);
  }
}

export async function api<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch("/api/v1" + path, { cache: "no-store", ...init });
  } catch {
    throw new ApiError(0, "CONNECTION_LOST", "The API is unavailable. Check your connection and try again.");
  }
  if (!response.ok) {
    const problem = await response.json().catch(() => ({}));
    if (response.status === 401 && path !== "/auth/login" && path !== "/auth/register") {
      window.dispatchEvent(new Event("opsledger-session-ended"));
    }
    throw new ApiError(response.status, problem.code ?? "API_ERROR", problem.detail ?? "The request could not be completed.");
  }
  return (response.status === 204 ? undefined : await response.json()) as T;
}

export function errorMessage(error: unknown) {
  return error instanceof ApiError ? error.message : "The operation could not be completed. Try again.";
}

export function useMutation() {
  const pendingKeys = useRef(new Map<string, string>());
  useEffect(() => {
    const clear = () => pendingKeys.current.clear();
    window.addEventListener("opsledger-session-ended", clear);
    return () => window.removeEventListener("opsledger-session-ended", clear);
  }, []);
  return async function change<T>(path: string, method: string, body?: object, multipartKey?: string): Promise<T> {
    const multipart = body instanceof FormData;
    const encoded = multipart || body === undefined ? undefined : JSON.stringify(body);
    const auth = path.startsWith("/auth/");
    const scope = auth || multipart ? undefined : JSON.stringify([method, path, encoded]);
    const key = scope === undefined ? multipartKey : pendingKeys.current.get(scope) ?? crypto.randomUUID();
    if (scope !== undefined && key !== undefined) pendingKeys.current.set(scope, key);
    try {
      const { csrf_token } = await api<{ csrf_token: string }>("/auth/csrf");
      const result = await api<T>(path, {
        method, body: multipart ? body : encoded, headers: {
          ...(!multipart && { "Content-Type": "application/json" }), "X-CSRF-Token": csrf_token,
          ...(key === undefined ? {} : { "Idempotency-Key": key }),
        },
      });
      if (scope !== undefined) pendingKeys.current.delete(scope);
      if (path === "/auth/logout") pendingKeys.current.clear();
      return result;
    } catch (error) {
      if (scope !== undefined && error instanceof ApiError && error.status >= 400 && error.status < 500) {
        pendingKeys.current.delete(scope);
      }
      throw error;
    }
  };
}

export function useResource<T>(
  scope: string, load: () => Promise<T>, poll: boolean | "live" | ((data: T) => boolean) = false,
): [LoadState<T>, () => void] {
  const latest = useRef(load);
  latest.current = load;
  const pollWhile = useRef(poll);
  pollWhile.current = poll;
  const live = useContext(LiveContext);
  const revision = poll === "live" ? live.revision : 0;
  const canPoll = poll === "live" ? !live.connected : poll !== false;
  const interval = poll === "live" ? 5000 : 2000;
  const [generation, setGeneration] = useState(0);
  const [snapshot, setSnapshot] = useState<{ scope: string; state: LoadState<T> }>();
  const refresh = () => setGeneration((value) => value + 1);
  useEffect(() => {
    let active = true;
    let timer: number;
    async function read() {
      let continuePolling = canPoll;
      try {
        const data = await latest.current();
        const condition = pollWhile.current;
        if (typeof condition === "function") continuePolling = condition(data);
        if (active) setSnapshot({ scope, state: { kind: "ready", data } });
      } catch (error) {
        const message = errorMessage(error);
        const denied = error instanceof ApiError && [403, 404].includes(error.status);
        if (active) setSnapshot({ scope, state: denied
          ? { kind: "forbidden", message }
          : { kind: "error", message, retry: refresh } });
      } finally {
        if (active && continuePolling) timer = window.setTimeout(read, interval);
      }
    }
    void read();
    return () => { active = false; window.clearTimeout(timer); };
  }, [scope, generation, canPoll, interval, revision]);
  return [snapshot?.scope === scope ? snapshot.state : { kind: "loading" }, refresh];
}

export type Page<T> = { items: T[]; next_cursor: string | null };

export async function allPages<T>(path: string) {
  const items: T[] = [];
  let cursor: string | null = null;
  do {
    const separator = path.includes("?") ? "&" : "?";
    const page: Page<T> = await api(path + separator + "limit=100" + (cursor ? "&cursor=" + cursor : ""));
    items.push(...page.items);
    cursor = page.next_cursor;
  } while (cursor);
  return items;
}

// 管理 API 客户端 — Bearer ADMIN_TOKEN（localStorage 持久化）

import type {
  ConfigResp, ControlResp, ControlResult, ExtractResp, RuleSet, RulesResp,
  SignalDict, SignalEntry, SourceRow, StateResp, TelemetryResp, WorkerRow,
} from "./types";

const TOKEN_KEY = "relay_admin_token";

export const getToken = (): string => localStorage.getItem(TOKEN_KEY) ?? "";
export const setToken = (t: string): void => localStorage.setItem(TOKEN_KEY, t);
export const clearToken = (): void => localStorage.removeItem(TOKEN_KEY);

export class AuthError extends Error {}

async function api<T>(method: string, path: string, body?: unknown): Promise<T> {
  const resp = await fetch(path, {
    method,
    headers: {
      Authorization: `Bearer ${getToken()}`,
      ...(body !== undefined ? { "content-type": "application/json" } : {}),
    },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (resp.status === 401) throw new AuthError("unauthorized");
  if (!resp.ok) throw new Error(`HTTP ${resp.status}: ${await resp.text()}`);
  return resp.json() as Promise<T>;
}

export const getState = () => api<StateResp>("GET", "/admin/api/state");
export const getSignals = (limit = 50) =>
  api<{ entries: SignalEntry[] }>("GET", `/admin/api/signals?limit=${limit}`);

export const getWorkers = () => api<{ workers: WorkerRow[] }>("GET", "/admin/api/workers");
export const addWorker = (worker_id: string, api_key: string) =>
  api<WorkerRow>("POST", "/admin/api/workers", { worker_id, api_key });
export const toggleWorker = (worker_id: string) =>
  api<{ worker_id: string; status: string }>("POST", "/admin/api/workers/toggle", { worker_id });
export const deleteWorker = (worker_id: string) =>
  api<{ deleted: boolean }>("DELETE", `/admin/api/workers/${encodeURIComponent(worker_id)}`);

export const getSources = () => api<{ sources: SourceRow[] }>("GET", "/admin/api/sources");
export const toggleSource = (name: string) =>
  api<SourceRow>("POST", "/admin/api/sources/toggle", { name });

export const getRules = () => api<RulesResp>("GET", "/admin/api/rules");
export const saveRules = (rules: RuleSet) => api<{ status: string }>("PUT", "/admin/api/rules", rules);
export const testRules = (content: string) =>
  api<{ signal: SignalDict }>("POST", "/admin/api/rules/test", { content });
export const extractRule = (content: string) =>
  api<ExtractResp>("POST", "/admin/api/rules/extract", { content });

export const parseTest = (content: string) =>
  api<{ signal: SignalDict }>("POST", "/admin/api/parse-test", { content });

export const getConfig = () => api<ConfigResp>("GET", "/admin/api/config");

export const getPrompt = () =>
  api<{ custom: string; default: string }>("GET", "/admin/api/prompt");
export const savePrompt = (prompt: string) =>
  api<{ status?: string; error?: string }>("PUT", "/admin/api/prompt", { prompt });

export const getWorkerTelemetry = (workerId: string) =>
  api<TelemetryResp>("GET", `/admin/api/workers/${encodeURIComponent(workerId)}/telemetry`);
export const sendWorkerControl = (workerId: string, action: string, params: Record<string, string> = {}) =>
  api<ControlResp>("POST", `/admin/api/workers/${encodeURIComponent(workerId)}/control`, { action, params });
export const getControlResult = (controlId: string) =>
  api<ControlResult>("GET", `/admin/api/control-result/${controlId}`);

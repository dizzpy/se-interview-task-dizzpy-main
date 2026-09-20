// the api is a different origin from this static site, so the base url is configuration and never a relative path
export const API_BASE = (
  import.meta.env.PUBLIC_API_BASE_URL ?? "http://localhost:8000"
).replace(/\/$/, "");

export class ApiError extends Error {
  status: number;
  payload: unknown;

  constructor(status: number, message: string, payload: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.payload = payload;
  }
}

type Json = Record<string, unknown>;

// falcon reports failures as {title, description}, so the description is what a human should actually read
function messageFrom(status: number, payload: unknown): string {
  if (payload && typeof payload === "object") {
    const body = payload as Json;
    if (typeof body.description === "string") return body.description;
    if (typeof body.title === "string") return body.title;
  }
  return `request failed with status ${status}`;
}

async function parse(response: Response): Promise<unknown> {
  if (response.status === 204) return null;

  const text = await response.text();
  if (!text) return null;

  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

// every call sends the session cookie, which is the only credential this app has and it is http-only
export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.body !== undefined) headers.set("Content-Type", "application/json");

  let response: Response;
  try {
    response = await fetch(API_BASE + path, { ...init, headers, credentials: "include" });
  } catch (cause) {
    // a network-level failure has no status, but the ui still has to say something specific about it
    throw new ApiError(0, "cannot reach the api, is the backend running?", cause);
  }

  const payload = await parse(response);
  if (!response.ok) {
    throw new ApiError(response.status, messageFrom(response.status, payload), payload);
  }

  return payload as T;
}

// a quota refusal is a 409 whose body carries the real numbers, which is far more use than "conflict"
export function describeError(error: unknown): string {
  if (!(error instanceof ApiError)) return "unexpected failure";

  const payload = error.payload as Record<string, unknown> | null;
  if (payload && payload.error === "quota_exceeded" && Array.isArray(payload.exceeded)) {
    const parts = (payload.exceeded as string[]).map(
      (name) => `${name}: ${payload[`requested_${name}`]} requested, ${payload[`remaining_${name}`]} left`,
    );
    return `Over your quota — ${parts.join("; ")}`;
  }

  return error.message;
}

export function get<T>(path: string): Promise<T> {
  return api<T>(path);
}

export function post<T>(path: string, body?: unknown): Promise<T> {
  return api<T>(path, { method: "POST", body: JSON.stringify(body ?? {}) });
}

export function patch<T>(path: string, body: unknown): Promise<T> {
  return api<T>(path, { method: "PATCH", body: JSON.stringify(body) });
}

export function del<T>(path: string): Promise<T> {
  return api<T>(path, { method: "DELETE" });
}

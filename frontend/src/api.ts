import { acquireApiToken } from "./auth";
import type { AccountInfo } from "@azure/msal-browser";

const apiBaseUrl = import.meta.env.VITE_API_BASE_URL ?? "http://localhost:8000";

export async function apiRequest<T>(
  path: string,
  account: AccountInfo | null,
  init: RequestInit = {},
): Promise<T> {
  const token = await acquireApiToken(account);
  const response = await fetch(`${apiBaseUrl}${path}`, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...init.headers,
    },
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    // Request validation errors arrive as a list rather than a message.
    const detail = Array.isArray(body?.detail)
      ? body.detail.map((item: { loc?: unknown[]; msg?: string }) =>
        `${item.loc?.filter((part) => part !== "body").join(".") || "request"}: ${item.msg}`).join("; ")
      : body?.detail;
    throw new Error(detail ?? `Request failed (${response.status})`);
  }
  return response.json() as Promise<T>;
}

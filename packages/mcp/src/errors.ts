/**
 * Map `@useapron/client` failures into MCP tool-error results the model can
 * act on: status + gateway `code` + `Retry-After` become a concrete next step.
 *
 * Stdout is reserved for JSON-RPC; nothing here logs.
 */
import type { ComputerResult } from "@useapron/client";

export interface McpErrorResult {
  content: Array<{ type: "text"; text: string }>;
  isError: true;
  [key: string]: unknown;
}

export interface ErrorMapContext {
  /** Tool that failed (e.g. `computer_screenshot`), used in the prefix. */
  tool?: string;
}

/** Generic tool error for validation or local failures (no gateway response). */
export function toolError(text: string): McpErrorResult {
  return { content: [{ type: "text", text }], isError: true };
}

function norm(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function retryHint(retryAfter: string | number | undefined): string {
  if (retryAfter === undefined || retryAfter === null) return "";
  const raw = String(retryAfter).trim();
  if (!raw) return "";
  return ` Retry after ${raw} second${raw === "1" ? "" : "s"}.`;
}

/**
 * Build the actionable message for a failed `ComputerResult`.
 * Returns the original gateway error plus a hint when we recognise the case.
 */
export function describeClientError(
  result: ComputerResult,
  context: ErrorMapContext = {}
): string {
  const status = result.status;
  const code = norm(result.code);
  const message = norm(result.error);
  const tool = norm(context.tool);
  const prefix = tool ? `${tool} failed: ` : "";
  const base = message || "request failed";

  // 409 — workspace import still in flight
  if (
    code === "workspace_not_ready" ||
    (status === 409 && /workspace.*(import|not ready)/i.test(message))
  ) {
    return `${prefix}${base} — the workspace is still importing. Call apron_wait_workspace, then retry.`;
  }

  // 429 / cap — rate limited or concurrent lease cap
  if (code === "tenant_lease_cap" || code === "rate_limited" || status === 429) {
    const action =
      code === "tenant_lease_cap"
        ? "Concurrent lease cap reached — park or recycle an existing session before leasing another."
        : "Rate limited by the gateway.";
    return `${prefix}${base} — ${action}${retryHint(result.retryAfter)}`;
  }

  // 403 — tenant/API key disabled
  if (code === "tenant_disabled" || status === 403) {
    return `${prefix}${base} — access is disabled for this tenant or API key. Contact the gateway operator.`;
  }

  // 503 — no seat capacity (gateway maps pool exhaustion to 503)
  if (status === 503) {
    return `${prefix}${base} — no seat capacity available right now. Wait and retry, or try another seat kind.`;
  }

  // 401 — bad/missing bearer token (never echo the token)
  if (status === 401) {
    return `${prefix}${base} — the gateway rejected the API token. Check COMPUTER_API_TOKEN.`;
  }

  // 404 — session parked/expired, or a resource/kind mismatch
  if (status === 404) {
    if (/phone-only/i.test(message)) {
      // e.g. observe on a desktop seat: the client's message is already clear.
      return `${prefix}${base}`;
    }
    if (/workspace not found|seat not found/i.test(message)) {
      return `${prefix}${base}`;
    }
    if (/session/i.test(message)) {
      return `${prefix}${base} — the seat may be parked or expired. Call apron_acquire to resume it, or apron_lease for a new seat.`;
    }
    return `${prefix}${base}`;
  }

  // No HTTP status → transport error (gateway down, DNS, timeout, abort)
  if (status === undefined) {
    return `${prefix}${base} — check that COMPUTER_GATEWAY_URL is reachable.`;
  }

  return `${prefix}${base}`;
}

/** Convert a failed `ComputerResult` into an MCP `isError: true` result. */
export function mapClientError(
  result: ComputerResult,
  context: ErrorMapContext = {}
): McpErrorResult {
  return toolError(describeClientError(result, context));
}

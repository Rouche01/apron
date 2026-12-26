import type {
  ComputerEngineAction,
  ComputerLeaseInfo,
  ComputerObserveResult,
  ComputerResult,
  ComputerSeatKind,
  ComputerWorkspaceInfo,
  ComputerWorkspaceStatus,
  GatewaySeat,
} from "./types.js";

/**
 * Prefer gateway `kind`. If omitted: default desktop for desktop/omit requests;
 * do not assume phone succeeded when an older gateway ignores the field.
 */
function leaseFallbackKind(
  lease: ComputerLeaseInfo,
  requested?: ComputerSeatKind
): ComputerSeatKind | undefined {
  if (lease.kind != null) return undefined;
  if (requested === "phone") return undefined;
  return "desktop";
}

export interface ComputerEngineOptions {
  /** Gateway origin, e.g. http://localhost:9000 */
  baseUrl: string;
  /** Bearer token when COMPUTER_API_TOKEN is set on the gateway */
  token?: string;
  /** Default agent_id on lease when params omit it */
  agentId?: string;
  defaultTtlSec?: number;
  /** Default per-request timeout in ms (omit / 0 = no timeout). */
  timeoutMs?: number;
  /** Optional signal that aborts every request on this engine. */
  signal?: AbortSignal;
  /** Inject for tests */
  fetch?: typeof fetch;
}

/**
 * Typed client for the Apron gateway.
 *
 * Session lifecycle (gateway park model):
 * - `lease` — claim a free worker (`kind: "phone"` for phone seats; omit = desktop),
 *   or reattach a parked slot when `job_id` matches
 * - `release` — soft **park** (keep worker warm; clear local claim)
 * - `acquire` — re-lease a parked seat by `session_id`
 * - `recycle` — wipe worker state and free the seat
 *
 * After lease, `getKind()` / `getSeatId()` / `getVncUrl()` surface gateway seat metadata
 * (HITL: noVNC or scrcpy-web via the same `vnc_url` field).
 *
 * Workspaces (gateway ≥ 0.5.0): pass `workspace_id` on lease (async import), then
 * `wait_workspace` before utility/act; `workspace_export` / `workspace_import` move
 * materials. CRUD helpers: `createWorkspace` / `listWorkspaces` / …
 *
 * Inference stays outside — this engine only talks HTTP.
 */
export class ComputerEngine {
  public readonly type = "computer" as const;

  private readonly baseUrl: string;
  private readonly token?: string;
  private readonly agentId?: string;
  private readonly defaultTtlSec: number;
  private readonly timeoutMs?: number;
  private readonly signal?: AbortSignal;
  private readonly fetchImpl: typeof fetch;

  /** Active exclusive claim (leased). */
  private sessionId: string | null = null;
  private apiBase: string | null = null;
  private vncUrl: string | null = null;
  private expiresAt: string | null = null;
  private kind: ComputerSeatKind | null = null;
  private seatId: string | null = null;
  private workspaceId: string | null = null;
  private workspaceStatus: ComputerWorkspaceStatus | null = null;
  private seatWorkMaxBytes: number | null = null;

  /** Last soft-parked session (for acquire without re-passing id). */
  private parkedSessionId: string | null = null;
  private parkedVncUrl: string | null = null;
  private parkedKind: ComputerSeatKind | null = null;
  private parkedSeatId: string | null = null;

  constructor(options: ComputerEngineOptions) {
    if (!options.baseUrl?.trim()) {
      throw new Error("ComputerEngine requires baseUrl");
    }
    this.baseUrl = options.baseUrl.replace(/\/$/, "");
    this.token = options.token;
    this.agentId = options.agentId;
    this.defaultTtlSec = options.defaultTtlSec ?? 600;
    this.timeoutMs =
      options.timeoutMs != null && options.timeoutMs > 0
        ? options.timeoutMs
        : undefined;
    this.signal = options.signal;
    this.fetchImpl = options.fetch ?? fetch;
  }

  getSessionId(): string | null {
    return this.sessionId;
  }

  getVncUrl(): string | null {
    return this.vncUrl ?? this.parkedVncUrl;
  }

  /** Seat kind while leased or after soft park (`desktop` | `phone`). */
  getKind(): ComputerSeatKind | null {
    return this.kind ?? this.parkedKind;
  }

  /** Inventory seat id while leased or after soft park. */
  getSeatId(): string | null {
    return this.seatId ?? this.parkedSeatId;
  }

  getApiBase(): string | null {
    return this.apiBase;
  }

  /** Attached workspace id while leased (from last lease/heartbeat). */
  getWorkspaceId(): string | null {
    return this.workspaceId;
  }

  /** Async import status while leased (`importing` | `ready` | …). */
  getWorkspaceStatus(): ComputerWorkspaceStatus | null {
    return this.workspaceStatus;
  }

  /** Effective seat work ceiling advertised on the lease (desktop). */
  getSeatWorkMaxBytes(): number | null {
    return this.seatWorkMaxBytes;
  }

  /** Session id after soft park (null while exclusively leased or after recycle). */
  getParkedSessionId(): string | null {
    return this.parkedSessionId;
  }

  async healthCheck(): Promise<boolean> {
    try {
      const res = await this.request("GET", "/ready");
      return res.ok;
    } catch {
      return false;
    }
  }

  /** Inventory from GET /v1/seats (free / leased / parked). */
  async listSeats(): Promise<ComputerResult> {
    try {
      const res = await this.request("GET", "/v1/seats");
      if (!res.ok) {
        return await this.errorResult(res, "list seats");
      }
      const body = (await res.json()) as {
        seats?: GatewaySeat[];
        free?: number;
        leased?: number;
        parked?: number;
      };
      const seats = Array.isArray(body.seats) ? body.seats : [];
      return {
        success: true,
        data: {
          seats,
          free: body.free,
          leased: body.leased,
          parked: body.parked,
        },
      };
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      return { success: false, error: message };
    }
  }

  /** Soft-park if leased (best-effort). Prefer `recycle` when the job is finished. */
  async teardown(): Promise<void> {
    if (!this.sessionId) return;
    try {
      await this.parkSession();
    } catch {
      /* best-effort */
    }
  }

  /** Create an empty durable workspace (`POST /v1/workspaces`). */
  async createWorkspace(opts?: {
    label?: string;
  }): Promise<ComputerResult> {
    try {
      const body: Record<string, unknown> = {};
      if (opts?.label != null) body.label = opts.label;
      const res = await this.request("POST", "/v1/workspaces", body);
      if (!res.ok) {
        return await this.errorResult(res, "create workspace");
      }
      const data = (await res.json()) as ComputerWorkspaceInfo;
      return { success: true, data: data as Record<string, unknown> };
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      return { success: false, error: message };
    }
  }

  /** List durable workspaces (`GET /v1/workspaces`). */
  async listWorkspaces(): Promise<ComputerResult> {
    try {
      const res = await this.request("GET", "/v1/workspaces");
      if (!res.ok) {
        return await this.errorResult(res, "list workspaces");
      }
      const body = (await res.json()) as {
        workspaces?: ComputerWorkspaceInfo[];
      };
      const workspaces = Array.isArray(body.workspaces)
        ? body.workspaces
        : Array.isArray(body)
          ? (body as ComputerWorkspaceInfo[])
          : [];
      return { success: true, data: { workspaces } };
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      return { success: false, error: message };
    }
  }

  /** Fetch one workspace manifest (`GET /v1/workspaces/{id}`). */
  async getWorkspace(workspaceId: string): Promise<ComputerResult> {
    try {
      const wid = workspaceId?.trim();
      if (!wid) {
        return { success: false, error: "getWorkspace requires workspaceId" };
      }
      const res = await this.request(
        "GET",
        `/v1/workspaces/${encodeURIComponent(wid)}`
      );
      if (!res.ok) {
        return await this.errorResult(res, "get workspace");
      }
      const data = (await res.json()) as ComputerWorkspaceInfo;
      return { success: true, data: data as Record<string, unknown> };
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      return { success: false, error: message };
    }
  }

  /** Eager-copy workspace into a new id (`POST /v1/workspaces/{id}/fork`). */
  async forkWorkspace(
    workspaceId: string,
    opts?: { label?: string }
  ): Promise<ComputerResult> {
    try {
      const wid = workspaceId?.trim();
      if (!wid) {
        return { success: false, error: "forkWorkspace requires workspaceId" };
      }
      const body: Record<string, unknown> = {};
      if (opts?.label != null) body.label = opts.label;
      const res = await this.request(
        "POST",
        `/v1/workspaces/${encodeURIComponent(wid)}/fork`,
        body
      );
      if (!res.ok) {
        return await this.errorResult(res, "fork workspace");
      }
      const data = (await res.json()) as ComputerWorkspaceInfo;
      return { success: true, data: data as Record<string, unknown> };
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      return { success: false, error: message };
    }
  }

  /** Delete a durable workspace (`DELETE /v1/workspaces/{id}`). */
  async deleteWorkspace(workspaceId: string): Promise<ComputerResult> {
    try {
      const wid = workspaceId?.trim();
      if (!wid) {
        return { success: false, error: "deleteWorkspace requires workspaceId" };
      }
      const res = await this.request(
        "DELETE",
        `/v1/workspaces/${encodeURIComponent(wid)}`
      );
      if (!res.ok) {
        return await this.errorResult(res, "delete workspace");
      }
      const data = (await res.json().catch(() => ({
        ok: true,
        id: wid,
      }))) as Record<string, unknown>;
      return { success: true, data };
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      return { success: false, error: message };
    }
  }

  async execute(action: ComputerEngineAction): Promise<ComputerResult> {
    try {
      switch (action.type) {
        case "lease":
          return await this.lease(action);
        case "acquire":
          return await this.acquire(action);
        case "screenshot":
          return await this.screenshot(action);
        case "observe":
          return await this.observe(action);
        case "action":
          return await this.desktopAction(action);
        case "utility":
          return await this.utility(action);
        case "heartbeat":
          return await this.heartbeat(action);
        case "reset":
          return await this.reset();
        case "release":
          return await this.release();
        case "recycle":
          return await this.recycle(action);
        case "wait_workspace":
          return await this.waitWorkspace(action);
        case "workspace_export":
          return await this.workspaceExport(action);
        case "workspace_import":
          return await this.workspaceImport(action);
        default:
          return {
            success: false,
            error: `unknown computer action: ${(action as ComputerEngineAction).type}`,
          };
      }
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      return { success: false, error: message };
    }
  }

  private async lease(action: ComputerEngineAction): Promise<ComputerResult> {
    if (this.sessionId) {
      return {
        success: false,
        error: `already leased session ${this.sessionId}; release first`,
      };
    }
    const body: {
      agent_id?: string;
      job_id?: string;
      ttl_sec: number;
      kind?: ComputerSeatKind;
      seat_id?: string;
      record?: boolean;
      record_video?: boolean;
      workspace_id?: string;
      workspace_auto_export?: boolean;
      preserve_state?: boolean;
      seat_work_max_bytes?: number;
    } = {
      agent_id: action.params.agent_id ?? this.agentId,
      job_id: action.params.job_id,
      ttl_sec: action.params.ttl_sec ?? this.defaultTtlSec,
    };
    if (action.params.kind) {
      body.kind = action.params.kind;
    }
    const seatId = action.params.seat_id?.trim();
    if (seatId) {
      body.seat_id = seatId;
    }
    if (typeof action.params.record === "boolean") {
      body.record = action.params.record;
    }
    if (typeof action.params.record_video === "boolean") {
      body.record_video = action.params.record_video;
    }
    const wid = action.params.workspace_id?.trim();
    if (wid) {
      body.workspace_id = wid;
    }
    if (typeof action.params.workspace_auto_export === "boolean") {
      body.workspace_auto_export = action.params.workspace_auto_export;
    }
    if (typeof action.params.preserve_state === "boolean") {
      body.preserve_state = action.params.preserve_state;
    }
    if (
      action.params.seat_work_max_bytes != null &&
      Number.isFinite(action.params.seat_work_max_bytes) &&
      action.params.seat_work_max_bytes >= 1
    ) {
      body.seat_work_max_bytes = Math.trunc(action.params.seat_work_max_bytes);
    }
    const res = await this.request("POST", "/v1/sessions", body, {
      jobId: action.params.job_id,
    });
    if (!res.ok) {
      return await this.errorResult(res, "lease");
    }
    const lease = (await res.json()) as ComputerLeaseInfo;
    // Never invent "phone" from the request — only trust the gateway (or
    // default desktop when both omit kind). Old gateways ignore `kind` and
    // return a desktop seat without echoing kind/seat_id.
    this.applyLease(lease, leaseFallbackKind(lease, action.params.kind));
    this.clearParked();
    return {
      success: true,
      data: this.leaseResultData({
        ...lease,
        kind: this.kind,
        seat_id: this.seatId,
      }),
    };
  }

  private async acquire(action: ComputerEngineAction): Promise<ComputerResult> {
    if (this.sessionId) {
      return {
        success: false,
        error: `already leased session ${this.sessionId}; release first`,
      };
    }
    const sid =
      action.params.session_id?.trim() || this.parkedSessionId || undefined;
    if (!sid) {
      return {
        success: false,
        error: "acquire requires params.session_id or a prior soft-parked session",
      };
    }
    const body = {
      agent_id: action.params.agent_id ?? this.agentId,
      ttl_sec: action.params.ttl_sec ?? this.defaultTtlSec,
    };
    const res = await this.request(
      "POST",
      `/v1/sessions/${sid}/acquire`,
      body
    );
    if (!res.ok) {
      return await this.errorResult(res, "acquire");
    }
    const lease = (await res.json()) as ComputerLeaseInfo;
    this.applyLease(lease, this.parkedKind ?? undefined);
    this.clearParked();
    return {
      success: true,
      data: this.leaseResultData({
        ...lease,
        kind: this.kind,
        seat_id: this.seatId,
      }),
    };
  }

  private async screenshot(action: ComputerEngineAction): Promise<ComputerResult> {
    const sid = this.requireSession();
    const query: Record<string, string> = {};
    const maxWidth = action.params.max_width;
    if (maxWidth != null && Number.isFinite(maxWidth)) {
      query.max_width = String(Math.max(1, Math.min(8192, Math.trunc(maxWidth))));
    }
    const scale = action.params.scale;
    if (scale != null && Number.isFinite(scale) && scale > 0 && scale <= 1) {
      query.scale = String(scale);
    }
    const res = await this.request(
      "GET",
      `/v1/sessions/${sid}/screenshot`,
      undefined,
      { query: Object.keys(query).length > 0 ? query : undefined }
    );
    if (!res.ok) {
      return await this.errorResult(res, "screenshot");
    }
    const data = (await res.json()) as { image?: string };
    return { success: true, data };
  }

  /**
   * Phone-only: screenshot + trimmed UIAutomator tree.
   * Desktop seats return 404 from the gateway — surfaced as a clear error.
   */
  private async observe(action: ComputerEngineAction): Promise<ComputerResult> {
    const sid = this.requireSession();
    const query: Record<string, string> = {};
    if (
      action.params.max_elements != null &&
      Number.isFinite(action.params.max_elements)
    ) {
      query.max_elements = String(
        Math.max(1, Math.min(500, Math.trunc(action.params.max_elements)))
      );
    }
    const res = await this.request(
      "GET",
      `/v1/sessions/${sid}/observe`,
      undefined,
      { query: Object.keys(query).length > 0 ? query : undefined }
    );
    if (res.status === 404) {
      return {
        success: false,
        status: 404,
        error:
          "observe is phone-only (desktop workers return 404); lease kind=phone or use screenshot",
      };
    }
    if (!res.ok) {
      return await this.errorResult(res, "observe");
    }
    const data = (await res.json()) as ComputerObserveResult;
    return { success: true, data: data as Record<string, unknown> };
  }

  private async desktopAction(
    action: ComputerEngineAction
  ): Promise<ComputerResult> {
    const sid = this.requireSession();
    const payload = action.params.action;
    if (!payload?.type) {
      return {
        success: false,
        error: "action requires params.action with a type field",
      };
    }
    const res = await this.request(
      "POST",
      `/v1/sessions/${sid}/action`,
      payload
    );
    if (!res.ok) {
      return await this.errorResult(res, "action");
    }
    const data = (await res.json().catch(() => ({ ok: true }))) as Record<
      string,
      unknown
    >;
    return { success: true, data };
  }

  private async utility(action: ComputerEngineAction): Promise<ComputerResult> {
    const sid = this.requireSession();
    const payload = action.params.utility;
    if (!payload?.op) {
      return {
        success: false,
        error: 'utility requires params.utility with an "op" field',
      };
    }
    const body: Record<string, unknown> = { op: payload.op };
    if (payload.query != null) body.query = payload.query;
    if (payload.tool != null) body.tool = payload.tool;
    if (payload.argv != null) body.argv = payload.argv;
    if (payload.args != null) body.args = payload.args;

    const res = await this.request(
      "POST",
      `/v1/sessions/${sid}/utility`,
      body
    );
    if (!res.ok) {
      return await this.errorResult(res, "utility");
    }
    const data = (await res.json().catch(() => ({ ok: true }))) as Record<
      string,
      unknown
    >;
    return { success: true, data };
  }

  private async heartbeat(action: ComputerEngineAction): Promise<ComputerResult> {
    const sid = this.requireSession();
    const res = await this.request(
      "POST",
      `/v1/sessions/${sid}/heartbeat`,
      {
        ttl_sec: action.params.ttl_sec ?? this.defaultTtlSec,
      }
    );
    if (!res.ok) {
      return await this.errorResult(res, "heartbeat");
    }
    const lease = (await res.json()) as ComputerLeaseInfo;
    // Gateway returns a full lease; ignore partial bodies so a bad mock/proxy
    // cannot clear the local session mid-loop.
    if (lease?.session_id) {
      this.applyLease(lease);
    }
    return {
      success: true,
      data: {
        ...(lease?.session_id
          ? this.leaseResultData(lease)
          : { session_id: sid }),
      },
    };
  }

  private async reset(): Promise<ComputerResult> {
    const sid = this.requireSession();
    const res = await this.request("POST", `/v1/sessions/${sid}/reset`, {});
    if (!res.ok) {
      return await this.errorResult(res, "reset");
    }
    const data = (await res.json().catch(() => ({ ok: true }))) as Record<
      string,
      unknown
    >;
    return { success: true, data };
  }

  /** Soft park — keep Firefox warm for later acquire / job_id reattach. */
  private async release(): Promise<ComputerResult> {
    const sid = this.sessionId;
    if (!sid) {
      return { success: true, data: { ok: true, parked: false } };
    }
    const vnc = this.vncUrl;
    await this.parkSession();
    return {
      success: true,
      data: { ok: true, parked: true, session_id: sid, vnc_url: vnc },
    };
  }

  /** Wipe Firefox and free the worker (leased or use params.session_id / parked). */
  private async recycle(action: ComputerEngineAction): Promise<ComputerResult> {
    const sid =
      this.sessionId ??
      action.params.session_id?.trim() ??
      this.parkedSessionId ??
      undefined;
    if (!sid) {
      return {
        success: false,
        error: "recycle requires an active, parked, or params.session_id session",
      };
    }
    const res = await this.request(
      "DELETE",
      `/v1/sessions/${sid}`,
      undefined,
      { query: { recycle: "true" } }
    );
    this.clearLease();
    this.clearParked();
    if (!res.ok && res.status !== 404) {
      return await this.errorResult(res, "recycle");
    }
    const data = (await res.json().catch(() => ({
      ok: true,
      recycled: true,
    }))) as Record<string, unknown>;
    return { success: true, data };
  }

  private async parkSession(): Promise<void> {
    const sid = this.sessionId;
    if (!sid) return;
    const vnc = this.vncUrl;
    const kind = this.kind;
    const seatId = this.seatId;
    const res = await this.request("DELETE", `/v1/sessions/${sid}`);
    this.parkedSessionId = sid;
    this.parkedVncUrl = vnc;
    this.parkedKind = kind;
    this.parkedSeatId = seatId;
    this.clearLease();
    if (!res.ok && res.status !== 404) {
      throw new Error(
        `park (soft release) failed (${res.status}): ${await this.readBody(res)}`
      );
    }
  }

  private applyLease(
    lease: ComputerLeaseInfo,
    fallbackKind?: ComputerSeatKind | null
  ): void {
    this.sessionId = lease.session_id;
    this.apiBase = lease.api_base;
    this.vncUrl = lease.vnc_url;
    this.expiresAt = lease.expires_at;
    this.kind = lease.kind ?? fallbackKind ?? null;
    this.seatId = lease.seat_id ?? null;
    this.workspaceId =
      lease.workspace_id != null && String(lease.workspace_id).trim()
        ? String(lease.workspace_id).trim()
        : null;
    const ws = lease.workspace_status;
    this.workspaceStatus =
      ws === "none" ||
      ws === "importing" ||
      ws === "ready" ||
      ws === "failed"
        ? ws
        : ws != null
          ? (String(ws) as ComputerWorkspaceStatus)
          : null;
    this.seatWorkMaxBytes =
      lease.seat_work_max_bytes != null &&
      Number.isFinite(lease.seat_work_max_bytes)
        ? Number(lease.seat_work_max_bytes)
        : null;
  }

  private clearLease(): void {
    this.sessionId = null;
    this.apiBase = null;
    this.vncUrl = null;
    this.expiresAt = null;
    this.kind = null;
    this.seatId = null;
    this.workspaceId = null;
    this.workspaceStatus = null;
    this.seatWorkMaxBytes = null;
  }

  private clearParked(): void {
    this.parkedSessionId = null;
    this.parkedVncUrl = null;
    this.parkedKind = null;
    this.parkedSeatId = null;
  }

  private leaseResultData(lease: ComputerLeaseInfo): Record<string, unknown> {
    return {
      session_id: lease.session_id,
      api_base: lease.api_base,
      vnc_url: lease.vnc_url,
      expires_at: lease.expires_at,
      ...(lease.kind != null ? { kind: lease.kind } : {}),
      ...(lease.seat_id != null ? { seat_id: lease.seat_id } : {}),
      ...(lease.recording != null ? { recording: lease.recording } : {}),
      ...(lease.record_video != null
        ? { record_video: lease.record_video }
        : {}),
      ...(lease.workspace_id != null
        ? { workspace_id: lease.workspace_id }
        : {}),
      ...(lease.workspace_status != null
        ? { workspace_status: lease.workspace_status }
        : {}),
      ...(lease.preserve_state != null
        ? { preserve_state: lease.preserve_state }
        : {}),
      ...(lease.seat_state_status != null
        ? { seat_state_status: lease.seat_state_status }
        : {}),
      ...(lease.seat_work_max_bytes != null
        ? { seat_work_max_bytes: lease.seat_work_max_bytes }
        : {}),
    };
  }

  /**
   * Poll heartbeat until workspace_status is ready (or failed / timeout).
   * No-op success when status is already ready / none / unset.
   */
  private async waitWorkspace(
    action: ComputerEngineAction
  ): Promise<ComputerResult> {
    const sid = this.requireSession();
    const timeoutMs = Math.max(
      0,
      action.params.timeout_ms ?? 120_000
    );
    const pollMs = Math.max(50, action.params.poll_ms ?? 500);
    const deadline = Date.now() + timeoutMs;

    const pollOnce = async (): Promise<{
      status: ComputerWorkspaceStatus | string | null;
      lease?: ComputerLeaseInfo;
      error?: string;
    }> => {
      const res = await this.request(
        "POST",
        `/v1/sessions/${sid}/heartbeat`,
        { ttl_sec: action.params.ttl_sec ?? this.defaultTtlSec }
      );
      if (!res.ok) {
        return {
          status: null,
          error: `wait_workspace heartbeat failed (${res.status}): ${await this.readBody(res)}`,
        };
      }
      const lease = (await res.json()) as ComputerLeaseInfo;
      if (lease?.session_id) {
        this.applyLease(lease);
      }
      const status =
        (lease?.workspace_status as ComputerWorkspaceStatus | string | null) ??
        this.workspaceStatus;
      return { status, lease };
    };

    let last = await pollOnce();
    if (last.error) {
      return { success: false, error: last.error };
    }
    let status = last.status;

    while (
      status === "importing" &&
      Date.now() < deadline
    ) {
      await new Promise((r) => setTimeout(r, pollMs));
      last = await pollOnce();
      if (last.error) {
        return { success: false, error: last.error };
      }
      status = last.status;
    }

    if (status === "failed") {
      return {
        success: false,
        error: "workspace import failed",
        data: {
          session_id: sid,
          workspace_id: this.workspaceId,
          workspace_status: status,
        },
      };
    }
    if (status === "importing") {
      return {
        success: false,
        error: `wait_workspace timed out after ${timeoutMs}ms (still importing)`,
        data: {
          session_id: sid,
          workspace_id: this.workspaceId,
          workspace_status: status,
        },
      };
    }

    return {
      success: true,
      data: {
        session_id: sid,
        workspace_id: this.workspaceId,
        workspace_status: status ?? this.workspaceStatus ?? "none",
        ...(last.lease ? this.leaseResultData(last.lease) : {}),
      },
    };
  }

  private resolveSessionId(action: ComputerEngineAction): string | undefined {
    return (
      this.sessionId ??
      action.params.session_id?.trim() ??
      this.parkedSessionId ??
      undefined
    );
  }

  private async workspaceExport(
    action: ComputerEngineAction
  ): Promise<ComputerResult> {
    const sid = this.resolveSessionId(action);
    if (!sid) {
      return {
        success: false,
        error:
          "workspace_export requires an active, parked, or params.session_id session",
      };
    }
    const body: Record<string, unknown> = {};
    const wid = action.params.workspace_id?.trim();
    if (wid) body.workspace_id = wid;
    if (action.params.label != null) body.label = action.params.label;
    const res = await this.request(
      "POST",
      `/v1/sessions/${encodeURIComponent(sid)}/workspace/export`,
      body
    );
    if (!res.ok) {
      return await this.errorResult(res, "workspace_export");
    }
    const data = (await res.json()) as Record<string, unknown>;
    return { success: true, data };
  }

  private async workspaceImport(
    action: ComputerEngineAction
  ): Promise<ComputerResult> {
    const sid = this.resolveSessionId(action);
    if (!sid) {
      return {
        success: false,
        error:
          "workspace_import requires an active, parked, or params.session_id session",
      };
    }
    const wid = action.params.workspace_id?.trim();
    if (!wid) {
      return {
        success: false,
        error: "workspace_import requires params.workspace_id",
      };
    }
    const body: Record<string, unknown> = { workspace_id: wid };
    if (typeof action.params.replace === "boolean") {
      body.replace = action.params.replace;
    }
    const res = await this.request(
      "POST",
      `/v1/sessions/${encodeURIComponent(sid)}/workspace/import`,
      body
    );
    if (!res.ok) {
      return await this.errorResult(res, "workspace_import");
    }
    const data = (await res.json()) as Record<string, unknown>;
    return { success: true, data };
  }

  private requireSession(): string {
    if (!this.sessionId) {
      throw new Error("no leased session; execute type=lease first");
    }
    return this.sessionId;
  }

  private async request(
    method: string,
    path: string,
    body?: unknown,
    opts?: {
      jobId?: string;
      query?: Record<string, string>;
      timeoutMs?: number;
      signal?: AbortSignal;
    }
  ): Promise<Response> {
    const headers: Record<string, string> = {
      Accept: "application/json",
    };
    if (this.token) {
      headers.Authorization = `Bearer ${this.token}`;
    }
    if (opts?.jobId) {
      headers["X-Job-Id"] = opts.jobId;
    }
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
    }
    let url = `${this.baseUrl}${path}`;
    if (opts?.query && Object.keys(opts.query).length > 0) {
      const q = new URLSearchParams(opts.query);
      url += `?${q.toString()}`;
    }
    const init: RequestInit = {
      method,
      headers,
      body: body !== undefined ? JSON.stringify(body) : undefined,
    };
    const timeoutMs = opts?.timeoutMs ?? this.timeoutMs;
    const external = opts?.signal ?? this.signal;
    if (
      (timeoutMs !== undefined && timeoutMs > 0) ||
      external !== undefined
    ) {
      const controller = new AbortController();
      let timer: ReturnType<typeof setTimeout> | undefined;
      let timedOut = false;
      const onExternalAbort = () => controller.abort(external?.reason);
      if (timeoutMs !== undefined && timeoutMs > 0) {
        timer = setTimeout(() => {
          timedOut = true;
          controller.abort();
        }, timeoutMs);
      }
      if (external) {
        if (external.aborted) {
          controller.abort(external.reason);
        } else {
          external.addEventListener("abort", onExternalAbort, { once: true });
        }
      }
      init.signal = controller.signal;
      try {
        return await this.fetchImpl(url, init);
      } catch (err) {
        if (timedOut) {
          throw new Error(
            `request timed out after ${timeoutMs}ms (${method} ${path})`
          );
        }
        throw err;
      } finally {
        if (timer !== undefined) clearTimeout(timer);
        external?.removeEventListener("abort", onExternalAbort);
      }
    }
    return this.fetchImpl(url, init);
  }

  /** Build a failure result from a non-2xx response, preserving status/code/Retry-After. */
  private async errorResult(
    res: Response,
    label: string
  ): Promise<ComputerResult> {
    const { detail, code, retryAfter } = await this.readError(res);
    const result: ComputerResult = {
      success: false,
      error: `${label} failed (${res.status}): ${detail}`,
      status: res.status,
    };
    if (code) result.code = code;
    if (retryAfter !== undefined) result.retryAfter = retryAfter;
    return result;
  }

  private async readError(res: Response): Promise<{
    detail: string;
    code?: string;
    retryAfter?: string;
  }> {
    let text: string;
    try {
      text = await res.text();
    } catch {
      text = res.statusText;
    }
    let code: string | undefined;
    try {
      const parsed = JSON.parse(text) as unknown;
      if (parsed && typeof parsed === "object") {
        const root = parsed as Record<string, unknown>;
        const detailObj =
          root.detail && typeof root.detail === "object"
            ? (root.detail as Record<string, unknown>)
            : undefined;
        const rawCode = detailObj?.code ?? root.code;
        if (typeof rawCode === "string" && rawCode.trim()) {
          code = rawCode.trim();
        }
      }
    } catch {
      /* non-JSON error body */
    }
    const retryHeader = res.headers.get("retry-after")?.trim();
    const retryAfter = retryHeader ? retryHeader : undefined;
    return { detail: text.slice(0, 500), code, retryAfter };
  }

  private async readBody(res: Response): Promise<string> {
    try {
      const text = await res.text();
      return text.slice(0, 500);
    } catch {
      return res.statusText;
    }
  }
}

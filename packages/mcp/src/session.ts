/**
 * Sticky session wrapper for `@useapron/mcp`.
 *
 * One MCP process owns one active `ComputerEngine` lease. This module adds:
 * - auto-heartbeat while leased (default on; stops on park / recycle / exit)
 * - bounded best-effort park-on-exit (≤ 2s)
 * - a small persisted state file for parked session / `job_id` reattach
 *
 * stdout is reserved for JSON-RPC: logs go to stderr only and never include
 * the bearer token.
 */
import { createHash, randomBytes } from "node:crypto";
import {
  chmodSync,
  mkdirSync,
  readFileSync,
  renameSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import {
  ComputerEngine,
  type ComputerActionParams,
  type ComputerActionPayload,
  type ComputerEngineAction,
  type ComputerResult,
  type ComputerSeatKind,
  type ComputerUtilityPayload,
  type ComputerWorkspaceStatus,
} from "@useapron/client";

export const DEFAULT_AGENT_ID = "apron-mcp";
export const DEFAULT_TTL_SEC = 600;
export const DEFAULT_HEARTBEAT_FLOOR_MS = 1_000;
export const DEFAULT_PARK_ON_EXIT_TIMEOUT_MS = 2_000;
export const MAX_PARK_ON_EXIT_TIMEOUT_MS = 2_000;
export const DEFAULT_WORKSPACE_WAIT_TIMEOUT_MS = 30_000;
export const MAX_WORKSPACE_WAIT_TIMEOUT_MS = 120_000;
export const DEFAULT_WORKSPACE_PROGRESS_SLICE_MS = 1_000;
export const STATE_FILE_VERSION = 1;
export type ExitPolicy = "park" | "recycle" | "none";
export type SeatStateStatus = "none" | "restoring" | "ready" | "error";
export const DEFAULT_ON_EXIT_POLICY: ExitPolicy = "park";

/** Random per-process job id (isolates this host process from other conversations). */
export function generateProcessJobId(): string {
  return `mcp-${randomBytes(8).toString("hex")}`;
}

/**
 * Structural subset of `ComputerEngine` used by `StickySession`, so tests can
 * inject a lightweight fake, while a real `ComputerEngine` satisfies it.
 */
export interface StickySessionEngine {
  execute(action: ComputerEngineAction): Promise<ComputerResult>;
  getSessionId?(): string | null;
  getVncUrl?(): string | null;
  getKind?(): ComputerSeatKind | null;
  getSeatId?(): string | null;
  getWorkspaceId?(): string | null;
  getWorkspaceStatus?(): ComputerWorkspaceStatus | null;
  getSeatWorkMaxBytes?(): number | null;
  getParkedSessionId?(): string | null;
  createWorkspace?(opts?: { label?: string }): Promise<ComputerResult>;
  listWorkspaces?(): Promise<ComputerResult>;
  getWorkspace?(workspaceId: string): Promise<ComputerResult>;
  forkWorkspace?(
    workspaceId: string,
    opts?: { label?: string }
  ): Promise<ComputerResult>;
}

export interface StickySessionOptions {
  /** Gateway origin; defaults to `COMPUTER_GATEWAY_URL`. */
  gatewayUrl?: string;
  /** Bearer token; defaults to `COMPUTER_API_TOKEN`. Never persisted/logged. */
  token?: string;
  /** Default `agent_id` on lease; default `apron-mcp`. */
  agentId?: string;
  /** Stable `job_id` used for reattach when lease params omit it (default: random per-process id, or `APRON_JOB_ID`). */
  jobId?: string;
  /** Default lease TTL seconds (default 600). */
  defaultTtlSec?: number;
  /** Auto-heartbeat while leased (default on; `APRON_AUTO_HEARTBEAT=0` disables). */
  autoHeartbeat?: boolean;
  /** Fixed heartbeat interval in ms (tests); otherwise max(ttl/3, floor). */
  heartbeatIntervalMs?: number;
  /** Minimum derived heartbeat interval in ms (default 1000). */
  heartbeatFloorMs?: number;
  /** Hard exit-release bound in ms (default/cap 2000). */
  parkOnExitTimeoutMs?: number;
  /** Exit policy (`APRON_ON_EXIT`): park (default) | recycle | none. Phone seats always recycle. */
  onExitPolicy?: ExitPolicy;
  /** Directory for persisted parked state; defaults to `APRON_STATE_DIR` or `~/.apron/mcp`. */
  stateDir?: string;
  /** Explicit persisted state file path (overrides `stateDir`). */
  stateFile?: string;
  /** Inject a fake/real engine for tests. */
  engine?: StickySessionEngine;
  /** Inject fetch used to construct the real `ComputerEngine`. */
  fetch?: typeof fetch;
  /** Clock injection for deterministic state timestamps. */
  now?: () => number;
  /** Log sink; defaults to `console.error` (stdout is JSON-RPC). */
  log?: (message: string) => void;
}

export interface StickyLeaseOptions {
  kind?: ComputerSeatKind;
  seatId?: string;
  jobId?: string;
  agentId?: string;
  ttlSec?: number;
  record?: boolean;
  recordVideo?: boolean;
  workspaceId?: string;
  workspaceAutoExport?: boolean;
  preserveState?: boolean;
  seatWorkMaxBytes?: number;
}

export interface StickyAcquireOptions {
  sessionId?: string;
  ttlSec?: number;
  agentId?: string;
}

export interface StickyHeartbeatOptions {
  ttlSec?: number;
}

export interface StickyRecycleOptions {
  sessionId?: string;
}

export interface WorkspaceWaitProgress {
  session_id: string;
  elapsed_ms: number;
  timeout_ms: number;
  workspace_status: ComputerWorkspaceStatus | null;
}

export interface StickyWorkspaceWaitOptions {
  timeoutMs?: number;
  pollMs?: number;
  /** Best-effort progress callback; when set, waits in bounded slices. */
  onProgress?: (update: WorkspaceWaitProgress) => void | Promise<void>;
}

export interface StickyWorkspaceLabelOptions {
  label?: string;
}

export interface StickyLeaseRecord {
  session_id: string;
  api_base: string | null;
  vnc_url: string | null;
  expires_at: string | null;
  kind: ComputerSeatKind | null;
  seat_id: string | null;
  recording: boolean | null;
  record_video: boolean | null;
  workspace_id: string | null;
  workspace_status: ComputerWorkspaceStatus | null;
  preserve_state: boolean | null;
  seat_state_status: SeatStateStatus | null;
  seat_work_max_bytes: number | null;
  agent_id: string;
  job_id: string;
}

export interface StickyParkedRecord {
  session_id: string;
  kind: ComputerSeatKind | null;
  seat_id: string | null;
  vnc_url: string | null;
  agent_id: string;
  job_id: string;
}

export interface PersistedSessionState {
  version: number;
  gateway_url: string;
  agent_id: string;
  job_id: string;
  parked_session_id: string;
  kind: ComputerSeatKind | null;
  seat_id: string | null;
  updated_at: string;
}

export interface StickySessionStatus {
  leased: boolean;
  session_id: string | null;
  kind: ComputerSeatKind | null;
  seat_id: string | null;
  vnc_url: string | null;
  expires_at: string | null;
  recording: boolean | null;
  record_video: boolean | null;
  workspace_id: string | null;
  workspace_status: ComputerWorkspaceStatus | null;
  preserve_state: boolean | null;
  seat_state_status: SeatStateStatus | null;
  seat_work_max_bytes: number | null;
  parked_session_id: string | null;
  gateway_url: string;
  agent_id: string;
  job_id: string;
  auto_heartbeat: boolean;
}

export interface ParkOnExitResult {
  parked: boolean;
  timedOut: boolean;
  error?: string;
}

export interface ReleaseOnExitResult {
  policy: ExitPolicy;
  action: ExitPolicy;
  released: boolean;
  timedOut: boolean;
  error?: string;
}

export function parseOnExitPolicy(value: string | undefined): ExitPolicy {
  const normalized = (value ?? "").trim().toLowerCase();
  if (normalized === "recycle" || normalized === "none" || normalized === "park") {
    return normalized;
  }
  return DEFAULT_ON_EXIT_POLICY;
}

function normalizeGatewayUrl(value: string | undefined): string {
  return (value ?? "").trim().replace(/\/+$/, "");
}

function parseAutoHeartbeatEnv(value: string | undefined): boolean {
  if (value == null) return true;
  const normalized = value.trim().toLowerCase();
  return !["0", "false", "off", "no"].includes(normalized);
}

function normalizeTtl(value: number | undefined, fallback: number): number {
  if (value != null && Number.isFinite(value) && value >= 1) {
    return Math.trunc(value);
  }
  return fallback;
}

function clampParkOnExitTimeout(value: number): number {
  if (!Number.isFinite(value)) return DEFAULT_PARK_ON_EXIT_TIMEOUT_MS;
  return Math.min(
    Math.max(1, Math.trunc(value)),
    MAX_PARK_ON_EXIT_TIMEOUT_MS
  );
}

/** Default 30s wait for workspace import; clamp longer requests to 120s. */
export function resolveWorkspaceWaitTimeout(value: number | undefined): number {
  if (value == null || !Number.isFinite(value) || value <= 0) {
    return DEFAULT_WORKSPACE_WAIT_TIMEOUT_MS;
  }
  return Math.min(Math.trunc(value), MAX_WORKSPACE_WAIT_TIMEOUT_MS);
}

function resolveWorkspacePollMs(timeoutMs: number, value?: number): number {
  if (value != null && Number.isFinite(value) && value > 0) {
    return Math.trunc(value);
  }
  // 500ms default, shortened for tiny wait bounds so callers do not oversleep.
  return Math.min(500, Math.max(50, timeoutMs));
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object"
    ? (value as Record<string, unknown>)
    : null;
}

function stringField(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

function numberField(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function booleanField(value: unknown): boolean | null {
  return typeof value === "boolean" ? value : null;
}

function kindField(value: unknown): ComputerSeatKind | null {
  return value === "desktop" || value === "phone" ? value : null;
}

function workspaceStatusField(value: unknown): ComputerWorkspaceStatus | null {
  return value === "none" ||
    value === "importing" ||
    value === "ready" ||
    value === "failed"
    ? value
    : null;
}

function seatStateStatusField(value: unknown): SeatStateStatus | null {
  return value === "none" ||
    value === "restoring" ||
    value === "ready" ||
    value === "error"
    ? value
    : null;
}

/**
 * Strip per-lease watch credentials (`token`, `expires_at`) from a parked
 * `vnc_url`. The gateway revokes the view token on park, so a parked session
 * must never surface the stale credential; all other query params stay intact.
 */
function stripParkedVncCredentials(url: string | null): string | null {
  if (!url) return url;
  const hashIndex = url.indexOf("#");
  const base = hashIndex >= 0 ? url.slice(0, hashIndex) : url;
  const hash = hashIndex >= 0 ? url.slice(hashIndex) : "";
  const queryIndex = base.indexOf("?");
  if (queryIndex < 0) return url;
  const path = base.slice(0, queryIndex);
  const params = base
    .slice(queryIndex + 1)
    .split("&")
    .filter((part) => {
      if (!part) return false;
      const rawKey = part.split("=", 1)[0] ?? "";
      let key = rawKey;
      try {
        key = decodeURIComponent(rawKey);
      } catch {
        /* keep the raw key when it is not valid percent-encoding */
      }
      return key !== "token" && key !== "expires_at";
    });
  return `${path}${params.length ? `?${params.join("&")}` : ""}${hash}`;
}

function stateFileKey(gatewayUrl: string, jobId: string): string {
  return createHash("sha256")
    .update(`${gatewayUrl}|${jobId}`)
    .digest("hex")
    .slice(0, 16);
}

/** Atomic JSON write with 0600 permissions (parent dir created 0700). */
function writeJsonAtomic(filePath: string, value: unknown): void {
  const dir = dirname(filePath);
  mkdirSync(dir, { recursive: true, mode: 0o700 });
  const tmpPath = `${filePath}.${process.pid}.${randomBytes(6).toString("hex")}.tmp`;
  try {
    writeFileSync(tmpPath, `${JSON.stringify(value, null, 2)}\n`, {
      encoding: "utf8",
      mode: 0o600,
    });
    chmodSync(tmpPath, 0o600);
    renameSync(tmpPath, filePath);
  } catch (error) {
    try {
      unlinkSync(tmpPath);
    } catch {
      /* best-effort cleanup */
    }
    throw error;
  }
}

export class StickySession {
  private readonly gatewayUrl: string;
  private readonly token?: string;
  private readonly agentId: string;
  private readonly defaultJobId: string;
  private readonly defaultTtlSec: number;
  private readonly autoHeartbeatEnabled: boolean;
  private readonly heartbeatIntervalOverride?: number;
  private readonly heartbeatFloorMs: number;
  private readonly parkOnExitTimeoutMs: number;
  private readonly onExitPolicy: ExitPolicy;
  private readonly stableDefaultJobId: boolean;
  private readonly stateDir: string;
  private readonly explicitStateFile?: string;
  private readonly logger: (message: string) => void;
  private readonly now: () => number;
  private readonly fetchImpl?: typeof fetch;
  private readonly injectedEngine: StickySessionEngine | null;

  private engineInstance: ComputerEngine | null = null;
  private active: StickyLeaseRecord | null = null;
  private lastLease: StickyLeaseRecord | null = null;
  private parked: StickyParkedRecord | null = null;
  private persisted: PersistedSessionState | null = null;
  private activeTtlSec: number;
  private heartbeatTimer: ReturnType<typeof setTimeout> | null = null;
  private heartbeatGeneration = 0;

  constructor(options: StickySessionOptions = {}) {
    this.gatewayUrl = normalizeGatewayUrl(
      options.gatewayUrl ?? process.env.COMPUTER_GATEWAY_URL
    );
    this.token = options.token ?? process.env.COMPUTER_API_TOKEN;
    this.agentId = options.agentId?.trim() || DEFAULT_AGENT_ID;
    const explicitJobId =
      options.jobId?.trim() || process.env.APRON_JOB_ID?.trim();
    this.stableDefaultJobId = Boolean(explicitJobId);
    this.defaultJobId = explicitJobId || generateProcessJobId();
    this.defaultTtlSec = normalizeTtl(options.defaultTtlSec, DEFAULT_TTL_SEC);
    this.activeTtlSec = this.defaultTtlSec;
    this.autoHeartbeatEnabled =
      options.autoHeartbeat ??
      parseAutoHeartbeatEnv(process.env.APRON_AUTO_HEARTBEAT);
    const interval = options.heartbeatIntervalMs;
    this.heartbeatIntervalOverride =
      interval != null && Number.isFinite(interval) && interval > 0
        ? interval
        : undefined;
    const floor = options.heartbeatFloorMs;
    this.heartbeatFloorMs =
      floor != null && Number.isFinite(floor) && floor > 0
        ? floor
        : DEFAULT_HEARTBEAT_FLOOR_MS;
    this.parkOnExitTimeoutMs = clampParkOnExitTimeout(
      options.parkOnExitTimeoutMs ?? DEFAULT_PARK_ON_EXIT_TIMEOUT_MS
    );
    this.onExitPolicy =
      options.onExitPolicy ?? parseOnExitPolicy(process.env.APRON_ON_EXIT);
    this.logger = options.log ?? ((message) => console.error(message));
    this.now = options.now ?? (() => Date.now());
    this.fetchImpl = options.fetch;
    this.injectedEngine = options.engine ?? null;

    this.stateDir =
      options.stateDir?.trim() ||
      process.env.APRON_STATE_DIR?.trim() ||
      join(homedir(), ".apron", "mcp");
    this.explicitStateFile = options.stateFile?.trim() || undefined;
    // Per-process ids are not persisted; only an explicit stable job id resumes.
    this.persisted = this.stableDefaultJobId
      ? this.readPersistedState(this.stateFileFor(this.defaultJobId))
      : null;
  }

  private stateFileFor(jobId: string): string {
    return (
      this.explicitStateFile ??
      join(
        this.stateDir,
        `session-${stateFileKey(this.gatewayUrl, jobId)}.json`
      )
    );
  }

  private shouldPersistJobId(jobId: string): boolean {
    return this.stableDefaultJobId || jobId !== this.defaultJobId;
  }

  getOnExitPolicy(): ExitPolicy {
    return this.onExitPolicy;
  }

  getGatewayUrl(): string {
    return this.gatewayUrl;
  }

  getAgentId(): string {
    return this.agentId;
  }

  getDefaultJobId(): string {
    return this.defaultJobId;
  }

  getStateFilePath(): string {
    const jobId =
      this.active?.job_id ??
      this.parked?.job_id ??
      this.persisted?.job_id ??
      this.defaultJobId;
    return this.stateFileFor(jobId);
  }

  isAutoHeartbeatEnabled(): boolean {
    return this.autoHeartbeatEnabled;
  }

  getActiveSessionId(): string | null {
    return this.active?.session_id ?? null;
  }

  /** Alias for {@link getActiveSessionId}. */
  getSessionId(): string | null {
    return this.getActiveSessionId();
  }

  hasActiveLease(): boolean {
    return this.active !== null;
  }

  getLeaseInfo(): StickyLeaseRecord | null {
    return this.active ? { ...this.active } : null;
  }

  getLastLeaseInfo(): StickyLeaseRecord | null {
    return this.lastLease ? { ...this.lastLease } : null;
  }

  /** Parked session id (in-memory after park, or persisted from a previous process). */
  getParkedSessionId(): string | null {
    if (this.active) return null;
    return this.parked?.session_id ?? this.persisted?.parked_session_id ?? null;
  }

  getKind(): ComputerSeatKind | null {
    return (
      this.active?.kind ??
      this.parked?.kind ??
      this.persisted?.kind ??
      this.engineGetters()?.getKind?.() ??
      null
    );
  }

  getSeatId(): string | null {
    return (
      this.active?.seat_id ??
      this.parked?.seat_id ??
      this.persisted?.seat_id ??
      this.engineGetters()?.getSeatId?.() ??
      null
    );
  }

  getVncUrl(): string | null {
    if (this.active?.vnc_url) return this.active.vnc_url;
    return stripParkedVncCredentials(
      this.parked?.vnc_url ??
        this.engineGetters()?.getVncUrl?.() ??
        null
    );
  }

  getStatus(): StickySessionStatus {
    return {
      leased: this.active !== null,
      session_id: this.active?.session_id ?? null,
      kind: this.getKind(),
      seat_id: this.getSeatId(),
      vnc_url: this.getVncUrl(),
      expires_at: this.active?.expires_at ?? null,
      recording: this.active?.recording ?? null,
      record_video: this.active?.record_video ?? null,
      workspace_id: this.active?.workspace_id ?? null,
      workspace_status: this.active?.workspace_status ?? null,
      preserve_state: this.active?.preserve_state ?? null,
      seat_state_status: this.active?.seat_state_status ?? null,
      seat_work_max_bytes: this.active?.seat_work_max_bytes ?? null,
      parked_session_id: this.getParkedSessionId(),
      gateway_url: this.gatewayUrl,
      agent_id: this.agentId,
      job_id: this.active?.job_id ?? this.defaultJobId,
      auto_heartbeat: this.autoHeartbeatEnabled,
    };
  }

  /** Lease a seat; `job_id` defaults to this process's random id (or explicit stable id). */
  async lease(options: StickyLeaseOptions = {}): Promise<ComputerResult> {
    if (this.active) {
      return {
        success: false,
        error: `already leased session ${this.active.session_id}; park or recycle first`,
      };
    }
    this.stopHeartbeat();
    const agentId = options.agentId?.trim() || this.agentId;
    const jobId = options.jobId?.trim() || this.defaultJobId;
    const ttlSec = normalizeTtl(options.ttlSec, this.defaultTtlSec);
    const params: ComputerActionParams & { preserve_state?: boolean } = {
      agent_id: agentId,
      job_id: jobId,
      ttl_sec: ttlSec,
    };
    if (options.kind) params.kind = options.kind;
    const seatId = options.seatId?.trim();
    if (seatId) params.seat_id = seatId;
    if (typeof options.record === "boolean") params.record = options.record;
    if (typeof options.recordVideo === "boolean") {
      params.record_video = options.recordVideo;
    }
    const workspaceId = options.workspaceId?.trim();
    if (workspaceId) params.workspace_id = workspaceId;
    if (typeof options.workspaceAutoExport === "boolean") {
      params.workspace_auto_export = options.workspaceAutoExport;
    }
    if (typeof options.preserveState === "boolean") {
      params.preserve_state = options.preserveState;
    }
    if (
      options.seatWorkMaxBytes != null &&
      Number.isFinite(options.seatWorkMaxBytes) &&
      options.seatWorkMaxBytes >= 1
    ) {
      params.seat_work_max_bytes = Math.trunc(options.seatWorkMaxBytes);
    }

    const result = await this.execute({ type: "lease", params });
    if (!result.success) return result;

    const data = asRecord(result.data);
    const sessionId =
      stringField(data?.session_id) ??
      this.engineGetters()?.getSessionId?.() ??
      null;
    if (!sessionId) {
      return {
        success: false,
        error: "lease succeeded without a session_id in the gateway response",
      };
    }
    const record = this.buildLeaseRecord(sessionId, data, {
      agentId,
      jobId,
      fallbackKind: options.kind ?? null,
      previous: null,
    });
    this.active = record;
    this.lastLease = record;
    this.parked = null;
    this.activeTtlSec = ttlSec;
    if (this.autoHeartbeatEnabled) {
      this.startHeartbeat();
    } else {
      this.stopHeartbeat();
    }
    return result;
  }

  /**
   * Re-lease a parked seat. Uses the explicit id, then the engine's parked id,
   * then the persisted parked id from a previous process.
   */
  async acquire(options: StickyAcquireOptions = {}): Promise<ComputerResult> {
    if (this.active) {
      return {
        success: false,
        error: `already leased session ${this.active.session_id}; park or recycle first`,
      };
    }
    this.stopHeartbeat();
    const persisted =
      (this.stableDefaultJobId
        ? this.readPersistedState(this.stateFileFor(this.defaultJobId))
        : null) ?? this.persisted;
    const sessionId =
      options.sessionId?.trim() ||
      this.parked?.session_id ||
      this.engineGetters()?.getParkedSessionId?.() ||
      persisted?.parked_session_id ||
      null;
    if (!sessionId) {
      return {
        success: false,
        error: "acquire requires a session id or a persisted parked session",
      };
    }
    const agentId = options.agentId?.trim() || this.agentId;
    const ttlSec = normalizeTtl(options.ttlSec, this.defaultTtlSec);
    const result = await this.execute({
      type: "acquire",
      params: { session_id: sessionId, agent_id: agentId, ttl_sec: ttlSec },
    });
    if (!result.success) return result;

    const data = asRecord(result.data);
    const record = this.buildLeaseRecord(
      stringField(data?.session_id) ?? sessionId,
      data,
      {
        agentId,
        jobId:
          this.parked?.job_id ?? persisted?.job_id ?? this.defaultJobId,
        fallbackKind: this.parked?.kind ?? persisted?.kind ?? null,
        fallbackVncUrl: this.parked?.vnc_url ?? null,
        previous: null,
      }
    );
    this.active = record;
    this.lastLease = record;
    this.parked = null;
    this.activeTtlSec = ttlSec;
    if (this.autoHeartbeatEnabled) {
      this.startHeartbeat();
    } else {
      this.stopHeartbeat();
    }
    return result;
  }

  /** Manual heartbeat (auto-heartbeat already runs by default while leased). */
  async heartbeat(
    options: StickyHeartbeatOptions = {}
  ): Promise<ComputerResult> {
    if (!this.active) {
      return { success: false, error: "no active lease; lease or acquire first" };
    }
    const ttlSec = normalizeTtl(options.ttlSec, this.activeTtlSec);
    if (options.ttlSec != null) this.activeTtlSec = ttlSec;
    const result = await this.executeHeartbeat(ttlSec);
    if (result.success && this.active) this.rescheduleHeartbeat();
    return result;
  }

  /** Screenshot the active seat (`GET …/screenshot`); data carries base64 `image`. */
  async screenshot(options: { maxWidth?: number; scale?: number } = {}): Promise<ComputerResult> {
    if (!this.active) {
      return {
        success: false,
        error: "no active lease; call apron_lease first",
      };
    }
    const params: Record<string, unknown> = {};
    if (options.maxWidth != null && Number.isFinite(options.maxWidth)) {
      params.max_width = Math.max(1, Math.min(8192, Math.trunc(options.maxWidth)));
    }
    if (
      options.scale != null &&
      Number.isFinite(options.scale) &&
      options.scale > 0 &&
      options.scale <= 1
    ) {
      params.scale = options.scale;
    }
    return this.execute({ type: "screenshot", params: params as never });
  }

  /**
   * Phone observe: screenshot + trimmed UIAutomator tree (`GET …/observe`).
   * Desktop seats return the client's clear 404 phone-only failure.
   */
  async observe(maxElements?: number): Promise<ComputerResult> {
    if (!this.active) {
      return {
        success: false,
        error: "no active lease; call apron_lease first",
      };
    }
    const params: ComputerActionParams = {};
    if (maxElements != null && Number.isFinite(maxElements)) {
      params.max_elements = Math.trunc(maxElements);
    }
    return this.execute({ type: "observe", params });
  }

  /** Forward one action payload to the active seat (`POST …/action`). */
  async action(payload: ComputerActionPayload): Promise<ComputerResult> {
    if (!this.active) {
      return {
        success: false,
        error: "no active lease; call apron_lease first",
      };
    }
    return this.execute({ type: "action", params: { action: payload } });
  }

  /** Run a desktop Kimoyo utility on the active seat (`POST …/utility`). */
  async utility(payload: ComputerUtilityPayload): Promise<ComputerResult> {
    if (!this.active) {
      return {
        success: false,
        error: "no active lease; call apron_lease first",
      };
    }
    return this.execute({ type: "utility", params: { utility: payload } });
  }

  /**
   * Poll the active lease until `workspace_status` leaves `importing` (bounded).
   * Keeps the sticky lease record in sync with the gateway response. With
   * `onProgress`, runs the wait in bounded slices and reports each slice.
   */
  async waitWorkspace(
    options: StickyWorkspaceWaitOptions = {}
  ): Promise<ComputerResult> {
    if (!this.active) {
      return {
        success: false,
        error: "no active lease; call apron_lease first",
      };
    }
    const timeoutMs = resolveWorkspaceWaitTimeout(options.timeoutMs);
    const pollMs = resolveWorkspacePollMs(timeoutMs, options.pollMs);
    const onProgress = options.onProgress;
    if (!onProgress) {
      return this.waitWorkspaceSlice(timeoutMs, pollMs);
    }

    const current = this.active;
    const startedAt = Date.now();
    const deadline = startedAt + timeoutMs;
    const emit = async (
      status: ComputerWorkspaceStatus | null
    ): Promise<void> => {
      try {
        await onProgress({
          session_id: current.session_id,
          elapsed_ms: Math.max(0, Date.now() - startedAt),
          timeout_ms: timeoutMs,
          workspace_status: status,
        });
      } catch {
        /* progress is advisory; keep waiting */
      }
    };

    await emit(current.workspace_status);
    let last: ComputerResult | null = null;
    while (Date.now() < deadline) {
      const remaining = deadline - Date.now();
      const sliceMs = Math.min(
        remaining,
        Math.max(pollMs, DEFAULT_WORKSPACE_PROGRESS_SLICE_MS)
      );
      last = await this.waitWorkspaceSlice(sliceMs, pollMs);
      const status = this.active?.workspace_status ?? null;
      await emit(status);
      if (last.success) return last;
      // Only a slice timeout while still importing keeps the overall wait alive;
      // heartbeat/transport failures and `failed` return immediately.
      if (
        status !== "importing" ||
        asRecord(last.data)?.workspace_status !== "importing"
      ) {
        return last;
      }
    }

    if (
      last &&
      !last.success &&
      asRecord(last.data)?.workspace_status === "importing"
    ) {
      return {
        success: false,
        error: `wait_workspace timed out after ${timeoutMs}ms (still importing)`,
        data: last.data,
      };
    }
    return (
      last ?? {
        success: false,
        error: `wait_workspace timed out after ${timeoutMs}ms (still importing)`,
      }
    );
  }

  /** One bounded `wait_workspace` engine call, merging the lease record. */
  private async waitWorkspaceSlice(
    timeoutMs: number,
    pollMs: number
  ): Promise<ComputerResult> {
    const current = this.active;
    if (!current) {
      return {
        success: false,
        error: "no active lease; call apron_lease first",
      };
    }
    const result = await this.execute({
      type: "wait_workspace",
      params: { timeout_ms: timeoutMs, poll_ms: pollMs },
    });
    if (this.active && this.active.session_id === current.session_id) {
      const updated = this.buildLeaseRecord(
        current.session_id,
        asRecord(result.data),
        {
          agentId: current.agent_id,
          jobId: current.job_id,
          fallbackKind: current.kind,
          fallbackVncUrl: current.vnc_url,
          previous: this.active,
        }
      );
      this.active = updated;
      this.lastLease = updated;
    }
    return result;
  }

  /** Reset the active seat's browser/session state (lease stays held). */
  async reset(): Promise<ComputerResult> {
    if (!this.active) {
      return {
        success: false,
        error: "no active lease; call apron_lease first",
      };
    }
    return this.execute({ type: "reset", params: {} });
  }

  /** Create a durable workspace (`POST /v1/workspaces`); no lease required. */
  async createWorkspace(
    options: StickyWorkspaceLabelOptions = {}
  ): Promise<ComputerResult> {
    const label = options.label;
    return this.callEngineWorkspace("createWorkspace", (engine) =>
      engine.createWorkspace?.(label !== undefined ? { label } : undefined)
    );
  }

  /** List durable workspaces (`GET /v1/workspaces`); no lease required. */
  async listWorkspaces(): Promise<ComputerResult> {
    return this.callEngineWorkspace("listWorkspaces", (engine) =>
      engine.listWorkspaces?.()
    );
  }

  /** Fetch one workspace manifest; no lease required. */
  async getWorkspace(workspaceId: string): Promise<ComputerResult> {
    const wid = workspaceId?.trim();
    if (!wid) {
      return { success: false, error: "getWorkspace requires workspaceId" };
    }
    return this.callEngineWorkspace("getWorkspace", (engine) =>
      engine.getWorkspace?.(wid)
    );
  }

  /** Eager-copy a workspace into a new id; no lease required. */
  async forkWorkspace(
    workspaceId: string,
    options: StickyWorkspaceLabelOptions = {}
  ): Promise<ComputerResult> {
    const wid = workspaceId?.trim();
    if (!wid) {
      return { success: false, error: "forkWorkspace requires workspaceId" };
    }
    const label = options.label;
    return this.callEngineWorkspace("forkWorkspace", (engine) =>
      engine.forkWorkspace?.(wid, label !== undefined ? { label } : undefined)
    );
  }

  /** Mirror the active seat's work dir into a workspace (prunes absent paths). */
  async workspaceExport(workspaceId: string): Promise<ComputerResult> {
    if (!this.active) {
      return {
        success: false,
        error: "no active lease; call apron_lease first",
      };
    }
    const wid = workspaceId?.trim();
    if (!wid) {
      return {
        success: false,
        error: "workspace_export requires workspaceId",
      };
    }
    return this.execute({
      type: "workspace_export",
      params: { workspace_id: wid },
    });
  }

  /** Import a durable workspace into the active seat's work dir (replace). */
  async workspaceImport(workspaceId: string): Promise<ComputerResult> {
    if (!this.active) {
      return {
        success: false,
        error: "no active lease; call apron_lease first",
      };
    }
    const wid = workspaceId?.trim();
    if (!wid) {
      return {
        success: false,
        error: "workspace_import requires workspaceId",
      };
    }
    return this.execute({
      type: "workspace_import",
      params: { workspace_id: wid },
    });
  }

  /** Soft park: stop heartbeat, keep the seat warm, persist the parked id. */
  async park(): Promise<ComputerResult> {
    this.stopHeartbeat();
    const active = this.active;
    if (!active) {
      return {
        success: true,
        data: { ok: true, parked: false, session_id: this.getParkedSessionId() },
      };
    }
    const result = await this.execute({ type: "release", params: {} });
    if (!result.success) {
      if (this.active && this.autoHeartbeatEnabled) this.startHeartbeat();
      return result;
    }
    this.markParked(active, result);
    return result;
  }

  /** Alias for {@link park} matching the client action name (`release`). */
  async release(): Promise<ComputerResult> {
    return this.park();
  }

  /** Hard wipe + free; clears the persisted parked state file. */
  async recycle(options: StickyRecycleOptions = {}): Promise<ComputerResult> {
    this.stopHeartbeat();
    const active = this.active;
    const persisted = this.persisted;
    const sessionId =
      active?.session_id ??
      options.sessionId?.trim() ??
      this.parked?.session_id ??
      persisted?.parked_session_id ??
      undefined;
    const params: ComputerActionParams = {};
    if (sessionId) params.session_id = sessionId;
    const result = await this.execute({ type: "recycle", params });
    if (result.success) {
      const jobId = active?.job_id ?? this.parked?.job_id;
      this.active = null;
      this.parked = null;
      this.clearPersistedState(jobId);
    } else if (active && this.autoHeartbeatEnabled) {
      this.startHeartbeat();
    }
    return result;
  }

  /**
   * Apply the exit policy (park | recycle | none), bounded to ≤ 2s. Phone
   * seats always recycle. Never throws or waits on an unreachable gateway; a
   * late response cannot mutate state.
   */
  async releaseOnExit(
    timeoutMs: number = this.parkOnExitTimeoutMs
  ): Promise<ReleaseOnExitResult> {
    const bound = clampParkOnExitTimeout(timeoutMs);
    this.stopHeartbeat();
    const active = this.active;
    const policy = this.onExitPolicy;
    if (!active) {
      return { policy, action: policy, released: false, timedOut: false };
    }
    const action: ExitPolicy =
      active.kind === "phone" ? "recycle" : policy;
    if (action === "none") {
      return { policy, action: "none", released: false, timedOut: false };
    }
    const outcome = await this.runBoundedRelease(action, active, bound);
    return {
      policy,
      action,
      released: outcome.ok,
      timedOut: outcome.timedOut,
      ...(outcome.error ? { error: outcome.error } : {}),
    };
  }

  /**
   * Best-effort park for process exit, bounded to ≤ 2s. Kept for callers that
   * explicitly want park regardless of `APRON_ON_EXIT`.
   */
  async parkOnExit(
    timeoutMs: number = this.parkOnExitTimeoutMs
  ): Promise<ParkOnExitResult> {
    const bound = clampParkOnExitTimeout(timeoutMs);
    this.stopHeartbeat();
    const active = this.active;
    if (!active) return { parked: false, timedOut: false };
    const outcome = await this.runBoundedRelease("park", active, bound);
    return {
      parked: outcome.ok,
      timedOut: outcome.timedOut,
      ...(outcome.error ? { error: outcome.error } : {}),
    };
  }

  private async runBoundedRelease(
    action: "park" | "recycle",
    active: StickyLeaseRecord,
    bound: number
  ): Promise<{ ok: boolean; timedOut: boolean; error?: string }> {
    const label = action === "park" ? "park-on-exit" : "recycle-on-exit";
    let timedOut = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const timeoutPromise = new Promise<{ timedOut: true }>((resolve) => {
      timer = setTimeout(() => {
        timedOut = true;
        resolve({ timedOut: true });
      }, bound);
    });

    const params: ComputerActionParams =
      action === "recycle" ? { session_id: active.session_id } : {};
    const releasePromise = this.execute({
      type: action === "recycle" ? "recycle" : "release",
      params,
    }).then(
      (result) => {
        if (timedOut) return { result, skipped: true };
        if (result.success) {
          if (action === "park") {
            this.markParked(active, result);
          } else {
            this.active = null;
            this.parked = null;
            this.clearPersistedState(active.job_id);
          }
        }
        return { result, skipped: false };
      },
      (error: unknown) => ({
        result: {
          success: false,
          error: error instanceof Error ? error.message : String(error),
        },
        skipped: timedOut,
      })
    );

    try {
      const outcome = await Promise.race([
        releasePromise.then((value) => ({ kind: "result" as const, value })),
        timeoutPromise.then((value) => ({ kind: "timeout" as const, value })),
      ]);
      if (outcome.kind === "timeout") {
        this.log(
          `[apron-mcp] ${label} timed out after ${bound}ms for session ${active.session_id}`
        );
        return { ok: false, timedOut: true };
      }
      if (outcome.value.skipped) {
        return { ok: false, timedOut: true };
      }
      if (!outcome.value.result.success) {
        const error =
          outcome.value.result.error ??
          (action === "park" ? "park failed" : "recycle failed");
        this.log(
          `[apron-mcp] ${label} failed for session ${active.session_id}: ${error}`
        );
        return { ok: false, timedOut: false, error };
      }
      return { ok: true, timedOut: false };
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      this.log(
        `[apron-mcp] ${label} failed for session ${active.session_id}: ${message}`
      );
      return { ok: false, timedOut: false, error: message };
    } finally {
      timedOut = true;
      if (timer !== undefined) clearTimeout(timer);
    }
  }

  /** Start (or restart) the auto-heartbeat timer when enabled and leased. */
  startHeartbeat(): void {
    if (!this.autoHeartbeatEnabled || !this.active) return;
    this.heartbeatGeneration += 1;
    this.scheduleHeartbeat();
  }

  /** Stop the auto-heartbeat timer; no callback fires after this returns. */
  stopHeartbeat(): void {
    this.heartbeatGeneration += 1;
    this.clearHeartbeatTimer();
  }

  private engineGetters(): StickySessionEngine | null {
    return this.injectedEngine ?? this.engineInstance;
  }

  private getEngine(): StickySessionEngine {
    if (this.injectedEngine) return this.injectedEngine;
    if (!this.engineInstance) {
      if (!this.gatewayUrl) {
        throw new Error(
          "StickySession requires gatewayUrl or COMPUTER_GATEWAY_URL"
        );
      }
      this.engineInstance = new ComputerEngine({
        baseUrl: this.gatewayUrl,
        token: this.token,
        agentId: this.agentId,
        defaultTtlSec: this.defaultTtlSec,
        fetch: this.fetchImpl,
      });
    }
    return this.engineInstance;
  }

  private async execute(
    action: ComputerEngineAction
  ): Promise<ComputerResult> {
    try {
      return await this.getEngine().execute(action);
    } catch (error) {
      return {
        success: false,
        error: error instanceof Error ? error.message : String(error),
      };
    }
  }

  private async callEngineWorkspace(
    name: string,
    invoke: (engine: StickySessionEngine) => Promise<ComputerResult> | undefined
  ): Promise<ComputerResult> {
    try {
      const result = await invoke(this.getEngine());
      if (!result) {
        return {
          success: false,
          error: `${name} is not supported by the session engine`,
        };
      }
      return result;
    } catch (error) {
      return {
        success: false,
        error: error instanceof Error ? error.message : String(error),
      };
    }
  }

  private buildLeaseRecord(
    sessionId: string,
    data: Record<string, unknown> | null,
    options: {
      agentId: string;
      jobId: string;
      fallbackKind?: ComputerSeatKind | null;
      fallbackVncUrl?: string | null;
      previous: StickyLeaseRecord | null;
    }
  ): StickyLeaseRecord {
    const getters = this.engineGetters();
    const prev = options.previous;
    const has = (key: string): boolean =>
      data !== null && Object.prototype.hasOwnProperty.call(data, key);
    return {
      session_id: stringField(data?.session_id) ?? sessionId,
      api_base:
        (has("api_base") ? stringField(data?.api_base) : null) ??
        prev?.api_base ??
        null,
      vnc_url:
        (has("vnc_url") ? stringField(data?.vnc_url) : null) ??
        getters?.getVncUrl?.() ??
        options.fallbackVncUrl ??
        prev?.vnc_url ??
        null,
      expires_at:
        (has("expires_at") ? stringField(data?.expires_at) : null) ??
        prev?.expires_at ??
        null,
      kind:
        (has("kind") ? kindField(data?.kind) : null) ??
        getters?.getKind?.() ??
        options.fallbackKind ??
        prev?.kind ??
        null,
      seat_id:
        (has("seat_id") ? stringField(data?.seat_id) : null) ??
        getters?.getSeatId?.() ??
        prev?.seat_id ??
        null,
      recording:
        (has("recording") ? booleanField(data?.recording) : null) ??
        prev?.recording ??
        null,
      record_video:
        (has("record_video") ? booleanField(data?.record_video) : null) ??
        prev?.record_video ??
        null,
      workspace_id:
        (has("workspace_id") ? stringField(data?.workspace_id) : null) ??
        getters?.getWorkspaceId?.() ??
        prev?.workspace_id ??
        null,
      workspace_status:
        (has("workspace_status")
          ? workspaceStatusField(data?.workspace_status)
          : null) ??
        getters?.getWorkspaceStatus?.() ??
        prev?.workspace_status ??
        null,
      preserve_state:
        (has("preserve_state") ? booleanField(data?.preserve_state) : null) ??
        prev?.preserve_state ??
        null,
      seat_state_status:
        (has("seat_state_status")
          ? seatStateStatusField(data?.seat_state_status)
          : null) ??
        prev?.seat_state_status ??
        null,
      seat_work_max_bytes:
        (has("seat_work_max_bytes")
          ? numberField(data?.seat_work_max_bytes)
          : null) ??
        getters?.getSeatWorkMaxBytes?.() ??
        prev?.seat_work_max_bytes ??
        null,
      agent_id: options.agentId,
      job_id: options.jobId,
    };
  }

  private async executeHeartbeat(ttlSec: number): Promise<ComputerResult> {
    const current = this.active;
    if (!current) {
      return { success: false, error: "no active lease; lease or acquire first" };
    }
    const result = await this.execute({
      type: "heartbeat",
      params: { ttl_sec: ttlSec },
    });
    if (result.success) {
      // Do not merge a late heartbeat into a parked or replaced lease.
      if (this.active && this.active.session_id === current.session_id) {
        const updated = this.buildLeaseRecord(
          current.session_id,
          asRecord(result.data),
          {
            agentId: current.agent_id,
            jobId: current.job_id,
            fallbackKind: current.kind,
            fallbackVncUrl: current.vnc_url,
            previous: this.active,
          }
        );
        this.active = updated;
        this.lastLease = updated;
      }
    } else {
      this.log(
        `[apron-mcp] heartbeat failed for session ${current.session_id}: ${
          result.error ?? "unknown error"
        }`
      );
    }
    return result;
  }

  private heartbeatInterval(): number {
    if (this.heartbeatIntervalOverride != null) {
      return Math.max(1, this.heartbeatIntervalOverride);
    }
    const ttlMs = normalizeTtl(this.activeTtlSec, this.defaultTtlSec) * 1000;
    return Math.max(Math.floor(ttlMs / 3), this.heartbeatFloorMs);
  }

  private clearHeartbeatTimer(): void {
    if (this.heartbeatTimer !== null) {
      clearTimeout(this.heartbeatTimer);
      this.heartbeatTimer = null;
    }
  }

  private scheduleHeartbeat(): void {
    this.clearHeartbeatTimer();
    if (!this.autoHeartbeatEnabled || !this.active) return;
    const generation = this.heartbeatGeneration;
    const timer = setTimeout(() => {
      this.heartbeatTimer = null;
      void this.runAutoHeartbeat(generation);
    }, this.heartbeatInterval());
    (timer as { unref?: () => void }).unref?.();
    this.heartbeatTimer = timer;
  }

  private rescheduleHeartbeat(): void {
    if (!this.autoHeartbeatEnabled || !this.active) {
      this.clearHeartbeatTimer();
      return;
    }
    this.scheduleHeartbeat();
  }

  private async runAutoHeartbeat(generation: number): Promise<void> {
    if (generation !== this.heartbeatGeneration) return;
    if (!this.autoHeartbeatEnabled || !this.active) return;
    try {
      await this.executeHeartbeat(
        normalizeTtl(this.activeTtlSec, this.defaultTtlSec)
      );
    } catch (error) {
      this.log(
        `[apron-mcp] heartbeat error: ${
          error instanceof Error ? error.message : String(error)
        }`
      );
    }
    if (generation !== this.heartbeatGeneration) return;
    if (!this.autoHeartbeatEnabled || !this.active) return;
    this.scheduleHeartbeat();
  }

  private markParked(
    active: StickyLeaseRecord,
    result?: ComputerResult
  ): void {
    const data = asRecord(result?.data);
    const parked: StickyParkedRecord = {
      session_id: stringField(data?.session_id) ?? active.session_id,
      kind: active.kind,
      seat_id: active.seat_id,
      vnc_url: stripParkedVncCredentials(
        stringField(data?.vnc_url) ?? active.vnc_url
      ),
      agent_id: active.agent_id,
      job_id: active.job_id,
    };
    this.active = null;
    this.parked = parked;
    this.lastLease = active;
    this.persistParked(parked);
  }

  private persistParked(parked: StickyParkedRecord): void {
    if (!this.shouldPersistJobId(parked.job_id)) return;
    const file = this.stateFileFor(parked.job_id);
    const state: PersistedSessionState = {
      version: STATE_FILE_VERSION,
      gateway_url: this.gatewayUrl,
      agent_id: parked.agent_id,
      job_id: parked.job_id,
      parked_session_id: parked.session_id,
      kind: parked.kind,
      seat_id: parked.seat_id,
      updated_at: new Date(this.now()).toISOString(),
    };
    this.persisted = state;
    try {
      writeJsonAtomic(file, state);
    } catch (error) {
      this.log(
        `[apron-mcp] could not persist parked session state to ${file}: ${
          error instanceof Error ? error.message : String(error)
        }`
      );
    }
  }

  private clearPersistedState(jobId?: string): void {
    const targetJob = this.persisted?.job_id ?? jobId ?? this.defaultJobId;
    const file = this.stateFileFor(targetJob);
    this.persisted = null;
    try {
      unlinkSync(file);
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "ENOENT") {
        this.log(
          `[apron-mcp] could not clear persisted state ${file}: ${
            error instanceof Error ? error.message : String(error)
          }`
        );
      }
    }
  }

  private readPersistedState(file: string): PersistedSessionState | null {
    let raw: string;
    try {
      raw = readFileSync(file, "utf8");
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "ENOENT") {
        this.log(
          `[apron-mcp] could not read persisted state ${file}: ${
            error instanceof Error ? error.message : String(error)
          }`
        );
      }
      return null;
    }
    try {
      const parsed = asRecord(JSON.parse(raw) as unknown);
      if (!parsed) return null;
      const parkedSessionId = stringField(parsed.parked_session_id);
      if (!parkedSessionId) return null;
      const storedGateway = stringField(parsed.gateway_url);
      if (
        storedGateway &&
        this.gatewayUrl &&
        normalizeGatewayUrl(storedGateway) !== this.gatewayUrl
      ) {
        return null;
      }
      return {
        version: numberField(parsed.version) ?? STATE_FILE_VERSION,
        gateway_url: storedGateway ?? this.gatewayUrl,
        agent_id: stringField(parsed.agent_id) ?? this.agentId,
        job_id: stringField(parsed.job_id) ?? this.defaultJobId,
        parked_session_id: parkedSessionId,
        kind: kindField(parsed.kind),
        seat_id: stringField(parsed.seat_id),
        updated_at:
          stringField(parsed.updated_at) ?? new Date(this.now()).toISOString(),
      };
    } catch (error) {
      this.log(
        `[apron-mcp] ignoring invalid persisted state ${file}: ${
          error instanceof Error ? error.message : String(error)
        }`
      );
      return null;
    }
  }

  private log(message: string): void {
    try {
      this.logger(message);
    } catch {
      /* logging must never crash the server */
    }
  }
}

export function createStickySessionFromEnv(
  options: StickySessionOptions = {}
): StickySession {
  return new StickySession(options);
}

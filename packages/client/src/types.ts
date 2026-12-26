/** Local result shape (protocol-free; mirrors common { success, data, error }). */
export interface ComputerResult {
  success: boolean;
  data?: Record<string, unknown>;
  error?: string;
  /** HTTP status when the gateway responded (absent for local/transport errors). */
  status?: number;
  /** Gateway error code when present (e.g. `workspace_not_ready`, `rate_limited`). */
  code?: string;
  /** Raw `Retry-After` header value in seconds when the gateway supplied one. */
  retryAfter?: string | number;
}

/** Body forwarded to Apron POST .../action (desktop + phone). */
export interface ComputerActionPayload {
  type: string;
  x?: number;
  y?: number;
  /** swipe start / end (phone) */
  x1?: number;
  y1?: number;
  x2?: number;
  y2?: number;
  text?: string;
  direction?: string;
  amount?: number;
  /** swipe / long_press duration (phone) */
  duration_ms?: number;
  /** Optional wait after the action (ms, capped at 5000 by the worker) */
  settle_ms?: number;
  /** launch — Android package name */
  package?: string;
  /** launch — optional am-start uri (http(s) or intent) */
  uri?: string;
  /** tap / long_press by observe element ref (phone) */
  ref?: string;
}

/**
 * Body for POST .../utility (desktop Kimoyo toolbox; phone → 404).
 * Worker must enable UTILITY_TOOLS=1.
 */
export interface ComputerUtilityPayload {
  op: "search" | "describe" | "run";
  query?: string;
  tool?: string;
  argv?: string[];
  args?: Record<string, unknown>;
}

/** One UIAutomator element from GET .../observe (phone). */
export interface ComputerObserveElement {
  ref?: string;
  text?: string;
  content_desc?: string;
  bounds?: string | number[];
  center?: { x: number; y: number } | [number, number];
  clickable?: boolean;
  [key: string]: unknown;
}

/** Result data from execute type=observe (phone seats). */
export interface ComputerObserveResult {
  image?: string;
  elements?: ComputerObserveElement[];
  geometry?: { width: number; height: number };
  element_count?: number;
  ok?: boolean;
}

/** Gateway seat kind — omit / desktop preserves existing desktop-only callers. */
export type ComputerSeatKind = "desktop" | "phone";

/** Async workspace import progress on a leased desktop (gateway ≥ 0.5.0). */
export type ComputerWorkspaceStatus =
  | "none"
  | "importing"
  | "ready"
  | "failed";

/** Lazy Firefox/profile restore outcome on a fresh desktop lease. */
export type ComputerSeatStateStatus =
  | "none"
  | "restoring"
  | "ready"
  | "error";

export interface ComputerLeaseParams {
  agent_id?: string;
  job_id?: string;
  ttl_sec?: number;
  /** Seat kind for POST /v1/sessions. Omit for gateway default (desktop). */
  kind?: ComputerSeatKind;
  /**
   * Exact seat pin for POST /v1/sessions. Required to lease a physical phone
   * seat; without it, kind=phone claims cloud seats only.
   */
  seat_id?: string;
  /** Opt-in session recording journal on lease. */
  record?: boolean;
  /** Desktop: record the seat screen (worker-side ffmpeg, one MP4 per leased interval). */
  record_video?: boolean;
  /**
   * Desktop: durable workspace to attach on a fresh free claim (async import).
   * Phone + workspace_id → gateway 400.
   */
  workspace_id?: string;
  /** With workspace_id: mirror-export that id on park/recycle (default false). */
  workspace_auto_export?: boolean;
  /**
   * Desktop only, requires workspace_id: opt-in snapshot of the Firefox profile
   * (cookies, logins, tabs) into the workspace on recycle / parked-idle sweep,
   * restored on the next fresh lease of that workspace (default false).
   */
  preserve_state?: boolean;
  /**
   * Desktop: require seat_work capacity ≥ this many bytes (filters warm / burst-injects).
   */
  seat_work_max_bytes?: number;
}

export interface ComputerActionParams {
  /** lease / acquire / heartbeat */
  agent_id?: string;
  job_id?: string;
  ttl_sec?: number;
  /** lease — seat kind (`desktop` | `phone`); omit = desktop */
  kind?: ComputerSeatKind;
  /** lease — exact seat pin (physical phone); omit = cloud-only for phone */
  seat_id?: string;
  /** lease — start recording journal when true */
  record?: boolean;
  /** lease — record seat screen video when true (desktop; worker ffmpeg) */
  record_video?: boolean;
  /** lease — attach durable workspace (desktop; async import) */
  workspace_id?: string;
  /** lease — auto mirror-export attached id on park/recycle */
  workspace_auto_export?: boolean;
  /** lease — snapshot the Firefox profile on recycle (desktop; needs workspace_id) */
  preserve_state?: boolean;
  /** lease — min seat work capacity (desktop) */
  seat_work_max_bytes?: number;
  /**
   * acquire — session to reattach (default: last soft-parked session on this engine).
   * recycle / workspace_* — optional session pin when not actively leased.
   */
  session_id?: string;
  /** action — forwarded to gateway */
  action?: ComputerActionPayload;
  /** utility — forwarded to POST .../utility (desktop) */
  utility?: ComputerUtilityPayload;
  /** observe — cap on UIAutomator elements (gateway default 200, max 500) */
  max_elements?: number;
  /** screenshot — optional downscale (worker returns image dims + display dims) */
  max_width?: number;
  /** screenshot — optional scale factor (0 < scale <= 1) */
  scale?: number;
  /** wait_workspace — max wait ms (default 120_000) */
  timeout_ms?: number;
  /** wait_workspace — poll interval ms (default 500) */
  poll_ms?: number;
  /** workspace_export — omit to create a new workspace */
  label?: string;
  /** workspace_import — wipe SEAT_WORK_DIR before write (default true) */
  replace?: boolean;
}

/**
 * Gateway session actions.
 *
 * - `release` — soft **park** (DELETE /v1/sessions/{id}): drop claim, keep Firefox warm
 * - `recycle` — wipe Firefox and free the worker (DELETE …?recycle=true)
 * - `acquire` — re-lease a parked desktop by session_id
 * - `lease` with the same `job_id` also reattaches a parked slot (gateway-side)
 * - `observe` — phone: screenshot + UIAutomator elements (desktop workers return 404)
 * - `utility` — desktop Kimoyo search/describe/run (phone → 404; needs UTILITY_TOOLS=1)
 * - `wait_workspace` — poll heartbeat until workspace_status is ready (or failed)
 * - `workspace_export` / `workspace_import` — session ↔ durable workspace
 */
export type ComputerActionType =
  | "lease"
  | "acquire"
  | "screenshot"
  | "observe"
  | "action"
  | "utility"
  | "heartbeat"
  | "reset"
  | "release"
  | "recycle"
  | "wait_workspace"
  | "workspace_export"
  | "workspace_import";

export interface ComputerEngineAction {
  type: ComputerActionType;
  params: ComputerActionParams;
}

export interface ComputerLeaseInfo {
  session_id: string;
  api_base: string;
  vnc_url: string;
  expires_at: string;
  agent_id?: string | null;
  job_id?: string | null;
  /** Seat kind from gateway when present (`desktop` | `phone`). */
  kind?: ComputerSeatKind | null;
  /** Inventory seat id from gateway when present. */
  seat_id?: string | null;
  /** True when the lease journal is on. */
  recording?: boolean | null;
  /** True when worker screen video capture is active for this lease. */
  record_video?: boolean | null;
  /** Attached durable workspace id when set. */
  workspace_id?: string | null;
  /** Async import status (`importing` → `ready`). */
  workspace_status?: ComputerWorkspaceStatus | string | null;
  /** Opt-in Firefox profile preservation on wipe paths. */
  preserve_state?: boolean | null;
  /** Profile restore outcome for this fresh claim (`none|restoring|ready|error`). */
  seat_state_status?: ComputerSeatStateStatus | string | null;
  /** Effective hot-disk ceiling for this lease (desktop). */
  seat_work_max_bytes?: number | null;
}

/** Manifest row from /v1/workspaces (shape may include extra gateway fields). */
export interface ComputerWorkspaceInfo {
  id: string;
  label?: string | null;
  tenant_id?: string | null;
  artifact_count?: number;
  used_bytes?: number;
  [key: string]: unknown;
}

/** One row from GET /v1/seats. */
export interface GatewaySeat {
  id: string;
  kind?: ComputerSeatKind | string | null;
  state?: "free" | "leased" | "parked" | string | null;
  session_id?: string | null;
  vnc_url?: string | null;
  job_id?: string | null;
  agent_id?: string | null;
  worker_base_url?: string | null;
  expires_at?: string | null;
  parked_at?: string | null;
}

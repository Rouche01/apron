import type {
  ComputerActionPayload,
  ComputerObserveElement,
  ComputerSeatKind,
  ComputerUtilityPayload,
} from "@useapron/client";

export type SeatWaitDistribution = "exponential" | "lognormal";

export interface SeatTimingConfig {
  /** Rate λ for Exp(λ) inter-action waits (mean ≈ 1/λ seconds when unit is seconds). */
  actionRateLambda: number;
  /** Per-step probability of ending the session (exit hazard). */
  exitRateMu: number;
  minMs: number;
  maxMs: number;
  distribution?: SeatWaitDistribution;
  /**
   * Lognormal σ (log-space). Mean of underlying normal is derived so E[T] ≈ 1/λ
   * when distribution is lognormal.
   */
  lognormalSigma?: number;
}

export interface SeatObservation {
  imageBase64: string;
  at: string;
  /** Present when capture used UIAutomator observe. */
  elements?: ComputerObserveElement[];
  meta?: Record<string, unknown>;
}

export type SeatDecisionKind = "act" | "utility" | "done" | "need_human";

export type SeatUtilityOp = ComputerUtilityPayload["op"];

export interface SeatDecision {
  kind: SeatDecisionKind;
  reason?: string;
  /** Required when kind === "act" */
  action?: ComputerActionPayload;
  /** Required when kind === "utility" (desktop Kimoyo; phone → 404) */
  utility?: ComputerUtilityPayload;
}

export interface SeatStepRecord {
  iteration: number;
  waitedMs: number;
  observationAt: string;
  decision: SeatDecision;
  actionOk?: boolean;
  actionError?: string;
  /**
   * Successful utility response body from the gateway (search hits, describe
   * schema, run result). Hosts use this after search for {@link rankUtilityTools}.
   */
  utilityData?: Record<string, unknown>;
}

export interface SeatLoopResult {
  success: boolean;
  stoppedReason:
    | "done"
    | "need_human"
    | "exit_hazard"
    | "max_iterations"
    | "stuck"
    | "error";
  error?: string;
  steps: SeatStepRecord[];
  vncUrl?: string;
  evidencePaths?: string[];
}

/** Result of {@link SeatLoopOptions.progressGuard}. */
export type SeatProgressGuardResult =
  | { ok: true }
  | { ok: false; error: string };

export interface SeatProgressGuardContext {
  iteration: number;
  observation: SeatObservation;
  history: SeatStepRecord[];
  lastAction?: ComputerActionPayload;
}

/** Minimal goal shape required by the shared loop. */
export interface SeatGoalBase {
  text: string;
  /** When set, `act` action.type must be listed. */
  allowedActions?: string[];
  /**
   * When set, `utility` op must be listed.
   * If unset and `allowedActions` is set, `"utility"` must appear in allowedActions.
   * If neither allowlist applies, all utility ops are allowed.
   */
  allowedUtilityOps?: SeatUtilityOp[];
}

export interface SeatDecideInput<G extends SeatGoalBase = SeatGoalBase> {
  goal: G;
  observation: SeatObservation;
  history: SeatStepRecord[];
  iteration: number;
  maxIterations: number;
}

export interface SeatDecider<G extends SeatGoalBase = SeatGoalBase> {
  decide(input: SeatDecideInput<G>): Promise<SeatDecision>;
}

export type CaptureObservationResult =
  | { ok: true; observation: SeatObservation }
  | { ok: false; error: string };

export interface SeatLoopOptions<G extends SeatGoalBase = SeatGoalBase> {
  goal: G;
  timing: SeatTimingConfig;
  decide: SeatDecider<G>;
  /**
   * Capture screen (and optional element tree) for one iteration.
   * Callers supply screenshot vs observe.
   */
  captureObservation: (args: {
    iteration: number;
  }) => Promise<CaptureObservationResult>;
  /**
   * Optional setup after lease (navigate, launch package, etc.).
   */
  beforeLoop?: () => Promise<{ success: boolean; error?: string }>;
  /**
   * Optional settle after a successful act (swipe settle, etc.).
   */
  settleAfterAction?: (action: ComputerActionPayload) => Promise<void>;
  /**
   * Passed on lease when starting a new session (`"phone"` | `"desktop"`).
   * Omit for gateway default (desktop).
   */
  leaseKind?: ComputerSeatKind;
  /** Opt-in session recording journal on lease. */
  record?: boolean;
  /**
   * Desktop: durable workspace to attach on a fresh lease (async import).
   * After lease, the loop waits until `workspace_status` is ready (fail closed).
   * Phone + workspace → gateway 400.
   */
  workspaceId?: string;
  /** With workspaceId: mirror-export that id on park/recycle. */
  workspaceAutoExport?: boolean;
  /**
   * Desktop: require seat_work capacity ≥ this many bytes (filters warm / burst).
   */
  seatWorkMaxBytes?: number;
  /** Max wait for async workspace import (default 120_000). */
  workspaceWaitTimeoutMs?: number;
  /** Poll interval while waiting for workspace import (default 500). */
  workspaceWaitPollMs?: number;
  maxIterations?: number;
  /** Heartbeat once per iteration (default true). */
  heartbeatEachIteration?: boolean;
  /** Soft-park when finished (default). Set recycle: true to wipe. */
  recycle?: boolean;
  /** Skip lease if already leased. */
  reuseSession?: boolean;
  jobId?: string;
  agentId?: string;
  ttlSec?: number;
  /** Inject for tests. */
  sleep?: (ms: number) => Promise<void>;
  /** Inject for tests. */
  random?: () => number;
  /** Called after each observation (e.g. write PNG evidence). */
  onObservation?: (
    observation: SeatObservation,
    iteration: number
  ) => Promise<string | void> | string | void;
  /**
   * Primary stuck guard: consecutive identical action fingerprints.
   * Fire `stoppedReason: "stuck"` when streak reaches this N (e.g. 3 = third repeat).
   * Omit / unset = disabled.
   */
  maxSameActionStreak?: number;
  /**
   * Loose backstop: consecutive identical screen signatures after acts.
   * Prefer a higher N than action streak (e.g. 6). Omit = disabled.
   */
  maxSameScreenStreak?: number;
  /**
   * Stable screen fingerprint for same-screen streak.
   * Default (in loop): element list signature, else image prefix hash.
   */
  screenSignature?: (observation: SeatObservation) => string;
  /**
   * Called after each observation, before decide (e.g. Telegram phase budgets).
   * `{ ok: false }` → loop returns `stoppedReason: "stuck"`.
   */
  progressGuard?: (
    ctx: SeatProgressGuardContext
  ) => SeatProgressGuardResult | Promise<SeatProgressGuardResult>;
}

import {
  ComputerEngine,
  navigateToUrl,
} from "@useapron/client";
import { runSeatPolicyLoop } from "./loop.js";
import {
  captureObserveObservation,
  captureScreenshotObservation,
} from "./observe.js";
import type {
  SeatGoalBase,
  SeatLoopOptions,
  SeatLoopResult,
} from "./types.js";

/** Default observe mode for {@link runSeatSession}. */
export type SeatSessionCaptureMode = "screenshot" | "observe";

/**
 * Happy-path config: builds a {@link ComputerEngine}, leases inside the loop,
 * optionally navigates, then parks/recycles.
 *
 * Advanced hosts that already hold an engine should use {@link runSeatPolicyLoop}.
 */
export type SeatSessionConfig<G extends SeatGoalBase = SeatGoalBase> = Omit<
  SeatLoopOptions<G>,
  "reuseSession" | "captureObservation" | "beforeLoop"
> & {
  baseUrl: string;
  token?: string;
  /** Engine default TTL when lease omits `ttlSec`. */
  defaultTtlSec?: number;
  /** Inject for tests. */
  fetch?: typeof fetch;
  /** Navigate here after lease (Firefox address bar recipe). */
  startUrl?: string;
  /** Settle after navigate (default 2500). */
  startUrlSettleMs?: number;
  /**
   * Default capture helper when `captureObservation` is omitted.
   * Defaults to `"observe"` when `leaseKind === "phone"`, else `"screenshot"`.
   */
  capture?: SeatSessionCaptureMode;
  captureObservation?: SeatLoopOptions<G>["captureObservation"];
  beforeLoop?: SeatLoopOptions<G>["beforeLoop"];
};

const DEFAULT_START_URL_SETTLE_MS = 2500;

/**
 * Construct engine → lease → optional navigate → policy loop → park/recycle.
 * Typical hosts import seat only; inject `decide` (inference stays outside).
 */
export async function runSeatSession<G extends SeatGoalBase>(
  config: SeatSessionConfig<G>
): Promise<SeatLoopResult> {
  if (!config.baseUrl?.trim()) {
    return {
      success: false,
      stoppedReason: "error",
      error: "baseUrl is required",
      steps: [],
    };
  }

  const {
    baseUrl,
    token,
    agentId,
    defaultTtlSec,
    fetch: fetchImpl,
    startUrl,
    startUrlSettleMs = DEFAULT_START_URL_SETTLE_MS,
    capture,
    captureObservation: captureOverride,
    beforeLoop: callerBeforeLoop,
    ...loopRest
  } = config;

  const engine = new ComputerEngine({
    baseUrl,
    token,
    agentId,
    defaultTtlSec,
    fetch: fetchImpl,
  });

  const captureMode: SeatSessionCaptureMode =
    capture ??
    (loopRest.leaseKind === "phone" ? "observe" : "screenshot");

  const captureObservation =
    captureOverride ??
    (({ iteration }: { iteration: number }) =>
      captureMode === "observe"
        ? captureObserveObservation(engine, iteration)
        : captureScreenshotObservation(engine, iteration));

  let beforeLoop = callerBeforeLoop;
  const trimmedStart = startUrl?.trim();
  if (trimmedStart) {
    beforeLoop = async () => {
      const nav = await navigateToUrl(engine, trimmedStart, startUrlSettleMs);
      if (!nav.success) {
        return { success: false, error: nav.error ?? "navigate failed" };
      }
      if (callerBeforeLoop) {
        return callerBeforeLoop();
      }
      return { success: true };
    };
  }

  return runSeatPolicyLoop(engine, {
    ...loopRest,
    agentId,
    captureObservation,
    beforeLoop,
  });
}

/**
 * `@useapron/seat` — observe → decide → act|utility loop on `@useapron/client`.
 *
 * Inference stays outside — inject a SeatDecider.
 */

export type {
  CaptureObservationResult,
  SeatDecideInput,
  SeatDecider,
  SeatDecision,
  SeatDecisionKind,
  SeatGoalBase,
  SeatLoopOptions,
  SeatLoopResult,
  SeatObservation,
  SeatProgressGuardContext,
  SeatProgressGuardResult,
  SeatStepRecord,
  SeatTimingConfig,
  SeatUtilityOp,
  SeatWaitDistribution,
} from "./types.js";

export {
  defaultSeatTiming,
  sampleWaitMs,
  shouldExit,
} from "./timing.js";

export {
  captureObserveObservation,
  captureScreenshotObservation,
} from "./observe.js";

export {
  actionFingerprint,
  defaultScreenSignature,
  utilityFingerprint,
} from "./stuck.js";

export { runSeatPolicyLoop } from "./loop.js";

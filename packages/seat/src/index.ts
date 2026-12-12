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

export {
  runSeatSession,
  type SeatSessionCaptureMode,
  type SeatSessionConfig,
} from "./session.js";

export {
  createHeuristicUtilityRanker,
  createJevUtilityRanker,
  rankUtilityTools,
  rankUtilityToolsHeuristic,
  utilitySearchTools,
  type RankUtilityToolsInput,
  type UtilityRankBackend,
  type UtilityToolCandidate,
  type UtilityToolHeuristicRankResult,
  type UtilityToolRanker,
  type UtilityToolRankRequest,
  type UtilityToolRankResult,
} from "./rank-utility.js";

export {
  createHeuristicUtilityArgsFiller,
  createJevUtilityArgsFiller,
  fillUtilityArgs,
  fillUtilityArgsHeuristic,
  utilityDescribeSchema,
  type FillUtilityArgsInput,
  type UtilityArgsFillRequest,
  type UtilityArgsFillResult,
  type UtilityArgsFiller,
  type UtilityFillBackend,
  type UtilityInputSchema,
  type UtilitySchemaProperty,
} from "./fill-utility.js";

export {
  jevDecide,
  DEFAULT_JEV_BASE_URL,
  type JevClientOptions,
  type JevChoiceQuestion,
  type JevChoiceResult,
  type JevDecideInput,
  type JevDecideResult,
} from "./jev.js";

/** Happy-path hosts can import engine + navigate from seat only. */
export {
  ComputerEngine,
  navigateToUrl,
  type ComputerActionPayload,
  type ComputerEngineOptions,
  type ComputerLeaseParams,
  type ComputerSeatKind,
  type ComputerUtilityPayload,
  type ComputerWorkspaceInfo,
  type ComputerWorkspaceStatus,
} from "@useapron/client";

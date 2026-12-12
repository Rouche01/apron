import type {
  ComputerActionPayload,
  ComputerEngine,
} from "@useapron/client";
import {
  actionFingerprint,
  defaultScreenSignature,
  utilityFingerprint,
} from "./stuck.js";
import { sampleWaitMs, shouldExit } from "./timing.js";
import type {
  SeatGoalBase,
  SeatLoopOptions,
  SeatLoopResult,
  SeatStepRecord,
  SeatUtilityOp,
} from "./types.js";

function utilityOpAllowed(
  goal: SeatGoalBase,
  op: SeatUtilityOp
): { ok: true } | { ok: false; error: string } {
  const ops = goal.allowedUtilityOps;
  if (ops && ops.length > 0) {
    if (!ops.includes(op)) {
      return {
        ok: false,
        error: `utility op "${op}" not in allowedUtilityOps`,
      };
    }
    return { ok: true };
  }
  const actions = goal.allowedActions;
  if (actions && actions.length > 0 && !actions.includes("utility")) {
    return {
      ok: false,
      error: '"utility" not in allowedActions',
    };
  }
  return { ok: true };
}

const sleepDefault = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));

function stuckResult(
  steps: SeatStepRecord[],
  evidencePaths: string[],
  engine: ComputerEngine,
  error: string
): SeatLoopResult {
  return {
    success: false,
    stoppedReason: "stuck",
    error,
    steps,
    evidencePaths: evidencePaths.length ? evidencePaths : undefined,
    vncUrl: engine.getVncUrl() ?? undefined,
  };
}

/**
 * Lease → wait_workspace (if attached) → optional beforeLoop →
 * (wait → observe → decide → act)* → park.
 * Callers supply capture / beforeLoop / settle / prompts via options.
 */
export async function runSeatPolicyLoop<G extends SeatGoalBase>(
  engine: ComputerEngine,
  options: SeatLoopOptions<G>
): Promise<SeatLoopResult> {
  const {
    goal,
    timing,
    decide,
    captureObservation,
    beforeLoop,
    settleAfterAction,
    leaseKind,
    record,
    workspaceId,
    workspaceAutoExport,
    seatWorkMaxBytes,
    workspaceWaitTimeoutMs,
    workspaceWaitPollMs,
    maxIterations = 20,
    heartbeatEachIteration = true,
    recycle = false,
    reuseSession = false,
    sleep = sleepDefault,
    random = Math.random,
    onObservation,
    maxSameActionStreak,
    maxSameScreenStreak,
    progressGuard,
  } = options;

  const screenSignature = options.screenSignature ?? defaultScreenSignature;
  const actionStreakEnabled =
    typeof maxSameActionStreak === "number" && maxSameActionStreak > 0;
  const screenStreakEnabled =
    typeof maxSameScreenStreak === "number" && maxSameScreenStreak > 0;

  const steps: SeatStepRecord[] = [];
  const evidencePaths: string[] = [];
  const goalText = goal.text?.trim();
  if (!goalText) {
    return {
      success: false,
      stoppedReason: "error",
      error: "goal.text is required",
      steps,
    };
  }
  const normalizedGoal = { ...goal, text: goalText };

  const hadSession = Boolean(engine.getSessionId());
  if (hadSession && !reuseSession) {
    return {
      success: false,
      stoppedReason: "error",
      error: "engine already leased; pass reuseSession: true or release first",
      steps,
      vncUrl: engine.getVncUrl() ?? undefined,
    };
  }

  let leasedThisRun = false;
  let prevScreenSig: string | null = null;
  let screenStreak = 0;
  let lastActionFp: string | null = null;
  let actionStreak = 0;
  let lastAction: ComputerActionPayload | undefined;
  /** True after at least one successful act this run (screen streak starts then). */
  let hasActed = false;

  try {
    if (!hadSession) {
      const trimmedWorkspaceId = workspaceId?.trim();
      const lease = await engine.execute({
        type: "lease",
        params: {
          job_id: options.jobId,
          agent_id: options.agentId,
          ttl_sec: options.ttlSec,
          ...(leaseKind ? { kind: leaseKind } : {}),
          ...(typeof record === "boolean" ? { record } : {}),
          ...(trimmedWorkspaceId
            ? { workspace_id: trimmedWorkspaceId }
            : {}),
          ...(typeof workspaceAutoExport === "boolean"
            ? { workspace_auto_export: workspaceAutoExport }
            : {}),
          ...(seatWorkMaxBytes != null &&
          Number.isFinite(seatWorkMaxBytes) &&
          seatWorkMaxBytes >= 1
            ? { seat_work_max_bytes: Math.trunc(seatWorkMaxBytes) }
            : {}),
        },
      });
      if (!lease.success) {
        return {
          success: false,
          stoppedReason: "error",
          error: lease.error ?? "lease failed",
          steps,
        };
      }
      leasedThisRun = true;
    }

    const shouldWaitWorkspace =
      Boolean(workspaceId?.trim()) ||
      engine.getWorkspaceStatus() === "importing";
    if (shouldWaitWorkspace) {
      const waited = await engine.execute({
        type: "wait_workspace",
        params: {
          ttl_sec: options.ttlSec,
          ...(workspaceWaitTimeoutMs != null
            ? { timeout_ms: workspaceWaitTimeoutMs }
            : {}),
          ...(workspaceWaitPollMs != null
            ? { poll_ms: workspaceWaitPollMs }
            : {}),
        },
      });
      if (!waited.success) {
        return {
          success: false,
          stoppedReason: "error",
          error: waited.error ?? "workspace import wait failed",
          steps,
          vncUrl: engine.getVncUrl() ?? undefined,
        };
      }
    }

    if (beforeLoop) {
      const prep = await beforeLoop();
      if (!prep.success) {
        return {
          success: false,
          stoppedReason: "error",
          error: prep.error ?? "beforeLoop failed",
          steps,
          vncUrl: engine.getVncUrl() ?? undefined,
        };
      }
    }

    for (let iteration = 1; iteration <= maxIterations; iteration++) {
      if (heartbeatEachIteration) {
        await engine.execute({
          type: "heartbeat",
          params: { ttl_sec: options.ttlSec },
        });
      }

      const waitedMs = sampleWaitMs(timing, random);
      if (waitedMs > 0) {
        await sleep(waitedMs);
      }

      const captured = await captureObservation({ iteration });
      if (!captured.ok) {
        return {
          success: false,
          stoppedReason: "error",
          error: captured.error,
          steps,
          evidencePaths: evidencePaths.length ? evidencePaths : undefined,
          vncUrl: engine.getVncUrl() ?? undefined,
        };
      }
      const observation = captured.observation;
      const sig = screenSignature(observation);

      if (onObservation) {
        const path = await onObservation(observation, iteration);
        if (typeof path === "string" && path.trim()) {
          evidencePaths.push(path.trim());
        }
      }

      // After an act: update screen streak / reset action streak on screen change.
      if (hasActed && prevScreenSig != null) {
        if (sig === prevScreenSig) {
          if (screenStreakEnabled) {
            screenStreak += 1;
            if (screenStreak >= maxSameScreenStreak!) {
              return stuckResult(
                steps,
                evidencePaths,
                engine,
                `same screen signature ${screenStreak} times (maxSameScreenStreak=${maxSameScreenStreak})`
              );
            }
          }
        } else {
          screenStreak = 0;
          // Screen changed → reset action streak (plan: intentional).
          lastActionFp = null;
          actionStreak = 0;
        }
      }
      prevScreenSig = sig;

      if (progressGuard) {
        const guard = await progressGuard({
          iteration,
          observation,
          history: steps,
          lastAction,
        });
        if (!guard.ok) {
          return stuckResult(
            steps,
            evidencePaths,
            engine,
            guard.error || "progressGuard failed"
          );
        }
      }

      const decision = await decide.decide({
        goal: normalizedGoal,
        observation,
        history: steps,
        iteration,
        maxIterations,
      });

      const record: SeatStepRecord = {
        iteration,
        waitedMs,
        observationAt: observation.at,
        decision,
      };

      if (decision.kind === "done") {
        steps.push(record);
        return {
          success: true,
          stoppedReason: "done",
          steps,
          evidencePaths: evidencePaths.length ? evidencePaths : undefined,
          vncUrl: engine.getVncUrl() ?? undefined,
        };
      }

      if (decision.kind === "need_human") {
        steps.push(record);
        return {
          success: false,
          stoppedReason: "need_human",
          error: decision.reason ?? "needs human",
          steps,
          evidencePaths: evidencePaths.length ? evidencePaths : undefined,
          vncUrl: engine.getVncUrl() ?? undefined,
        };
      }

      if (decision.kind === "utility") {
        if (!decision.utility?.op) {
          record.actionOk = false;
          record.actionError = 'decision kind "utility" missing utility.op';
          steps.push(record);
          return {
            success: false,
            stoppedReason: "error",
            error: record.actionError,
            steps,
            evidencePaths: evidencePaths.length ? evidencePaths : undefined,
            vncUrl: engine.getVncUrl() ?? undefined,
          };
        }

        const allow = utilityOpAllowed(normalizedGoal, decision.utility.op);
        if (!allow.ok) {
          record.actionOk = false;
          record.actionError = allow.error;
          steps.push(record);
          return {
            success: false,
            stoppedReason: "error",
            error: record.actionError,
            steps,
            evidencePaths: evidencePaths.length ? evidencePaths : undefined,
            vncUrl: engine.getVncUrl() ?? undefined,
          };
        }

        const utilResult = await engine.execute({
          type: "utility",
          params: { utility: decision.utility },
        });
        record.actionOk = utilResult.success;
        if (!utilResult.success) {
          record.actionError = utilResult.error ?? "utility failed";
          steps.push(record);
          return {
            success: false,
            stoppedReason: "error",
            error: record.actionError,
            steps,
            evidencePaths: evidencePaths.length ? evidencePaths : undefined,
            vncUrl: engine.getVncUrl() ?? undefined,
          };
        }
        if (
          utilResult.data &&
          typeof utilResult.data === "object" &&
          !Array.isArray(utilResult.data)
        ) {
          record.utilityData = utilResult.data as Record<string, unknown>;
        }
        steps.push(record);
        // Utility is not a UI act: no settleAfterAction, no hasActed.

        if (actionStreakEnabled) {
          const fp = utilityFingerprint(decision.utility);
          if (fp === lastActionFp) {
            actionStreak += 1;
          } else {
            lastActionFp = fp;
            actionStreak = 1;
          }
          if (actionStreak >= maxSameActionStreak!) {
            return stuckResult(
              steps,
              evidencePaths,
              engine,
              `same utility ${actionStreak} times (maxSameActionStreak=${maxSameActionStreak}): ${fp}`
            );
          }
        }

        if (shouldExit(timing.exitRateMu, random)) {
          return {
            success: true,
            stoppedReason: "exit_hazard",
            steps,
            evidencePaths: evidencePaths.length ? evidencePaths : undefined,
            vncUrl: engine.getVncUrl() ?? undefined,
          };
        }
        continue;
      }

      if (decision.kind !== "act") {
        record.actionOk = false;
        record.actionError = `unknown decision kind: ${String((decision as { kind?: string }).kind)}`;
        steps.push(record);
        return {
          success: false,
          stoppedReason: "error",
          error: record.actionError,
          steps,
          evidencePaths: evidencePaths.length ? evidencePaths : undefined,
          vncUrl: engine.getVncUrl() ?? undefined,
        };
      }

      if (!decision.action?.type) {
        record.actionOk = false;
        record.actionError = 'decision kind "act" missing action';
        steps.push(record);
        return {
          success: false,
          stoppedReason: "error",
          error: record.actionError,
          steps,
          evidencePaths: evidencePaths.length ? evidencePaths : undefined,
          vncUrl: engine.getVncUrl() ?? undefined,
        };
      }

      const allowed = normalizedGoal.allowedActions;
      if (
        allowed &&
        allowed.length > 0 &&
        !allowed.includes(decision.action.type)
      ) {
        record.actionOk = false;
        record.actionError = `action type "${decision.action.type}" not in allowedActions`;
        steps.push(record);
        return {
          success: false,
          stoppedReason: "error",
          error: record.actionError,
          steps,
          evidencePaths: evidencePaths.length ? evidencePaths : undefined,
          vncUrl: engine.getVncUrl() ?? undefined,
        };
      }

      const acted = await engine.execute({
        type: "action",
        params: { action: decision.action },
      });
      record.actionOk = acted.success;
      if (!acted.success) {
        record.actionError = acted.error ?? "action failed";
        steps.push(record);
        return {
          success: false,
          stoppedReason: "error",
          error: record.actionError,
          steps,
          evidencePaths: evidencePaths.length ? evidencePaths : undefined,
          vncUrl: engine.getVncUrl() ?? undefined,
        };
      }
      steps.push(record);
      hasActed = true;
      lastAction = decision.action;

      if (actionStreakEnabled) {
        const fp = actionFingerprint(decision.action);
        if (fp === lastActionFp) {
          actionStreak += 1;
        } else {
          lastActionFp = fp;
          actionStreak = 1;
        }
        if (actionStreak >= maxSameActionStreak!) {
          return stuckResult(
            steps,
            evidencePaths,
            engine,
            `same action ${actionStreak} times (maxSameActionStreak=${maxSameActionStreak}): ${fp}`
          );
        }
      }

      if (settleAfterAction) {
        await settleAfterAction(decision.action as ComputerActionPayload);
      }

      if (shouldExit(timing.exitRateMu, random)) {
        return {
          success: true,
          stoppedReason: "exit_hazard",
          steps,
          evidencePaths: evidencePaths.length ? evidencePaths : undefined,
          vncUrl: engine.getVncUrl() ?? undefined,
        };
      }
    }

    return {
      success: false,
      stoppedReason: "max_iterations",
      error: `reached maxIterations (${maxIterations}) without done`,
      steps,
      evidencePaths: evidencePaths.length ? evidencePaths : undefined,
      vncUrl: engine.getVncUrl() ?? undefined,
    };
  } finally {
    if (leasedThisRun && engine.getSessionId()) {
      if (recycle) {
        await engine.execute({ type: "recycle", params: {} });
      } else {
        await engine.execute({ type: "release", params: {} });
      }
    }
  }
}

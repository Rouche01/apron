/**
 * Shared lease → search → rank → describe → fill → run → evidence for one goal.
 */
import {
  captureScreenshotObservation,
  ComputerEngine,
  defaultSeatTiming,
  runSeatPolicyLoop,
  type SeatLoopResult,
} from "@useapron/seat";
import {
  createUtilityAgentDecider,
  resolveDecideBackend,
  type DecideBackend,
} from "./decide.js";
import {
  assertExpectation,
  assertLoopBasics,
  assertUtilityJournal,
  EvidenceError,
  fail,
  resolveLatestRecordingSessionId,
  type UtilityJournalEvidence,
} from "./evidence.js";
import { planFromGoal, type UtilityPlan } from "./plan.js";

export type GoalOutcome = "ok" | "need_human";

export interface RunGoalOptions {
  baseUrl: string;
  token: string;
  goalText: string;
  jobId: string;
  decideBackend?: DecideBackend;
  maxIterations?: number;
  agentId?: string;
  /** Quiet step logging (stress). */
  quiet?: boolean;
}

export interface RunGoalOk {
  outcome: "ok";
  plan: UtilityPlan;
  sessionId: string;
  detail: string;
  journal: UtilityJournalEvidence;
  result: SeatLoopResult;
  decideBackend: DecideBackend;
}

export interface RunGoalNeedHuman {
  outcome: "need_human";
  plan: UtilityPlan;
  sessionId?: string;
  reason: string;
  result: SeatLoopResult;
  decideBackend: DecideBackend;
}

export type RunGoalResult = RunGoalOk | RunGoalNeedHuman;

function withUtilityCapture(inner: ComputerEngine): {
  engine: ComputerEngine;
  getLastRun: () => Record<string, unknown> | undefined;
} {
  let lastRun: Record<string, unknown> | undefined;
  const engine = new Proxy(inner, {
    get(target, prop, receiver) {
      if (prop === "execute") {
        return async (req: {
          type: string;
          params?: { utility?: { op?: string } };
        }) => {
          const out = await target.execute(req as never);
          if (
            req.type === "utility" &&
            req.params?.utility?.op === "run" &&
            out.success &&
            out.data &&
            typeof out.data === "object"
          ) {
            lastRun = out.data as Record<string, unknown>;
          }
          return out;
        };
      }
      const value = Reflect.get(target, prop, receiver);
      return typeof value === "function" ? value.bind(target) : value;
    },
  }) as ComputerEngine;

  return { engine, getLastRun: () => lastRun };
}

export async function runUtilityGoal(
  options: RunGoalOptions,
): Promise<RunGoalResult> {
  const decideBackend =
    options.decideBackend ?? resolveDecideBackend();
  const rankBackend = (
    process.env.SEAT_RANK_BACKEND ?? "jev"
  ).trim().toLowerCase();
  const needsJev =
    rankBackend !== "heuristic" || decideBackend !== "heuristic";
  if (needsJev && !process.env.JEV_API_KEY?.trim()) {
    throw new EvidenceError(
      "Jev rank/fill need JEV_API_KEY (or set SEAT_RANK_BACKEND and SEAT_FILL_BACKEND=heuristic)",
    );
  }

  const plan = planFromGoal(options.goalText);
  const decide = createUtilityAgentDecider(plan, decideBackend);
  const maxIterations = Math.max(
    1,
    options.maxIterations ??
      (Number(process.env.SEAT_UTILITY_MAX_ITERATIONS ?? "8") || 8),
  );

  const inner = new ComputerEngine({
    baseUrl: options.baseUrl,
    token: options.token,
    agentId: options.agentId ?? "demo-utility-agent",
  });
  const { engine, getLastRun } = withUtilityCapture(inner);

  try {
    const result = await runSeatPolicyLoop(engine, {
      goal: {
        text: options.goalText,
        allowedActions: ["utility"],
        allowedUtilityOps: ["search", "describe", "run"],
      },
      timing: defaultSeatTiming({
        exitRateMu: 0,
        actionRateLambda: 3,
        minMs: 200,
        maxMs: 800,
      }),
      maxIterations,
      jobId: options.jobId,
      record: true,
      recycle: true,
      decide,
      captureObservation: ({ iteration }) =>
        captureScreenshotObservation(engine, iteration),
      maxSameActionStreak: 3,
    });

    if (result.stoppedReason === "error" && result.steps.length === 0) {
      fail(result.error ?? "loop failed before any step");
    }

    if (!options.quiet) {
      for (const step of result.steps) {
        const u = step.decision.utility;
        console.log(
          `  #${step.iteration} ${step.decision.kind}` +
            (step.decision.reason ? ` — ${step.decision.reason}` : "") +
            (u ? ` [${u.op}${u.tool ? `:${u.tool}` : ""}]` : "") +
            (step.actionOk === false
              ? ` FAIL ${step.actionError ?? ""}`
              : ""),
        );
      }
    }

    if (result.stoppedReason === "need_human") {
      return {
        outcome: "need_human",
        plan,
        reason:
          result.error ??
          result.steps.at(-1)?.decision.reason ??
          "need_human",
        result,
        decideBackend,
        sessionId: engine.getSessionId() ?? undefined,
      };
    }

    const sessionId = await resolveLatestRecordingSessionId({
      baseUrl: options.baseUrl,
      token: options.token,
      jobId: options.jobId,
    });

    const utilitySteps = result.steps.filter(
      (s) => s.decision.kind === "utility",
    ).length;

    assertLoopBasics({
      sessionId,
      stoppedReason: result.stoppedReason,
      utilitySteps,
    });

    if (result.stoppedReason !== "done" || !result.success) {
      fail(
        `expected stoppedReason=done success=true, got ${result.stoppedReason} success=${result.success} error=${result.error ?? ""}`,
      );
    }

    const journal = await assertUtilityJournal({
      baseUrl: options.baseUrl,
      token: options.token,
      sessionId,
      jobId: options.jobId,
      tool: plan.expectedTool,
    });

    const detail = assertExpectation(plan.expect, {
      runData: getLastRun(),
      runFiles: journal.runFiles,
    });

    return {
      outcome: "ok",
      plan,
      sessionId,
      detail,
      journal,
      result,
      decideBackend,
    };
  } catch (err) {
    if (engine.getSessionId()) {
      await engine.execute({ type: "recycle", params: {} }).catch(() => {});
    }
    throw err;
  }
}

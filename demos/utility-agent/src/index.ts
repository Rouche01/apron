/**
 * Utility agent: NL goal → plan → search → describe → run (no vision).
 * Stronger than demos/utility_loop.py: structured tool pick from the goal string.
 */
import {
  captureScreenshotObservation,
  ComputerEngine,
  defaultSeatTiming,
  runSeatPolicyLoop,
} from "@useapron/seat";

type Engine = ComputerEngine;
import {
  createUtilityAgentDecider,
  resolveDecideBackend,
} from "./decide.js";
import {
  assertExpectation,
  assertLoopBasics,
  assertUtilityJournal,
  EvidenceError,
  fail,
  resolveLatestRecordingSessionId,
} from "./evidence.js";
import { loadEnvFiles } from "./load-env.js";
import { planFromGoal } from "./plan.js";


const JOB_ID = "utility-agent-demo";

function requireEnv(name: string): string {
  const v = process.env[name]?.trim();
  if (!v) {
    console.error(`missing env ${name} (see demos/utility-agent/.env.example)`);
    process.exit(1);
  }
  return v;
}

/** Capture last utility run body for kebab text asserts (journal omits stdout). */
function withUtilityCapture(inner: Engine): {
  engine: Engine;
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
  }) as Engine;

  return { engine, getLastRun: () => lastRun };
}

async function main(): Promise<void> {
  loadEnvFiles([".env", "../../.env"]);

  const baseUrl =
    process.env.COMPUTER_GATEWAY_URL?.trim() || "http://localhost:9000";
  const token = requireEnv("COMPUTER_API_TOKEN");
  const goalText =
    process.env.SEAT_UTILITY_GOAL?.trim() ||
    "Make this string kebab-case: Hello Apron Utility";
  const maxIterations = Math.max(
    1,
    Number(process.env.SEAT_UTILITY_MAX_ITERATIONS ?? "8") || 8,
  );

  const plan = planFromGoal(goalText);
  const decideBackend = resolveDecideBackend();
  if (decideBackend === "jev" && !process.env.JEV_API_KEY?.trim()) {
    console.error(
      "SEAT_DECIDE_BACKEND=jev (default) requires JEV_API_KEY. " +
        "Set it in demos/utility-agent/.env or export SEAT_DECIDE_BACKEND=heuristic for offline.",
    );
    process.exit(1);
  }
  const decide = createUtilityAgentDecider(plan, decideBackend);

  console.log(
    `demo utility-agent  gw=${baseUrl}  plan=${plan.label}  decide=${decideBackend}`,
  );
  console.log("goal:", goalText);
  console.log(
    "flow: search → rank → describe → fill → run (no vision); needs UTILITY_TOOLS=1" +
      (plan.expect.kind === "files" ? " + seed" : ""),
  );

  const inner = new ComputerEngine({
    baseUrl,
    token,
    agentId: "demo-utility-agent",
  });
  const { engine, getLastRun } = withUtilityCapture(inner);

  let exitCode = 0;
  try {
    const result = await runSeatPolicyLoop(engine, {
      goal: {
        text: goalText,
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
      jobId: JOB_ID,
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

    const sessionId = await resolveLatestRecordingSessionId({
      baseUrl,
      token,
      jobId: JOB_ID,
    });

    const utilitySteps = result.steps.filter(
      (s) => s.decision.kind === "utility",
    ).length;

    assertLoopBasics({
      sessionId,
      stoppedReason: result.stoppedReason,
      utilitySteps,
    });

    for (const step of result.steps) {
      const u = step.decision.utility;
      console.log(
        `  #${step.iteration} ${step.decision.kind}` +
          (step.decision.reason ? ` — ${step.decision.reason}` : "") +
          (u ? ` [${u.op}${u.tool ? `:${u.tool}` : ""}]` : "") +
          (step.actionOk === false ? ` FAIL ${step.actionError ?? ""}` : ""),
      );
    }

    if (result.stoppedReason === "need_human") {
      console.error(
        "need_human:",
        result.error ?? result.steps.at(-1)?.decision.reason,
      );
      exitCode = 2;
      return;
    }
    if (result.stoppedReason !== "done" || !result.success) {
      fail(
        `expected stoppedReason=done success=true, got ${result.stoppedReason} success=${result.success} error=${result.error ?? ""}`,
      );
    }

    const journal = await assertUtilityJournal({
      baseUrl,
      token,
      sessionId,
      jobId: JOB_ID,
      tool: plan.expectedTool,
    });

    const detail = assertExpectation(plan.expect, {
      runData: getLastRun(),
      runFiles: journal.runFiles,
    });

    const recordingUrl = `${baseUrl.replace(/\/$/, "")}/v1/recordings/${sessionId}`;
    console.log(
      JSON.stringify(
        {
          ok: true,
          sessionId,
          plan: plan.label,
          tool: plan.expectedTool,
          detail,
          recording: recordingUrl,
          journal,
        },
        null,
        2,
      ),
    );
    console.log(
      `OK  plan=${plan.label}  tool=${plan.expectedTool}  detail=${detail}  recording=${recordingUrl}`,
    );
  } catch (err) {
    exitCode = 1;
    if (err instanceof EvidenceError) {
      console.error(`evidence failed: ${err.message}`);
    } else {
      console.error(err);
    }
    if (engine.getSessionId()) {
      await engine.execute({ type: "recycle", params: {} }).catch(() => {});
    }
  }
  if (exitCode !== 0) process.exit(exitCode);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});

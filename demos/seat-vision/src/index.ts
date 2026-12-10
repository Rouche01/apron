/**
 * Seat + vision demo: lease → navigate → observe/decide/act loop.
 * Utility ops deferred (demo 2). Evidence polish: plan todo demo1-evidence.
 */
import { ComputerEngine, navigateToUrl } from "@useapron/client";
import {
  captureScreenshotObservation,
  defaultSeatTiming,
  runSeatPolicyLoop,
} from "@useapron/seat";
import {
  createStubDecider,
  createVisionDecider,
  resolveVisionOptionsFromEnv,
} from "./decide.js";
import { loadEnvFiles } from "./load-env.js";

function requireEnv(name: string): string {
  const v = process.env[name]?.trim();
  if (!v) {
    console.error(`missing env ${name} (see demos/seat-vision/.env.example)`);
    process.exit(1);
  }
  return v;
}

async function main(): Promise<void> {
  loadEnvFiles([".env", "../../.env"]);

  const baseUrl =
    process.env.COMPUTER_GATEWAY_URL?.trim() || "http://localhost:9000";
  const token = requireEnv("COMPUTER_API_TOKEN");
  const goalText =
    process.env.SEAT_VISION_GOAL?.trim() ||
    "Open https://example.com and confirm the main heading is visible";
  const startUrl =
    process.env.SEAT_VISION_START_URL?.trim() || "https://example.com";
  const maxIterations = Math.max(
    1,
    Number(process.env.SEAT_VISION_MAX_ITERATIONS ?? "12") || 12,
  );

  const vision = resolveVisionOptionsFromEnv();
  const decide =
    vision.mode === "stub"
      ? createStubDecider()
      : createVisionDecider(vision.options);

  const engine = new ComputerEngine({
    baseUrl,
    token,
    agentId: "demo-seat-vision",
  });

  const lease = await engine.execute({
    type: "lease",
    params: {
      job_id: `seat-vision-${Date.now()}`,
      ttl_sec: 900,
      record: true,
    },
  });
  if (!lease.success) {
    console.error("lease failed:", lease.error);
    process.exit(1);
  }

  const sessionId = engine.getSessionId();
  const vnc = engine.getVncUrl();
  console.log("leased", { sessionId, vncUrl: vnc, recording: true });

  try {
    const result = await runSeatPolicyLoop(engine, {
      goal: {
        text: goalText,
        allowedActions: [...DESKTOP_ALLOWED],
      },
      timing: defaultSeatTiming({
        exitRateMu: 0,
        actionRateLambda: 2,
        minMs: 400,
        maxMs: 2500,
      }),
      maxIterations,
      reuseSession: true,
      recycle: true,
      decide,
      captureObservation: ({ iteration }) =>
        captureScreenshotObservation(engine, iteration),
      beforeLoop: async () => {
        console.log("navigate →", startUrl);
        const nav = await navigateToUrl(engine, startUrl, 2500);
        if (!nav.success) {
          return { success: false, error: nav.error ?? "navigate failed" };
        }
        return { success: true };
      },
      maxSameActionStreak: 3,
      maxSameScreenStreak: 6,
    });

    console.log("stopped", {
      success: result.success,
      reason: result.stoppedReason,
      error: result.error,
      steps: result.steps.length,
      vncUrl: result.vncUrl ?? vnc,
      sessionId,
      recording: sessionId
        ? `${baseUrl.replace(/\/$/, "")}/v1/recordings/${sessionId}`
        : undefined,
    });
    for (const step of result.steps) {
      const a = step.decision.action;
      console.log(
        `  #${step.iteration} ${step.decision.kind}` +
          (step.decision.reason ? ` — ${step.decision.reason}` : "") +
          (a ? ` [${a.type}]` : "") +
          (step.actionOk === false ? ` FAIL ${step.actionError ?? ""}` : ""),
      );
    }

    if (!result.success && result.stoppedReason !== "done") {
      process.exit(1);
    }
    if (result.stoppedReason === "need_human") {
      process.exit(2);
    }
  } catch (err) {
    console.error(err);
    await engine.execute({ type: "recycle", params: {} }).catch(() => {});
    process.exit(1);
  }
}

const DESKTOP_ALLOWED = [
  "click",
  "double_click",
  "right_click",
  "move",
  "type",
  "key",
  "scroll",
] as const;

main().catch((err) => {
  console.error(err);
  process.exit(1);
});

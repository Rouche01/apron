/**
 * Seat + vision demo: runSeatSession → evidence.
 * Fails closed on loop/recording asserts (see evidence.ts).
 */
import {
  defaultSeatTiming,
  runSeatSession,
} from "@useapron/seat";
import {
  createStubDecider,
  createVisionDecider,
  resolveVisionOptionsFromEnv,
} from "./decide.js";
import {
  assertLoopBasics,
  assertRecordingJournal,
  EvidenceError,
  fail,
  resolveLatestRecordingSessionId,
} from "./evidence.js";
import { loadEnvFiles } from "./load-env.js";

const JOB_ID = "seat-vision-demo";

const DESKTOP_ALLOWED = [
  "click",
  "double_click",
  "right_click",
  "move",
  "type",
  "key",
  "scroll",
] as const;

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

  console.log(`demo seat-vision  gw=${baseUrl}  mode=${vision.mode}`);
  console.log(
    "evidence: runSeatSession(record+recycle) + recording journal (screenshot+action)",
  );
  console.log("navigate →", startUrl);

  let exitCode = 0;
  try {
    const result = await runSeatSession({
      baseUrl,
      token,
      agentId: "demo-seat-vision",
      jobId: JOB_ID,
      ttlSec: 900,
      record: true,
      recycle: true,
      startUrl,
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
      decide,
      maxSameActionStreak: 3,
      maxSameScreenStreak: 6,
    });

    if (result.stoppedReason === "error" && result.steps.length === 0) {
      fail(result.error ?? "runSeatSession failed before any step");
    }

    // Session is recycled inside the facade; resolve id via durable journal.
    const sessionId = await resolveLatestRecordingSessionId({
      baseUrl,
      token,
      jobId: JOB_ID,
    });

    assertLoopBasics({
      sessionId,
      stoppedReason: result.stoppedReason,
      stepCount: result.steps.length,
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

    console.log("evidence: recording journal");
    const journal = await assertRecordingJournal({
      baseUrl,
      token,
      sessionId,
      jobId: JOB_ID,
    });
    const recordingUrl = `${baseUrl.replace(/\/$/, "")}/v1/recordings/${sessionId}`;
    console.log(
      JSON.stringify(
        {
          ok: true,
          sessionId,
          vncUrl: result.vncUrl,
          recording: recordingUrl,
          steps: result.steps.length,
          journal,
        },
        null,
        2,
      ),
    );
    console.log(
      `OK  session=${sessionId}  recording=${recordingUrl}  screenshots=${journal.screenshotCount} actions=${journal.actionCount}`,
    );
  } catch (err) {
    exitCode = 1;
    if (err instanceof EvidenceError) {
      console.error(`evidence failed: ${err.message}`);
    } else {
      console.error(err);
    }
  }
  if (exitCode !== 0) process.exit(exitCode);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});

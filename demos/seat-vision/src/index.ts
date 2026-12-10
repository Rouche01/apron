/**
 * Seat + vision demo: lease → navigate → observe/decide/act → evidence.
 * Fails closed on lease/loop/recording asserts (see evidence.ts).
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
import {
  assertLeaseRecording,
  assertLoopBasics,
  assertRecordingJournal,
  EvidenceError,
  fail,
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
    "evidence: record=true + vnc_url + loop steps + recording journal (screenshot+action)",
  );

  const engine = new ComputerEngine({
    baseUrl,
    token,
    agentId: "demo-seat-vision",
  });

  const lease = await engine.execute({
    type: "lease",
    params: {
      job_id: JOB_ID,
      ttl_sec: 900,
      record: true,
    },
  });
  if (!lease.success) {
    fail(`lease failed: ${lease.error ?? "unknown"}`);
  }
  assertLeaseRecording(lease.data);

  const sessionId = engine.getSessionId();
  const vnc = engine.getVncUrl();
  if (!sessionId || !vnc) {
    fail("lease missing session_id or vnc_url on engine");
  }

  console.log("leased", {
    sessionId,
    vncUrl: vnc,
    recording: true,
  });

  // Lease is outside the loop (reuseSession). Seat's finally only
  // release/recycles when it leased — so we always recycle here.
  let exitCode = 0;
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
      jobId: JOB_ID,
      recycle: true, // no-op while reuseSession + outer lease; kept for clarity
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

    assertLoopBasics({
      sessionId,
      vncUrl: result.vncUrl ?? vnc,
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
          vncUrl: result.vncUrl ?? vnc,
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
  } finally {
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

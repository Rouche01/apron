/**
 * Seat hybrid demo: navigate (browser) + Kimoyo image-resize (utility).
 * Requires UTILITY_TOOLS=1 and seeded.png in SEAT_WORK_DIR (Compose seed).
 */
import { defaultSeatTiming, runSeatSession } from "@useapron/seat";
import { createScriptedHybridDecider } from "./decide.js";
import {
  assertHybridJournal,
  assertLoopBasics,
  EvidenceError,
  fail,
  resolveLatestRecordingSessionId,
} from "./evidence.js";
import { loadEnvFiles } from "./load-env.js";

const JOB_ID = "seat-hybrid-demo";

const ALLOWED = [
  "click",
  "double_click",
  "right_click",
  "move",
  "type",
  "key",
  "scroll",
  "utility",
] as const;

function requireEnv(name: string): string {
  const v = process.env[name]?.trim();
  if (!v) {
    console.error(`missing env ${name} (see demos/seat-hybrid/.env.example)`);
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
    process.env.SEAT_HYBRID_GOAL?.trim() ||
    "Open example.com, then resize seeded.png to 32px wide as resized.png";
  const startUrl =
    process.env.SEAT_HYBRID_START_URL?.trim() || "https://example.com";
  const outputName =
    process.env.SEAT_HYBRID_OUTPUT?.trim() || "resized.png";
  const width = Math.max(
    1,
    Number(process.env.SEAT_HYBRID_WIDTH ?? "32") || 32,
  );
  const maxIterations = Math.max(
    1,
    Number(process.env.SEAT_HYBRID_MAX_ITERATIONS ?? "8") || 8,
  );

  const decide = createScriptedHybridDecider({ outputName, width });

  console.log(`demo seat-hybrid  gw=${baseUrl}  mode=scripted`);
  console.log(
    "needs: UTILITY_TOOLS=1 + seed seeded.png (demos/fixtures/seat-work-seed)",
  );
  console.log(
    "evidence: navigate actions + utility search/describe/run + files in journal",
  );
  console.log("navigate →", startUrl);

  let exitCode = 0;
  try {
    const result = await runSeatSession({
      baseUrl,
      token,
      agentId: "demo-seat-hybrid",
      jobId: JOB_ID,
      ttlSec: 900,
      record: true,
      recycle: true,
      startUrl,
      goal: {
        text: goalText,
        allowedActions: [...ALLOWED],
        allowedUtilityOps: ["search", "describe", "run"],
      },
      timing: defaultSeatTiming({
        exitRateMu: 0,
        actionRateLambda: 2,
        minMs: 300,
        maxMs: 1500,
      }),
      maxIterations,
      decide,
      maxSameActionStreak: 3,
      maxSameScreenStreak: 8,
    });

    if (result.stoppedReason === "error" && result.steps.length === 0) {
      fail(result.error ?? "runSeatSession failed before any step");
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
      stepCount: result.steps.length,
      utilitySteps,
    });

    for (const step of result.steps) {
      const a = step.decision.action;
      const u = step.decision.utility;
      console.log(
        `  #${step.iteration} ${step.decision.kind}` +
          (step.decision.reason ? ` — ${step.decision.reason}` : "") +
          (a ? ` [${a.type}]` : "") +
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

    console.log("evidence: recording journal");
    const journal = await assertHybridJournal({
      baseUrl,
      token,
      sessionId,
      jobId: JOB_ID,
      outputName,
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
      `OK  session=${sessionId}  recording=${recordingUrl}  utilities=${journal.utilityOps.join(",")}  files=${journal.runFiles.join(",")}`,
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

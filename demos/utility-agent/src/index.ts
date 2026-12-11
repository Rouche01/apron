/**
 * Utility agent: NL goal → search → rank → describe → fill → run (no vision).
 */
import { resolveDecideBackend } from "./decide.js";
import { EvidenceError } from "./evidence.js";
import { loadEnvFiles } from "./load-env.js";
import { planFromGoal } from "./plan.js";
import { runUtilityGoal } from "./run-goal.js";

const JOB_ID = "utility-agent-demo";

function requireEnv(name: string): string {
  const v = process.env[name]?.trim();
  if (!v) {
    console.error(`missing env ${name} (see demos/utility-agent/.env.example)`);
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
    process.env.SEAT_UTILITY_GOAL?.trim() ||
    "Make this string kebab-case: Hello Apron Utility";

  const plan = planFromGoal(goalText);
  const decideBackend = resolveDecideBackend();
  const rankBackend = (
    process.env.SEAT_RANK_BACKEND ?? "jev"
  ).trim().toLowerCase();
  const needsJev =
    rankBackend !== "heuristic" || decideBackend !== "heuristic";
  if (needsJev && !process.env.JEV_API_KEY?.trim()) {
    console.error(
      "Jev rank/fill need JEV_API_KEY (or set SEAT_RANK_BACKEND and SEAT_FILL_BACKEND=heuristic). See .env.example.",
    );
    process.exit(1);
  }

  console.log(
    `demo utility-agent  gw=${baseUrl}  plan=${plan.label}  rank=${rankBackend}  fill=${decideBackend}`,
  );
  console.log("goal:", goalText);
  console.log(
    "flow: search → rank → describe → fill → run (no vision); needs UTILITY_TOOLS=1" +
      (plan.expect.kind === "files" ? " + seed" : ""),
  );

  let exitCode = 0;
  try {
    const out = await runUtilityGoal({
      baseUrl,
      token,
      goalText,
      jobId: JOB_ID,
      decideBackend,
      agentId: "demo-utility-agent",
    });

    if (out.outcome === "need_human") {
      console.error("need_human:", out.reason);
      exitCode = 2;
      return;
    }

    const recordingUrl = `${baseUrl.replace(/\/$/, "")}/v1/recordings/${out.sessionId}`;
    console.log(
      JSON.stringify(
        {
          ok: true,
          sessionId: out.sessionId,
          plan: out.plan.label,
          tool: out.plan.expectedTool,
          detail: out.detail,
          recording: recordingUrl,
          journal: out.journal,
        },
        null,
        2,
      ),
    );
    console.log(
      `OK  plan=${out.plan.label}  tool=${out.plan.expectedTool}  detail=${out.detail}  recording=${recordingUrl}`,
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

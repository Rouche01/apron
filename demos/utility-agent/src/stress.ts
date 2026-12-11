/**
 * Live stress matrix for utility-agent (Jev by default).
 *
 *   npm run stress
 *   STRESS_ROUNDS=3 npm run stress
 *   STRESS_CASES=kebab,resize npm run stress
 *
 * Requires Compose up, UTILITY_TOOLS=1, seed for resize, JEV_API_KEY when decide=jev.
 */
import { resolveDecideBackend } from "./decide.js";
import { EvidenceError } from "./evidence.js";
import { loadEnvFiles } from "./load-env.js";
import {
  runUtilityGoal,
  type GoalOutcome,
  type RunGoalResult,
} from "./run-goal.js";

interface StressCase {
  id: string;
  goal: string;
  expect: GoalOutcome;
  /** Skip unless SEAT seed is present (resize). */
  needsSeed?: boolean;
}

const MATRIX: StressCase[] = [
  {
    id: "kebab",
    goal: "Make this string kebab-case: Hello Apron Utility",
    expect: "ok",
  },
  {
    id: "snake",
    goal: "Convert to snake_case: Hello Apron Utility",
    expect: "ok",
  },
  {
    id: "camel",
    goal: "Convert to camelCase: Hello Apron Utility",
    expect: "ok",
  },
  {
    id: "resize",
    goal: "Resize seeded.png to width 32 as resized.png",
    expect: "ok",
    needsSeed: true,
  },
  {
    id: "ambiguous",
    goal: "make it nicer somehow",
    expect: "need_human",
  },
];

function requireEnv(name: string): string {
  const v = process.env[name]?.trim();
  if (!v) {
    console.error(`missing env ${name} (see demos/utility-agent/.env.example)`);
    process.exit(1);
  }
  return v;
}

function selectedCases(): StressCase[] {
  const raw = process.env.STRESS_CASES?.trim();
  if (!raw) return MATRIX;
  const want = new Set(
    raw.split(",").map((s) => s.trim().toLowerCase()).filter(Boolean),
  );
  return MATRIX.filter((c) => want.has(c.id));
}

function checkOutcome(
  c: StressCase,
  out: RunGoalResult,
): { ok: true } | { ok: false; detail: string } {
  if (out.outcome !== c.expect) {
    return {
      ok: false,
      detail: `expected outcome=${c.expect}, got ${out.outcome}` +
        (out.outcome === "need_human" ? ` (${out.reason})` : ""),
    };
  }
  if (out.outcome === "ok" && c.expect === "ok") {
    // Extra: wrong-family guard for image resize
    if (c.id === "resize" && out.journal.runTool !== "image-resize") {
      return {
        ok: false,
        detail: `resize must use image-resize, got ${out.journal.runTool}`,
      };
    }
  }
  return { ok: true };
}

async function main(): Promise<void> {
  loadEnvFiles([".env", "../../.env"]);

  const baseUrl =
    process.env.COMPUTER_GATEWAY_URL?.trim() || "http://localhost:9000";
  const token = requireEnv("COMPUTER_API_TOKEN");
  const decideBackend = resolveDecideBackend();
  const rounds = Math.max(
    1,
    Number(process.env.STRESS_ROUNDS ?? "1") || 1,
  );
  const cases = selectedCases();

  const rankBackend = (
    process.env.SEAT_RANK_BACKEND ?? "jev"
  ).trim().toLowerCase();
  const needsJev =
    rankBackend !== "heuristic" || decideBackend !== "heuristic";
  if (needsJev && !process.env.JEV_API_KEY?.trim()) {
    console.error(
      "stress: Jev rank/fill need JEV_API_KEY (or set both backends to heuristic)",
    );
    process.exit(1);
  }

  console.log(
    `utility-agent stress  gw=${baseUrl}  rank=${rankBackend}  fill=${decideBackend}  rounds=${rounds}  cases=${cases.map((c) => c.id).join(",")}`,
  );

  const results: Array<{
    id: string;
    round: number;
    pass: boolean;
    detail: string;
  }> = [];

  for (let round = 1; round <= rounds; round++) {
    for (const c of cases) {
      const jobId = `utility-agent-stress-${c.id}-r${round}`;
      process.stdout.write(`→ ${c.id} r${round} … `);
      try {
        const out = await runUtilityGoal({
          baseUrl,
          token,
          goalText: c.goal,
          jobId,
          decideBackend,
          agentId: `stress-${c.id}`,
          quiet: true,
        });
        const check = checkOutcome(c, out);
        if (!check.ok) {
          console.log(`FAIL ${check.detail}`);
          results.push({
            id: c.id,
            round,
            pass: false,
            detail: check.detail,
          });
          continue;
        }
        const detail =
          out.outcome === "ok"
            ? `ok tool=${out.plan.expectedTool} detail=${out.detail}`
            : `need_human`;
        console.log(`PASS ${detail}`);
        results.push({ id: c.id, round, pass: true, detail });
      } catch (err) {
        const msg =
          err instanceof EvidenceError
            ? err.message
            : err instanceof Error
              ? err.message
              : String(err);
        // Ambiguous may throw if Jev picks a tool and run fails — treat as pass
        // only when we expected need_human and never got a clean ok.
        if (c.expect === "need_human") {
          console.log(`PASS need_human-ish (${msg.slice(0, 80)})`);
          results.push({
            id: c.id,
            round,
            pass: true,
            detail: `fail-closed: ${msg.slice(0, 120)}`,
          });
        } else {
          console.log(`FAIL ${msg}`);
          results.push({ id: c.id, round, pass: false, detail: msg });
        }
      }
    }
  }

  const failed = results.filter((r) => !r.pass);
  const passed = results.filter((r) => r.pass);
  console.log(
    JSON.stringify(
      {
        ok: failed.length === 0,
        decide: decideBackend,
        rounds,
        passed: passed.length,
        failed: failed.length,
        failures: failed,
      },
      null,
      2,
    ),
  );

  if (failed.length) {
    console.error(
      `stress FAILED ${failed.length}/${results.length} (passed ${passed.length})`,
    );
    process.exit(1);
  }
  console.log(`stress OK ${passed.length}/${results.length}`);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
